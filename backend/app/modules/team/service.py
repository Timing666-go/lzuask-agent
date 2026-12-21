import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from langchain.chat_models import init_chat_model
from langchain_core.messages import HumanMessage
from openai import APIError, APITimeoutError

from app.core.agent_runtime import record
from app.core.context_budget import budgeted, node_budget
from app.core.config import settings
from app.core.exceptions import AppError
from app.core.metrics import ModelMetrics
from app.core.tool_retry import retry_read
from app.core.model_context import estimate_text_tokens, select_excerpt
from app.infra.faculty_db import faculty_repo
from app.modules.conversation.workflow import PlanningContext
from app.modules.conversation.recovery import Step
from app.modules.team.schemas import (
    TeamMemberRecommendation, TeamPlanOption, TeamPlanResult, TeamRecommendRequest,
    TeamRunContext, TeamTaskState,
)
from app.modules.team.workflow import build_team_graph
from app.modules.teacher.scope import resolve_college
from app.rag.retriever import HybridRRFRetriever


class TeamAgentService:
    def __init__(self, *, retriever: HybridRRFRetriever) -> None:
        model = init_chat_model(
            model=settings.llm.chat_model,
            model_provider="deepseek",
            api_key=settings.llm.api_key,
            max_retries=0,
            timeout=25,
            max_tokens=8192,
            extra_body={"thinking": {"type": "disabled"}},
        )
        self.graph = build_team_graph(model)
        self.retriever = retriever

    async def project_material(self, requirement: str, user_id: str, index_key: str, text: str) -> str:
        # Reserve room for the user's brief, tool schema and planning instructions.
        limit = node_budget("team.plan") // 3
        if text and estimate_text_tokens(text) <= limit:
            return text
        try:
            chunks = await retry_read(
                "team.project_material", lambda: self.retriever.retrieve_attachments(
                    f"{requirement}\n研究目标、技术路线、已有分工和交付要求", user_id, [index_key],
                ), timeout=settings.rag.query_timeout_seconds,
            )
        except TimeoutError as exc:
            if not text.strip():
                raise AppError("ATTACHMENT_SEARCH_TIMEOUT", "检索项目书超时，请重试。", 504) from exc
            record("team_attachment_fallback", reason="timeout")
            chunks = []
        excerpt = "\n\n".join(chunk.content for chunk in chunks) or text
        if not excerpt:
            raise AppError("ATTACHMENT_EMPTY", "项目书没有可用正文，请重新上传。", 400)
        return select_excerpt(excerpt, requirement, limit)

    @budgeted("team")
    async def recommend_team(
        self,
        request: TeamRecommendRequest,
        *,
        project_material: str = "",
        on_progress: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        planning: PlanningContext | None = None,
    ) -> TeamPlanResult:
        try:
            college = await asyncio.to_thread(resolve_college, request.college)
        except ValueError as exc:
            state = TeamTaskState(
                college=None, topic=request.requirement, count=request.count, plan_count=request.plan_count,
            )
            return TeamPlanResult("clarify", state, [], str(exc))
        state = TeamTaskState(
            college=college, topic=request.requirement, count=request.count, plan_count=request.plan_count,
        )

        existing = await asyncio.to_thread(faculty_repo.get_teachers_by_ids, request.existing_teacher_ids)
        if len(existing) != len(request.existing_teacher_ids):
            raise AppError("INVALID_ARGUMENT", "已有成员包含教师目录中不存在的 ID。", 400)

        scoped_request = request.model_copy(update={"college": college})
        active_planning = planning or PlanningContext(document=project_material)
        # 图和检索器复用，每次请求单独记录工具调用、失败信息和进度。
        context = TeamRunContext(
            retriever=self.retriever, on_progress=on_progress, planning=active_planning,
        )
        prompt = "项目需求：" + request.requirement
        if request.existing_capabilities:
            prompt += "\n已有分工：" + request.existing_capabilities
        try:
            async with asyncio.timeout(settings.app.team_timeout_seconds):
                # 已有同一输入的岗位规划时，无需为规划模型重新检索项目材料。
                if active_planning.attachments and Step("team.plan").load() is None:
                    excerpts = [
                        (name, await self.project_material(request.requirement, uid, key, text))
                        for uid, name, key, text in active_planning.attachments
                    ]
                    context.planning = replace(active_planning, documents=tuple(excerpts), document="", attachments=[])
                elif project_material and not active_planning.document:
                    context.planning = replace(active_planning, document=project_material)
                result = await self.graph.ainvoke(
                    {"request": scoped_request, "messages": [HumanMessage(content=prompt)],
                     "project_material": project_material},
                    config={"recursion_limit": 36, "max_concurrency": 4, "callbacks": [ModelMetrics()]},
                    context=context,
                )
        except (TimeoutError, APITimeoutError) as exc:
            if context.fallback_plan is None:
                raise AppError("TEAM_TIMEOUT", "组队任务超时，请缩小需求范围后重试。", 504) from exc
            result = await context.fallback_plan.restore(context)

        except APIError as exc:
            raise AppError("TEAM_MODEL_FAILED", "组队模型服务暂时不可用，请稍后重试。", 502) from exc

        # 超时可能仅返回重规划前的岗位快照，仍按已确认的岗位数展示。
        if result.get("roles"):
            state.count = len(result["roles"])
        elif "request" in result:
            state.count = result["request"].count
        if result["status"] == "clarify":
            return TeamPlanResult("clarify", state, [], result["clarification"])
        if result["status"] == "failed":
            raise AppError("TEAM_VALIDATION_FAILED", "组队方案未通过教师原文和分工校验，请调整需求后重试。", 502)

        roles = {role["role_id"]: role for role in result["roles"]}
        plans: list[TeamPlanOption] = []
        for draft in result["drafts"]:
            members = []
            # 展示字段从每套方案通过校验的候选记录组装。
            for item in draft.recommendations:
                candidate = result["candidates"][item.role_id][item.teacher_id]
                teacher = candidate["teacher"]
                chunk = candidate["chunks"][item.chunk_id]
                members.append(TeamMemberRecommendation(
                    teacher_id=item.teacher_id,
                    name=teacher["name"],
                    college=teacher["college"],
                    title=teacher.get("title"),
                    role=roles[item.role_id]["name"],
                    evidence_quote=item.evidence_quote,
                    reason=item.reason,
                    source_url=chunk.source_url or teacher.get("source_url") or "",
                    role_id=item.role_id,
                ))
            members.sort(key=lambda member: member.role_id)
            filled = {member.role_id for member in members}
            gaps = [role for role in roles.values() if role["role_id"] not in filled]
            # 用可核查的比例展示方案质量，不把模型自评分包装成教师能力分。
            evidence_count = sum(bool(member.evidence_quote.strip()) for member in members)
            notes = [f"岗位覆盖 {len(filled)}/{len(roles)}，有原文依据的推荐 {evidence_count}/{len(members)}。"] if members else []
            if plans and members:
                primary_ids = {member.teacher_id for member in plans[0].members}
                distinct = sum(member.teacher_id not in primary_ids for member in members)
                notes.append(f"与首套相比有 {distinct} 位不同教师。")
            if gaps:
                notes.append(f"还有 {len(gaps)} 个岗位未匹配到可分配的教师。")
            if context.incomplete:
                notes.append("部分查证未完成，结论以已取得的资料为准。")
            plans.append(TeamPlanOption(members=members, gaps=gaps, note="".join(notes)))

        primary = plans[0]
        state.last_recommended_ids = [member.teacher_id for member in primary.members]
        return TeamPlanResult(
            status=result["status"], state=state, members=primary.members, note=primary.note,
            roles=list(roles.values()), gaps=primary.gaps, plans=[plan for plan in plans if plan.members],
        )
