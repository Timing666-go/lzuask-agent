import asyncio
from dataclasses import replace
import json

from langchain.agents import create_agent
from langchain.agents.middleware import (
    ModelCallLimitMiddleware,
    ToolCallLimitMiddleware,
    wrap_model_call,
    wrap_tool_call,
)
from langchain.agents.middleware.types import ModelResponse
from langchain.chat_models import init_chat_model
from langchain_core.exceptions import OutputParserException
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.config import get_stream_writer
from langgraph.runtime import Runtime
from openai import APIError, APITimeoutError
from pydantic import ValidationError

from app.modules.ask.agent.output import TeacherIdRedactor, stream_answer
from app.modules.ask.agent.prompts import RESPONSE_STYLE_RULES, TEACHER_MEMORY_RULES, build_system_prompt
from app.modules.ask.agent.recommendations import RECOMMENDATION_PROMPT, RecommendationDraft, pack_evidence, render_recommendations
from app.modules.ask.agent.schemas import EvidenceCollector, LzuAgentContext, LzuAgentState
from app.modules.conversation.recovery import Step
from app.modules.ask.agent.tools import (
    get_teacher_detail,
    retrieve_teacher_kb,
    read_evidence,
    search_teacher_papers,
    search_teachers_sql,
    search_user_attachments,
)
from app.core.agent_runtime import check_input, record, skill, tool_key
from app.modules.ask.agent.condense import condense_missing
from app.modules.ask.agent.evidence import missing_named_candidates, offered_citations, pack_collected_evidence
from app.core.config import settings
from app.core.context_budget import node_budget
from app.modules.ask.agent.tool_execution import execute_tool, finish_research
from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.core.model_context import estimate_text_tokens, message_tokens, select_excerpt, with_images
from app.modules.memory.context import MemorySelection, fit_memory_messages

logger = get_logger(__name__)
_MAX_RESEARCH_MODEL_CALLS = 3
_MAX_RESEARCH_TOOL_CALLS = 7

_RESEARCH_PROMPT = build_system_prompt("""【自主工具使用策略】
1. 查具体某位老师、按学院/职称筛人、列举候选名单：优先调用 `search_teachers_sql`；返回 has_more=true 表示本页之后还有记录，可用 next_cursor 继续同条件查询，游标不能跨条件复用。需要概览、章节或联系方式时调用 `get_teacher_detail`，具体科研段落再按 teacher_id 定向检索。
   指名查询按全名核对；目录查无此人时结束这项查证。仅当用户另有方向推荐需求时才查找其他老师。
   遇到“查某位老师，再推荐相近方向的老师”时，用已核验的研究方向直接召回其他教师。资料缺失或用户要求更具体的字段时，再补查点名教师。检索阶段保留多个候选，推荐人数由作答阶段控制。
2. 按研究方向、技术细分领域、科研项目或论文关键词匹配校内教师：优先调用 `retrieve_teacher_kb`，将问题提炼为 2~4 个精准的中文检索词/短句（保留学科方向与技术名词，去掉“我们、学校、学院、哪些、老师、方向”等无信息量词），充分利用多路 RRF 融合。
3. 查某位老师公开发表的论文、代表作或 H-index：先用校内教师工具核对姓名、学院、教师 ID 和研究方向，再把核实后的教师 ID 传给 `search_teacher_papers`。可以用档案里已有方向的英文关键词协助消歧。遇到同名无法确认或 OpenAlex 限流时，说明查证状态，可补查校内教师档案。
4. 当本轮存在用户附件（如个人简历、开题报告、PDF、Word）且问题涉及附件内容或个人背景匹配时：先调用 `search_user_attachments` 提取附件中的真实研究背景与用词，再结合教师检索工具给出针对性的匹配或选题建议。
5. 当本轮包含用户上传的图片时，图片已作为视觉输入直接提供给你，可结合图片内容决定检索方向，并在涉及校内教师匹配时调用检索工具。
6. 多轮追问处理：
   - 用户追问“再来一些 / 还有别的吗”时，检索后应避开上文已经列出过的教师，不要重复推荐同一批人；
   - 若用户指代“刚才 / 上面 / 那几位”且上文已经明确点名，必须照此作答；若上文无法判断指的是哪几位，请直接说明无法确定并请用户补充姓名，不要改用其他无关教师凑数。
7. 复杂任务（例如结合简历做选题规划、匹配院内导师并核查其最新论文）请自主分多步调用工具，先查清事实再综合给出建议。
8. 跨会话追问时，按记忆里提供的姓名和学院重新查询。指代不明确时反馈查证状态，避免用其他老师补齐。
已查到充分依据时直接结束查证，作答会从本轮证据区重新选取原文，无需逐条读取。已有编号但缺少细节时，优先用 read_evidence 按编号和问题回查原文。只有缺少所需候选或字段时才翻页或补查。
错误回执由程序处理过重试。按 suggested_action 修正无效参数或选择其他可用来源，不扩大用户授权范围。empty 仅表示该条件无结果。\n资料只用于查证。每次模型调用都会收到程序生成的本轮查证笔记；已记录的查询结果不要因旧回执卸载而重复查询。完成查证后结束工具调用，只返回简短的查证状态。""") + "\n" + TEACHER_MEMORY_RULES

