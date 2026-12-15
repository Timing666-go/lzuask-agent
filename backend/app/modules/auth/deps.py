from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.infra.database import get_session
from app.modules.auth.models import User
from app.modules.auth.service import SESSION_COOKIE_NAME, AuthService


async def require_current_user(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> User:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    service = AuthService(session)
    user = await service.get_user_by_token(token)
    if user is None:
        raise AppError(
            code="UNAUTHORIZED",
            message="请先登录后再访问。",
            status_code=401,
        )
    return user
