from anyio import CancelScope
from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import Receive, Scope, Send

from app.core.exceptions import AppError
from app.core.streaming import SSE_HEADERS
from app.infra.database import get_session
from app.modules.ask.schemas import AskRequest
from app.modules.ask.service import AskService, AskStream
from app.modules.auth.deps import require_current_user
from app.modules.auth.models import User

router = APIRouter(prefix="/api/v1", tags=["智能学术问答"])


class AskStreamingResponse(StreamingResponse):
    def __init__(self, stream: AskStream) -> None:
        self.stream = stream
        super().__init__(stream.events, media_type="text/event-stream; charset=utf-8", headers=SSE_HEADERS)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # 发送响应头失败时，生成器可能还没启动，但轮次已经入库。
            with CancelScope(shield=True):
                try:
                    await self.stream.events.aclose()
                finally:
                    if self.stream.on_close is not None:
                        await self.stream.on_close()


@router.post("/ask")
async def ask(
    request: Request,
    body: AskRequest,
    user: User = Depends(require_current_user),
    session: AsyncSession = Depends(get_session),
):
    # 单用户限流校验
    limiter = request.app.state.ask_limiter
    allowed, retry_after = limiter.check(user.user_id)
    if not allowed:
        raise AppError(
            code="RATE_LIMITED",
            message=f"提问过于频繁，请 {retry_after} 秒后再试。",
            status_code=429,
            retry_after=retry_after,
        )

    service = AskService(
        session,
        request.app.state.agent,
        request.app.state.stateless_agent,
        retriever=request.app.state.rag.retriever,
        episode_index=getattr(request.app.state.rag, "episode_index", None),
    )
    stream = await service.prepare_and_stream(
        user_id=user.user_id,
        request_id=request.state.request_id,
        body=body,
    )
    return AskStreamingResponse(stream)