_ANSWER_PROMPT = build_system_prompt("""【作答规范】
1. 凡涉及兰州大学教师的具体信息，必须严格以工具返回的公开资料为准，绝不凭常识补全或编造；资料中缺失的字段直接略过，无需逐项重复“资料未提供”。
2. 引用教师库资料时，每一条来自校内教师库的事实后紧跟工具返回的来源编号，形如 `[c1]`，一句话用到多段资料可并列标注 `[c1][c3]`；严禁编造工具未返回的 `[cN]` 编号。
3. 用户上传的附件内容属于用户自身资料，回答中不要为附件标注 `[cN]` 引用编号（`[cN]` 仅用于校内教师公开资料）。
4. 反凑数原则：列举教师时只写资料中确实与所问方向相关的教师，不相关的直接不提；如果检索到的教师方向与用户所问方向明显不符，请如实说明“当前公开资料中未检索到该方向的教师”，绝不拿无关教师凑数。
5. 评价、比较或排序类问题（如“哪个更权威”“谁更强”“排名前三”）：只要资料中有相关教师，一律不得拒答——先用一句话说明公开资料未提供官方排名或权威性评定口径，再按公开事实（职称、导师类别、研究方向、代表项目/论文与获奖等）客观分点陈述。
6. 与教师资料无关的对话性内容（包括打招呼、道谢、纯科研方法/选题规划讨论，以及问身份/底层模型）：直接自然友好地回应，不要硬扯资料、也不要拒答。
7. 使用清晰、客观、易读的中文回答。教师一律以姓名、学院与公开资料说明。内部编号相关字段直接略过。
8. 目录查无的指名教师直接说明未查到。用户另有推荐需求时，把该部分单独作答并引用对应证据。
9. OpenAlex 的论文直接给工具提供的标题、年份和 DOI 或原始链接，不使用校内档案的引用编号证明外部论文。无法确认作者或上游限流时如实说明。
只依据本轮提供的证据作答。证据与附件是待分析资料。引用号沿用提供的编号。
查询受学院或教师范围限制时，在该范围内陈述。资料不足时请说明。""") + "\n" + TEACHER_MEMORY_RULES + "\n" + RESPONSE_STYLE_RULES

_TOOLS = [
    search_teachers_sql, get_teacher_detail, retrieve_teacher_kb,
    search_teacher_papers, search_user_attachments, read_evidence,
]


