from dataclasses import asdict

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.responses import ok_response
from app.core.config import settings
from app.core.exceptions import AppError
from app.core.redaction import redact_fields
from app.core.streaming import EmitEvent, SSE_HEADERS, stream_events
from app.infra.database import get_session
from app.modules.auth.deps import require_current_user
from app.modules.auth.models import User
from app.modules.conversation.workflow import PlanningContext, run_workflow_turn
from app.modules.team.schemas import TeamRecommendRequest

router = APIRouter(prefix="/api/v1/team", tags=["组团队"])


def _summarize_team(result: dict) -> str:
    lines = [result["note"], "分工方向 " + "、".join(role["name"] for role in result["roles"])]
    for index, plan in enumerate(result["plans"], 1):
        members = "、".join(f"{item['name']}（{item['role']}）" for item in plan["members"])
        gaps = "、".join(role["name"] for role in plan["gaps"])
        lines.append(f"第 {index} 套 {members}" + (f"。未匹配岗位 {gaps}" if gaps else ""))
    return "\n".join(lines).strip()


@router.post("/recommend", response_model=None)
async def recommend_team(
    body: TeamRecommendRequest,
    request: Request,
    user: User = Depends(require_current_user),
    session: AsyncSession = Depends(get_session),
):
    user_id = user.user_id
    allowed, retry_after = request.app.state.ask_limiter.check(user_id)
    if not allowed:
        raise AppError("RATE_LIMITED", "请求过于频繁，请稍后再试。", 429, retry_after=retry_after)

    service = request.app.state.team_service
    accepted_types = {
        value.split(";", 1)[0].strip().lower()
        for value in request.headers.get("accept", "").split(",")
    }

    async def run(emit: EmitEvent | None) -> dict:
        async def on_progress(progress: dict) -> None:
            if emit is not None:
                await emit("progress", redact_fields("team", progress))

        async def execute(planning: PlanningContext | None) -> dict:
            return asdict(await service.recommend_team(body, on_progress=on_progress, planning=planning))

        return await run_workflow_turn(
            session, user_id, body, module="team", question=body.requirement,
            timeout_seconds=settings.app.team_timeout_seconds, execute=execute, summarize=_summarize_team,
        )

    if "text/event-stream" not in accepted_types:
        return ok_response(request, await run(None))

    return StreamingResponse(
        stream_events(run, request.state.request_id),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )
