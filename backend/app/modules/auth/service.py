import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.core.security import (
    generate_session_token,
    hash_password,
    validate_new_password,
    verify_and_update_password,
    verify_password,
)
from app.modules.auth.models import User, UserSession

logger = get_logger(__name__)

SESSION_COOKIE_NAME = "lzuask_session"
ACCOUNT_ADMIN_LOCK_SQL = "SELECT pg_advisory_xact_lock(37017050)"


async def lock_active_account(session: AsyncSession, user_id: str) -> None:
    owner = await session.scalar(select(User.user_id).where(
        User.user_id == user_id, User.status == "active",
    ).with_for_update(read=True))
    if owner is None:
        raise AppError("UNAUTHORIZED", "该账号已停用。", 401)


class AuthService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def ensure_default_admin(self) -> None:
        """若用户表为空，则自动创建默认管理员账号"""
        await self.session.execute(text(ACCOUNT_ADMIN_LOCK_SQL))
        existing = await self.session.scalar(select(User).limit(1))
        if existing is not None:
            return
        password = settings.app.admin_password
        if not password.strip():
            return
        privileged = len(password.strip()) >= 12
        admin = User(
            user_id=f"u_{uuid4().hex[:12]}",
            username=settings.app.admin_username,
            display_name=settings.app.admin_display_name,
            password_hash=await asyncio.to_thread(hash_password, password),
            role="admin" if privileged else "user",
            must_change_password=False,
        )
        self.session.add(admin)
        await self.session.commit()
        logger.info(
            "bootstrap_account_created", user_id=admin.user_id, role=admin.role,
        )

    async def login(self, username: str, password: str) -> tuple[User, str]:
        # 旧的 Go 后端把用户名统一转小写存储、也转小写比对；
        # 这里保持同样的宽松度，否则老用户按记忆输入 "Admin" 会登不上。
        username_input = username.strip()
        users = (await self.session.scalars(select(User).where(
            func.lower(User.username) == username_input.lower(), User.status == "active",
        ).limit(2).with_for_update())).all()
        if len(users) != 1:
            raise AppError(
                code="INVALID_CREDENTIALS",
                message="用户名或密码不正确。",
                status_code=401,
            )

        # 旧版 Go 后端（bcrypt）迁移过来的账号在这里被认出来：
        # 校验通过的同时拿到一份 Argon2 新哈希，写回库即完成无感升级。
        user = users[0]
        valid, upgraded_hash = await asyncio.to_thread(verify_and_update_password, password, user.password_hash)
        if not valid:
            raise AppError(
                code="INVALID_CREDENTIALS",
                message="用户名或密码不正确。",
                status_code=401,
            )
        if upgraded_hash:
            user.password_hash = upgraded_hash
            logger.info("password_hash_upgraded", user_id=user.user_id)

        # 顺手清理过期 session
        now = datetime.now(timezone.utc)
        await self.session.execute(
            delete(UserSession).where(UserSession.expires_at <= now)
        )

        token = generate_session_token()
        expires_at = now + timedelta(hours=settings.app.session_ttl_hours)
        self.session.add(
            UserSession(token=token, user_id=user.user_id, expires_at=expires_at)
        )
        await self.session.commit()
        return user, token

    async def get_user_by_token(self, token: str | None) -> User | None:
        if not token:
            return None
        now = datetime.now(timezone.utc)
        sess = await self.session.scalar(
            select(UserSession).where(
                UserSession.token == token,
                UserSession.expires_at > now,
            )
        )
        if sess is None:
            return None
        return await self.session.scalar(
            select(User).where(User.user_id == sess.user_id, User.status == "active")
        )

    async def change_password(
        self,
        user: User,
        current_password: str,
        new_password: str,
    ) -> None:
        # 按前端契约：旧密码错误必须返回 400（而非 401），避免前端误判会话失效
        locked = await self.session.scalar(
            select(User).where(User.user_id == user.user_id, User.status == "active")
            .with_for_update().execution_options(populate_existing=True)
        )
        if locked is None or not await asyncio.to_thread(verify_password, current_password, locked.password_hash):
            raise AppError(
                code="INVALID_PASSWORD",
                message="当前密码不正确。",
                status_code=400,
            )
        validate_new_password(new_password, locked.role)
        locked.password_hash = await asyncio.to_thread(hash_password, new_password)
        locked.must_change_password = False
        # 修改密码后作废该用户全部会话，要求重新登录
        await self.session.execute(
            delete(UserSession).where(UserSession.user_id == user.user_id)
        )
        await self.session.commit()

    async def logout(self, token: str | None) -> None:
        if not token:
            return
        await self.session.execute(
            delete(UserSession).where(UserSession.token == token)
        )
        await self.session.commit()
