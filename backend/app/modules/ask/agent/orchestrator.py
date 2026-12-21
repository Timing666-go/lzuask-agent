import asyncio
from typing import Literal

from langchain_core.messages import AIMessage, BaseMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command

from app.modules.ask.agent.academic_advisor import init_academic_advisor
from app.modules.ask.agent.chitchat import init_chitchat_agent
from app.modules.ask.agent.intent_router import intent_router
from app.modules.ask.agent.schemas import Intent, LzuAgentContext, LzuAgentState, RouteResult
from app.modules.ask.agent.tools import register_directory_teacher
from app.modules.ask.agent.verifier import verifier_node
from app.core.exceptions import AppError
from app.modules.conversation.recovery import Step
from app.core.logging import get_logger
from app.core.model_context import select_excerpt
from app.infra.faculty_db import faculty_repo
from app.modules.memory.context import MemorySelection, select_memory
from app.modules.memory.retrieval import select_teacher_profile
from app.modules.teacher.scope import TeacherScope

logger = get_logger(__name__)


def _find_previous_ai_message(messages: list[BaseMessage]) -> str:
    for msg in reversed(messages[:-1]):
        if isinstance(msg, AIMessage) and not msg.tool_calls and msg.text:
            return msg.text
    return ""


def _resolve_teacher_lookups(
    result: RouteResult, context: LzuAgentContext, question: str, previous_answer: str,
) -> str:
    matched = {}
    missing: list[str] = []
    for lookup in result.teacher_lookups:
        name = lookup.name.strip()
        if not name or (name not in question and name not in previous_answer):
            continue
        try:
            scope = context.teacher_scope.narrow(lookup.college)
        except ValueError:
            # Let the normal tools handle an ambiguous or conflicting college.
            return ""
        rows = faculty_repo.search_teachers(
            college=scope.college, name=name, exact_name=True, teacher_ids=scope.teacher_ids, limit=30,
        )
        if rows:
            matched.update((row["teacher_id"], row) for row in rows)
        else:
            missing.append(name)

    context.missing_teacher_names = tuple(dict.fromkeys(missing))
    if result.reuse_previous_teacher and not missing and len(context.previous_teacher_ids) == 1:
        previous_id = context.previous_teacher_ids[0]
        if not matched or previous_id in matched:
            teacher = faculty_repo.get_teacher(previous_id)
            if teacher and context.teacher_scope.allows(teacher):
                matched = {previous_id: teacher}
    context.named_teacher_ids = tuple(matched)
    if result.recommend_only_if_missing and matched and not missing:
        context.recommendation_limit = None
        context.recommend_list = False
    elif result.additional_request or context.wants_recommendations:
        if context.wants_recommendations:
            for teacher in matched.values():
                register_directory_teacher(context.collector, teacher)
        return ""
    context.resolved_teacher_ids = context.named_teacher_ids
    if not missing or matched:
        return ""
    if len(context.missing_teacher_names) == 1:
        return "当前教师目录未查到这位老师的可靠资料。"
    return "当前教师目录未查到以下老师的可靠资料：" + "、".join(context.missing_teacher_names) + "。"


def _apply_task_constraints(result: RouteResult, ctx: LzuAgentContext) -> None:
    """显式当前条件优先；仅延续同一任务时继承上一份结构化条件。"""
    previous = ctx.previous_constraints
    if result.new_topic:
        ctx.previous_constraints = {}
        ctx.excluded_recommendation_ids = ()
        ctx.paper_year_from = None
        previous = {}
        ctx.previous_teacher_ids = ()
    follow_up = result.teacher_history is None and (
        result.follow_up or result.reuse_previous_teacher or result.exclude_previous_recommendations
    )
    if not follow_up or result.new_topic or result.clear_college_filter or result.college_filter or result.paper_year_from is not None:
        ctx.constraint_source_turn_id = None
    if result.clear_college_filter:
        ctx.teacher_scope = TeacherScope(None, ctx.teacher_scope.teacher_ids)
    elif result.college_filter:
        try:
            narrowed = ctx.teacher_scope.narrow(result.college_filter)
        except ValueError as exc:
            raise AppError("INVALID_TEACHER_SCOPE", str(exc), 400) from exc
        if narrowed.college != ctx.teacher_scope.college:
            ctx.previous_teacher_ids = ()
            ctx.resolved_teacher_ids = ()
            ctx.named_teacher_ids = ()
        ctx.teacher_scope = narrowed
    elif follow_up and not ctx.teacher_scope.college and previous.get("college"):
        ctx.teacher_scope = TeacherScope(previous["college"], ctx.teacher_scope.teacher_ids)

    if follow_up:
        ctx.paper_year_from = previous.get("paper_year_from")
    if result.paper_year_from is not None:
        ctx.paper_year_from = result.paper_year_from
    if result.exclude_previous_recommendations:
        ctx.excluded_recommendation_ids = tuple(dict.fromkeys([
            *previous.get("excluded_recommendation_ids", []),
            *previous.get("displayed_recommendation_ids", []),
        ]))


