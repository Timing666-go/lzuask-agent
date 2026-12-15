from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.responses import ok_response
from app.core.exceptions import AppError
from app.core.streaming import SSE_HEADERS, EmitEvent, stream_events
from app.infra.database import get_session
from app.modules.auth.deps import require_current_user
from app.modules.auth.models import User
from app.modules.proposal.schemas import GenerateProposalRequest, OutlineEdit, PlanRequest, SaveProposalRequest
from app.modules.proposal.service import generate_proposal, prepare_outline, read_proposal, save_outline, save_proposal

router = APIRouter(prefix="/api/v1/proposals", tags=["拟方案"])


@router.get("/{conversation_id}")
async def detail(
    request: Request, conversation_id: str, revision: Annotated[int | None, Query(gt=0)] = None,
    user: User = Depends(require_current_user), session: AsyncSession = Depends(get_session),
):
    return ok_response(request, await read_proposal(session, user.user_id, conversation_id, revision))


@router.post("/{conversation_id}/outline")
async def plan(request: Request, conversation_id: str, body: PlanRequest,
               user: User = Depends(require_current_user), session: AsyncSession = Depends(get_session)):
    allowed, retry_after = request.app.state.ask_limiter.check(user.user_id)
    if not allowed:
        raise AppError("RATE_LIMITED", "请求过于频繁，请稍后再试。", 429, retry_after=retry_after)
    return ok_response(request, await prepare_outline(
        session, user.user_id, conversation_id, body, request.app.state.proposal_generator,
    ))


@router.patch("/{conversation_id}/outline")
async def edit_outline(request: Request, conversation_id: str, body: OutlineEdit,
                       user: User = Depends(require_current_user), session: AsyncSession = Depends(get_session)):
    return ok_response(request, await save_outline(session, user.user_id, conversation_id, body))


@router.post("/{conversation_id}/generate")
async def generate(
    request: Request, conversation_id: str, body: GenerateProposalRequest,
    user: User = Depends(require_current_user), session: AsyncSession = Depends(get_session),
):
    allowed, retry_after = request.app.state.ask_limiter.check(user.user_id)
    if not allowed:
        raise AppError("RATE_LIMITED", "请求过于频繁，请稍后再试。", 429, retry_after=retry_after)
    async def run(emit: EmitEvent | None) -> dict:
        result = await generate_proposal(
            session, user.user_id, conversation_id, body, request.app.state.proposal_generator, emit=emit,
        )
        # 版本时间是 datetime，SSE 的 done 帧与普通 JSON 响应保持同一编码。
        return jsonable_encoder(result)

    if "text/event-stream" in request.headers.get("accept", "").lower():
        return StreamingResponse(stream_events(run, request.state.request_id),
                                 media_type="text/event-stream", headers=SSE_HEADERS)
    return ok_response(request, await run(None))


@router.patch("/{conversation_id}")
async def save(
    request: Request, conversation_id: str, body: SaveProposalRequest,
    user: User = Depends(require_current_user), session: AsyncSession = Depends(get_session),
):
    return ok_response(request, await save_proposal(session, user.user_id, conversation_id, body))