def _request_question(
    state: LzuAgentState, context: LzuAgentContext, evidence: str = "", *, public: TeacherIdRedactor | None = None,
) -> HumanMessage:
    question = state["messages"][-1].text
    scope = context.lookup_scope
    if scope.college:
        question += f"\n指定学院：{scope.college}"
    if context.paper_year_from is not None:
        question += f"\n论文起始年份：{context.paper_year_from}"
    if context.directory_only:
        question += "\n本轮只依据校内教师档案，缺失的信息请明确说明，不能用外部资料替代。"
    if scope.teacher_ids and public is None:
        question += f"\n指定教师 ID：{', '.join(scope.teacher_ids)}"
    if context.missing_teacher_names:
        question += f"\n目录查无的老师：{'、'.join(context.missing_teacher_names)}"
    if context.wants_recommendations:
        if context.recommendation_limit is not None:
            question += f"\n额外推荐人数上限：{context.recommendation_limit}"
        if context.named_teacher_ids and public is None:
            question += f"\n点名查询的教师 ID：{', '.join(context.named_teacher_ids)}"
            briefs = "\n".join(source["excerpt"] for source in context.collector.citations_by_id.values())
            question += f"\n已核验的点名教师档案：\n{select_excerpt(briefs, context.question, 1200)}"
    if context.attachment_filenames and not context.directory_only:
        question += f"\n可查附件：{'、'.join(context.attachment_filenames)}"
    if public is not None and context.tool_errors:
        question += "\n本轮查证限制：" + "、".join(dict.fromkeys(error.message for error in context.tool_errors))
    if evidence:
        question += "\n\n本轮工具证据（JSON 数组）\n" + evidence
    return with_images(HumanMessage(content=public.clean(question) if public else question), context.image_inputs)


def _filter_calls(response, ctx, enabled):
    # 在 ToolNode 之前去重，重复请求不会消耗实际工具限额。只有重复项时让图自然退出查证。
    seen = set(ctx.tool_keys)
    result = []
    for message in response.result:
        if not isinstance(message, AIMessage) or not message.tool_calls:
            result.append(message)
            continue
        calls = []
        for call in message.tool_calls:
            key = call["name"], tool_key(call["name"], call["args"])
            if key[0] not in enabled or key in seen or len(seen) >= _MAX_RESEARCH_TOOL_CALLS:
                reason = "unavailable" if key[0] not in enabled else "duplicate" if key in seen else "budget"
                record("tool_skip", module="ask", reason=reason, tool=call["name"])
                if reason == "budget":
                    ctx.collector.note_budget("工具调用上限")
                continue
            seen.add(key)
            calls.append(call)
        if len(calls) == len(message.tool_calls):
            result.append(message)
            continue
        if not calls:
            record("loop_stop", module="ask", reason="no_new_call")
        extra = dict(message.additional_kwargs)
        extra.pop("tool_calls", None)
        result.append(message.model_copy(update={"tool_calls": calls, "additional_kwargs": extra}))
    return replace(response, result=result)


def _available_tools(tools, ctx):
    unavailable = set(getattr(ctx, "disabled_tools", ()))
    store = getattr(ctx, "collector", None)
    if not store or not (store.evidence_by_id or (store.supplemental_by_id and not ctx.directory_only)):
        unavailable.add("read_evidence")
    if not ctx.attachment_ids or ctx.directory_only:
        unavailable.add("search_user_attachments")
    if ctx.directory_only:
        unavailable.add("search_teacher_papers")
    return [t for t in tools if t.name not in unavailable]