async def route_node(
    state: LzuAgentState,
    runtime: Runtime[LzuAgentContext],
) -> Command[Intent | Literal["__end__"]]:
    """主图意图路由节点：带附件时同样走正常意图识别，避免闲聊/问身份被强行拽进检索"""
    ctx = runtime.context
    previous_workflow = (
        "academic_advisor" if ctx.previous_route in ("rag", "mixed")
        else "chitchat" if ctx.previous_route == "general" else ""
    )
    messages = state["messages"]
    raw_query = messages[-1].text if messages else ""
    user_query = raw_query.strip()

    # 每轮开始时清空上一轮的校验输出，防止跨轮残留脏状态
    reset_turn_outputs = {
        "verified_status": "",
        "verified_answer": "",
        "verified_teacher_ids": [],
        "verified_citations": [],
        "output_incomplete": False,
    }

    explicit_academic = ctx.mode in ("rag", "mixed") or bool(ctx.teacher_scope.college or ctx.teacher_scope.teacher_ids)
    prev_ai = _find_previous_ai_message(messages)
    prev_question = messages[-3].text if len(messages) >= 3 else ""
    att_info = (
        "、".join(ctx.attachment_filenames) if ctx.attachment_filenames else "无"
    )
    img_info = f"{len(ctx.image_ids)} 张" if ctx.image_ids else "无"
    route_context = (
        f"上一轮工作流：{previous_workflow}\n"
        f"当前会话绑定附件：{att_info}\n"
        f"本轮上传图片：{img_info}\n"
        f"上一轮用户问题：{select_excerpt(prev_question, user_query, 900)}\n"
        f"上一轮AI回复：{select_excerpt(prev_ai, user_query, 900)}\n"
        f"上一轮结构化条件（仅延续任务时继承）：{ctx.previous_constraints}"
    )
    if not (prev_ai or prev_question or ctx.previous_constraints
            or ctx.attachment_filenames or ctx.image_ids):
        route_context = ""
    routing = Step("ask.route", route_context)
    saved = routing.load()
    result = RouteResult.model_validate(saved) if saved else await intent_router.route(
        query=user_query,
        context=route_context,
        allow_social_shortcut=not (
            ctx.image_ids or explicit_academic or ctx.memory.profile or ctx.memory.episodes
        ),
    )

    if isinstance(result, str):
        return Command(
            update={
                "previous_workflow": previous_workflow,
                "active_workflow": "chitchat",
                "route": "general",
                "verified_status": "answered",
                "verified_answer": result,
                "verified_teacher_ids": [],
                "verified_citations": [],
                "messages": [AIMessage(content=result)],
            },
            goto=END,
        )

    if result.intent == "academic_advisor" and not result.profile_action:
        await routing.save(result.model_dump(mode="json"))
    _apply_task_constraints(result, ctx)
    ctx.new_topic = result.new_topic
    explicit_academic = explicit_academic or bool(ctx.teacher_scope.college)
    ctx.skip_memory = ctx.skip_memory or result.skip_memory
    if ctx.skip_memory:
        ctx.memory = MemorySelection()
        ctx.profile_candidates = ()
        ctx.needs_teacher_history = False
    ctx.may_learn_profile = result.may_learn_profile and not ctx.skip_memory

    # 路由可以识别口语化的单独操作请求。具体写入仍走现有工具，并基于原始用户消息重新校验。
    action = result.profile_action
    if not ctx.skip_memory and action is not None and action.evidence in user_query:
        ctx.profile_action = action
        ctx.memory = MemorySelection()
        return Command(
            update={**reset_turn_outputs, "previous_workflow": previous_workflow, "active_workflow": "", "route": "general"},
            goto=END,
        )

    history = result.teacher_history
    if history and ctx.mode != "general" and not ctx.skip_memory and not ctx.teacher_scope.teacher_ids:
        ctx.needs_teacher_history = True
        if history.evidence in user_query and ctx.load_teacher_history:
            episodes = await ctx.load_teacher_history(history)
            ctx.memory = select_memory(MemorySelection(ctx.memory.profile, episodes, ctx.memory.response_preferences))
    if ctx.needs_teacher_history and not ctx.memory.episodes and not ctx.teacher_scope.teacher_ids:
        reply = "目前没有找到能确定是哪几位老师的历史记录。告诉我老师的姓名或当时的研究方向，我可以继续帮你查。"
        get_stream_writer()(("delta", {"text": reply}))
        return Command(
            update={
                **reset_turn_outputs,
                "previous_workflow": previous_workflow,
                "active_workflow": "academic_advisor",
                "route": "rag",
                "verified_status": "insufficient_evidence",
                "verified_answer": reply,
                "messages": [AIMessage(content=reply)],
            },
            goto=END,
        )

    workflow = result.intent
    if explicit_academic or ctx.memory.profile or ctx.memory.episodes:
        workflow = "academic_advisor"
    elif ctx.mode == "general":
        workflow = "chitchat"
    if workflow == "academic_advisor":
        ctx.directory_only = result.directory_only
        ctx.cross_check = result.cross_check or len(result.teacher_lookups) > 1
        ctx.recommend_list = result.recommend_list
        ctx.recommendation_limit = result.recommendation_limit
        # 路由只选字段名，字段的有效取值来自当前账号的已保存画像。
        if ctx.profile_candidates and result.profile_fields:
            profile = select_teacher_profile(ctx.profile_candidates, user_query, fields=result.profile_fields)
            ctx.memory = select_memory(MemorySelection(profile, ctx.memory.episodes, ctx.memory.response_preferences))
    if (
        workflow == "academic_advisor" and not ctx.teacher_scope.teacher_ids and not ctx.needs_teacher_history
        and (result.teacher_lookups or result.reuse_previous_teacher)
    ):
        not_found = await asyncio.to_thread(_resolve_teacher_lookups, result, ctx, user_query, "" if result.new_topic else prev_ai)
        if not_found:
            get_stream_writer()(("delta", {"text": not_found}))
            return Command(
                update={
                    **reset_turn_outputs,
                    "previous_workflow": previous_workflow,
                    "active_workflow": workflow,
                    "route": "rag",
                    "verified_status": "insufficient_evidence",
                    "verified_answer": not_found,
                    "messages": [AIMessage(content=not_found)],
                },
                goto=END,
            )

    return Command(
        update={
            **reset_turn_outputs,
            "previous_workflow": previous_workflow,
            "active_workflow": workflow,
            "route": "general" if workflow == "chitchat" else "rag",
        },
        goto=workflow,
    )


def init_lzu_orchestrator(checkpointer: AsyncPostgresSaver | None):
    """Compile the ask graph with optional PostgreSQL persistence."""
    builder = StateGraph(LzuAgentState, context_schema=LzuAgentContext)

    builder.add_node("route", route_node)
    builder.add_node("chitchat", init_chitchat_agent())
    collect_evidence, write_answer = init_academic_advisor()
    builder.add_node("academic_advisor", collect_evidence)
    builder.add_node("write_answer", write_answer)
    builder.add_node("verifier", verifier_node)

    builder.add_edge(START, "route")
    builder.add_edge("chitchat", END)
    builder.add_edge("academic_advisor", "write_answer")
    builder.add_edge("write_answer", "verifier")
    builder.add_edge("verifier", END)

    graph = builder.compile(checkpointer=checkpointer if checkpointer is not None else False)
    logger.info("兰州大学科研能力匹配智能体 LangGraph 主编排图初始化成功~✅️")
    return graph
