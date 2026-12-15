from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.responses import ok_response
from app.core.config import settings
from app.core.exceptions import AppError
from app.infra.database import get_session
from app.modules.auth.deps import require_current_user
from app.modules.auth.models import User
from app.modules.channel.schemas import ChannelSearchRequest
from app.modules.conversation.workflow import PlanningContext, run_workflow_turn

router = APIRouter(prefix="/api/v1/channel", tags=["拓渠道"])


def _summarize_channel(result: dict) -> str:
    names = [item["company_name"] for item in result["companies"]]
    return "返回的潜在合作企业 " + "、".join(names) if names else "本轮没有找到匹配的潜在合作企业。"


@router.post("/search")
async def search_channels(
    body: ChannelSearchRequest,
    request: Request,
    user: User = Depends(require_current_user),
    session: AsyncSession = Depends(get_session),
):
    # 入口按账号限流，上游搜索的配额由共享的供应商客户端另行控制。
    user_id = user.user_id
    allowed, retry_after = request.app.state.channel_limiter.check(user_id)
    if not allowed:
        raise AppError("RATE_LIMITED", "查询过于频繁，请稍后再试。", 429, retry_after=retry_after)
    service = request.app.state.channel_service

    async def execute(planning: PlanningContext | None) -> dict:
        result = await service.search(body, planning=planning)
        return result.model_dump(mode="json")

    result = await run_workflow_turn(
        session, user_id, body, module="channel", question=body.requirement,
        timeout_seconds=settings.channel.timeout_seconds, execute=execute, summarize=_summarize_channel,
    )
    return ok_response(request, result)