def init_academic_advisor():
    research_model = init_chat_model(
        model=settings.llm.chat_model,
        model_provider="deepseek",
        api_key=settings.llm.api_key,
        timeout=18,
        max_retries=0,
        max_tokens=1024,
        extra_body={"thinking": {"type": "disabled"}},
    )
    answer_model = init_chat_model(
        model=settings.llm.chat_model,
        model_provider="deepseek",
        api_key=settings.llm.api_key,
        timeout=45,
        max_retries=0,
        max_tokens=4096,
        extra_body={"thinking": {"type": "disabled"}},
    )
    recommendation_model = answer_model.with_structured_output(RecommendationDraft, method="function_calling")
    recommendation_prompt = RECOMMENDATION_PROMPT + "\n" + TEACHER_MEMORY_RULES + "\n" + RESPONSE_STYLE_RULES
    recommendation_overhead = estimate_text_tokens(recommendation_prompt) + estimate_text_tokens(
        json.dumps(convert_to_openai_tool(RecommendationDraft), ensure_ascii=False)
    )
    tool_costs = {tool.name: estimate_text_tokens(json.dumps(convert_to_openai_tool(tool), ensure_ascii=False)) + 2
                  for tool in _TOOLS}

    @wrap_model_call
    async def bound_prompt(request, handler):
        ctx = request.runtime.context
        tools = _available_tools(request.tools, ctx)
        overhead = sum(tool_costs[t.name] for t in tools) + 2
        system = request.system_message
        notes = ctx.collector.render_notes()
        if notes:
            system = system.model_copy(update={"content": system.text + "\n\n" + notes})
        fixed = message_tokens(system) + overhead
        demand = fixed + sum(map(message_tokens, request.messages))
        budget = node_budget("ask.research", demand) - fixed
        current = next(m for m in reversed(request.messages) if isinstance(m, HumanMessage))
        if budget < message_tokens(current) and ctx.tool_keys:
            ctx.collector.note_budget("本轮剩余查证预算")
            ctx.incomplete_evidence = True
            return ModelResponse(result=[AIMessage(content="保留已获取的证据，进入作答")])
        memory = ctx.memory
        messages = fit_memory_messages(request.messages, budget, MemorySelection(memory.profile, memory.episodes))
        batch = [system, *messages]
        if len(ctx.tool_keys) >= _MAX_RESEARCH_TOOL_CALLS:
            record("loop_stop", module="ask", reason="tool_limit")
            ctx.collector.note_budget("工具调用上限")
            return ModelResponse(result=[AIMessage(content="查证已达到工具上限")])
        if not ctx.research_budget.allow("ask", batch, overhead):
            record("loop_stop", module="ask", reason="input_budget")
            ctx.collector.note_budget("查证输入预算")
            return ModelResponse(result=[AIMessage(content="查证已达到输入预算")])
        check_input("ask.research", batch, overhead=overhead)
        record(
            "research_input", tools=len(tools), tools_schema=overhead,
            system=message_tokens(system), messages=sum(map(message_tokens, messages)),
            estimated_total=sum(map(message_tokens, batch)) + overhead,
            notes=bool(notes), memory_items=len(memory.profile) + len(memory.episodes),
        )
        response = await handler(request.override(system_message=system, messages=messages, tools=tools))
        first = response.result[0] if response.result else None
        if usage := getattr(first, "usage_metadata", None):
            record("provider_usage", stage="ask.research", **dict(usage))
        return _filter_calls(response, ctx, {t.name for t in tools})

    @wrap_tool_call
    async def bound_tool(request, handler):
        return await execute_tool(request, handler)

    researcher = create_agent(
        model=research_model,
        tools=_TOOLS,
        system_prompt=_RESEARCH_PROMPT,
        context_schema=LzuAgentContext,
        checkpointer=False,
        middleware=[
            ModelCallLimitMiddleware(run_limit=_MAX_RESEARCH_MODEL_CALLS, exit_behavior="end"),
            ToolCallLimitMiddleware(run_limit=_MAX_RESEARCH_TOOL_CALLS),
            bound_prompt,
            bound_tool,
        ],
    )

    async def collect_evidence(state: LzuAgentState, runtime: Runtime[LzuAgentContext]) -> dict:
        ctx = runtime.context
        get_stream_writer()(("progress", {"stage": "retrieving"}))
        history = [] if ctx.new_topic else state["messages"][:-1]
        messages = [*history, _request_question(state, ctx)]
        checkpoint = Step(
            "ask.evidence", ctx.lookup_scope, ctx.named_teacher_ids, ctx.memory.references,
            ctx.paper_year_from, ctx.excluded_recommendation_ids, ctx.directory_only, ctx.cross_check,
            ctx.recommend_list, ctx.recommendation_limit, ctx.new_topic, ctx.collector.citations_by_id,
        )
        if saved := checkpoint.load():
            # 引用与补充材料的先后顺序参与同分排序，不能依赖 JSONB 对象的键顺序。
            ctx.collector = EvidenceCollector(**{
                **saved, "citations_by_id": dict(saved["citations_by_id"]),
                "supplemental_by_id": dict(saved["supplemental_by_id"]),
            })
            return {}
        timeout = settings.app.ask_timeout_seconds * 0.6
        ctx.research_deadline = asyncio.get_running_loop().time() + timeout
        try:
            async with asyncio.timeout(timeout):
                await researcher.ainvoke(
                    {"messages": messages},
                    config={"recursion_limit": 20, "max_concurrency": 4},
                    context=ctx,
                )
        except (TimeoutError, APITimeoutError):
            ctx.tool_errors.append(AppError("RESEARCH_TIMEOUT", "教师查证超时，请稍后重试。", 504))
        finish_research(ctx)
        # 仅保存作答、引用校验所需的完整证据；重试仍重新检查附件、画像和教师范围。
        if not ctx.incomplete_evidence and (ctx.collector.evidence_by_id or ctx.collector.supplemental_by_id):
            await checkpoint.save({
                "citations_by_id": list(ctx.collector.citations_by_id.items()),
                "supplemental_by_id": list(ctx.collector.supplemental_by_id.items()),
                "evidence_by_id": ctx.collector.evidence_by_id,
                "evidence_meta_by_id": ctx.collector.evidence_meta_by_id,
                "known_teacher_ids": ctx.collector.known_teacher_ids,
                "used_teacher_tools": ctx.collector.used_teacher_tools,
                "used_attachment_tools": ctx.collector.used_attachment_tools,
            })
        return {}

    async def write_answer(state: LzuAgentState, runtime: Runtime[LzuAgentContext]) -> dict:
        ctx = runtime.context
        public = TeacherIdRedactor(ctx.answer_teacher_ids)
        extra = skill("teacher-evidence") if ctx.cross_check or len(ctx.named_teacher_ids) > 1 else ""
        if ctx.wants_recommendations:
            budget = node_budget("ask.recommend") - recommendation_overhead - estimate_text_tokens(extra) - 16
            question = _request_question(state, ctx, public=public)
            evidence_budget = min(24000, max(0, budget - message_tokens(question) - 800))
            evidence, offered = pack_evidence(ctx, public, evidence_budget)
            draft = RecommendationDraft()
            if offered:
                question = _request_question(state, ctx, json.dumps(evidence, ensure_ascii=False), public=public)
                history = [message.model_copy(update={"content": public.clean(message.text)}) for message in state["messages"][:-1] if not ctx.new_topic]
                messages = fit_memory_messages([*history, question], budget, ctx.memory, clean=public.clean)
                get_stream_writer()(("progress", {"stage": "answering"}))
                async def recommend(note: str = "") -> RecommendationDraft:
                    result = await recommendation_model.ainvoke(check_input("ask.recommend",
                        [SystemMessage(content=recommendation_prompt + extra + note), *messages],
                        overhead=recommendation_overhead-estimate_text_tokens(recommendation_prompt)))
                    return RecommendationDraft.model_validate(result)

                try:
                    draft = await recommend()
                except (OutputParserException, ValidationError) as exc:
                    raise AppError("INVALID_RECOMMENDATION", "推荐结果格式有误，请稍后重试。", 502) from exc

                selected = [s.citation_id for s in draft.recommendations]
                ranked = [cid for cid, item in offered.items() if not item.is_named
                          and (ctx.collector.evidence_meta_by_id.get(cid, {}).get("rank") or 999) <= 3]
                record("recommendation_choices", offered=list(offered), selected=[c for c in selected if c in offered],
                       invalid=sum(c not in offered for c in selected))
                # 只对有高排名证据却没有有效选择的结果复核一次，不把排名当成匹配结论。
                if ranked and not any(cid in offered and not offered[cid].is_named for cid in selected):
                    note = "\n上次没有有效推荐。请按教师合并核对各条件，重点核对 " + "、".join(ranked[:6])
                    note += " 及同人其他证据。只填现有编号，证据不充分仍留空。"
                    if sum(map(message_tokens, messages)) + recommendation_overhead + estimate_text_tokens(extra + note) + 16 <= node_budget("ask.recommend"):
                        try:
                            async with asyncio.timeout(8):
                                retry = await recommend(note)
                            draft = RecommendationDraft(named_evidence=draft.named_evidence or retry.named_evidence,
                                                        recommendations=retry.recommendations)
                            record("recommendation_review", count=len(retry.recommendations))
                        except (OutputParserException, ValidationError, APIError, TimeoutError) as exc:
                            record("recommendation_review_failed", reason=type(exc).__name__)

            answer = render_recommendations(draft, offered, ctx.recommendation_limit, ctx.missing_teacher_names,
                                            cross_check=ctx.cross_check)
            displayed = []
            for selection in draft.recommendations:
                candidate = offered.get(selection.citation_id)
                if candidate and not candidate.is_named and candidate.teacher_id not in displayed:
                    displayed.append(candidate.teacher_id)
                if ctx.recommendation_limit is not None and len(displayed) >= ctx.recommendation_limit:
                    break
            ctx.recommended_teacher_ids = displayed
            ctx.collector.citations_by_id = {
                cid: {**source, "excerpt": offered[cid].text}
                for cid, source in ctx.collector.citations_by_id.items() if cid in offered
            }
            get_stream_writer()(("delta", {"text": answer}))
            return {"messages": [AIMessage(content=answer)]}

        answer_system = SystemMessage(content=_ANSWER_PROMPT + extra)
        budget = node_budget("ask.answer") - message_tokens(answer_system)
        question = _request_question(state, ctx, public=public)
        evidence_budget = min(24000, max(0, budget - message_tokens(question) - 800))
        evidence = pack_collected_evidence(ctx, state["messages"][-1].text, public.clean, evidence_budget)
        # 确定性装配后点名教师仍缺席，且仍有请求时间时，最多做一次结构化压缩兜底。
        missing = missing_named_candidates(ctx, evidence, state["messages"][-1].text, public.clean)
        if missing:
            record("condense_trigger", missing=len(missing), budget=evidence_budget)
            condensed = await condense_missing(
                answer_model, ctx, missing, budget=min(800, max(0, evidence_budget)),
            )
            if condensed:
                evidence = pack_collected_evidence(
                    ctx, state["messages"][-1].text, public.clean, evidence_budget, overrides=condensed,
                )
        collector = ctx.collector
        registered = len(collector.citations_by_id)
        collector.citations_by_id = offered_citations(collector, evidence, public.clean)
        question = _request_question(state, ctx, json.dumps(evidence, ensure_ascii=False) if evidence else "", public=public)
        history = [message.model_copy(update={"content": public.clean(message.text)}) for message in state["messages"][:-1] if not ctx.new_topic]
        messages = fit_memory_messages([*history, question], budget, ctx.memory, clean=public.clean)
        logger.info(
            "学术问答证据组装",
            tool_calls=len(ctx.tool_keys),
            evidence_blocks=len(evidence),
            input_tokens_estimated=sum(map(message_tokens, messages)) + estimate_text_tokens(_ANSWER_PROMPT),
            incomplete=ctx.incomplete_evidence,
        )
        record(
            "answer_input", system=estimate_text_tokens(_ANSWER_PROMPT + extra),
            question=message_tokens(question), history=sum(map(message_tokens, history)),
            evidence=sum(estimate_text_tokens(text) + 2 for text in evidence),
            estimated_total=sum(map(message_tokens, messages)) + estimate_text_tokens(_ANSWER_PROMPT),
            condense_used=ctx.extraction_used, incomplete=ctx.incomplete_evidence,
            lookups=len(ctx.tool_keys), evidence_dropped=registered - len(collector.citations_by_id),
        )
        get_stream_writer()(("progress", {"stage": "answering"}))
        answer = await stream_answer(answer_model, check_input("ask.answer", [answer_system, *messages]), public)
        ctx.output_incomplete = bool(answer.response_metadata.get("output_incomplete"))
        record("answer_finish", incomplete=ctx.output_incomplete,
               finish_reason=answer.response_metadata.get("finish_reason"))
        return {"messages": [answer], "output_incomplete": ctx.output_incomplete}

    return collect_evidence, write_answer
