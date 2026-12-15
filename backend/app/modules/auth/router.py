from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.responses import ok_response
from app.core.config import settings
from app.infra.database import get_session
from app.modules.auth.deps import require_current_user
from app.modules.auth.models import User
from app.modules.auth.schemas import (
    AuthMethodsResponse,
    ChangePasswordRequest,
    LoginRequest,
    UserResponse,
)
from app.modules.auth.service import SESSION_COOKIE_NAME, AuthService

router = APIRouter(prefix="/api/v1/auth", tags=["认证鉴权"])


@router.get("/methods")
async def auth_methods(request: Request):
    return ok_response(request, AuthMethodsResponse(password=True, cas=False))


@router.post("/login")
async def login(
    request: Request,
    body: LoginRequest,
    response: Response,
    session: AsyncSession = Depends(get_session),
):
    service = AuthService(session)
    user, token = await service.login(body.username, body.password)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=settings.app.session_ttl_hours * 3600,
        httponly=True,
        samesite="lax",
        secure=settings.app.session_cookie_secure,
        path="/",
    )
    return ok_response(
        request,
        UserResponse(
            user_id=user.user_id,
            display_name=user.display_name,
            role=user.role,
            must_change_password=user.must_change_password,
        ),
    )


@router.get("/me")
async def auth_me(
    request: Request,
    user: User = Depends(require_current_user),
):
    return ok_response(
        request,
        UserResponse(
            user_id=user.user_id,
            display_name=user.display_name,
            role=user.role,
            must_change_password=user.must_change_password,
        ),
    )


@router.put("/password", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(
    body: ChangePasswordRequest,
    response: Response,
    user: User = Depends(require_current_user),
    session: AsyncSession = Depends(get_session),
):
    service = AuthService(session)
    await service.change_password(user, body.current_password, body.new_password)
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
):
    token = request.cookies.get(SESSION_COOKIE_NAME)
    service = AuthService(session)
    await service.logout(token)
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    response.status_code = status.HTTP_204_NO_CONTENT
    return response
