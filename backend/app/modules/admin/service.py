import asyncio
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.core.security import hash_password, validate_new_password
from app.modules.admin.models import AdminAuditEvent
from app.modules.admin.schemas import AdminUserCreate, AdminUserUpdate
from app.modules.attachment.models import Attachment
from app.modules.auth.models import User, UserSession
from app.modules.auth.service import ACCOUNT_ADMIN_LOCK_SQL


def serialize_user(user: User) -> dict[str, Any]:
    return {
        "user_id": user.user_id,
        "username": user.username,
        "display_name": user.display_name,
        "role": user.role,
        "status": user.status,
        "created_at": user.created_at,
        "updated_at": user.updated_at,
        "deleted_at": user.deleted_at,
    }


def audit(session: AsyncSession, actor: str, request_id: str, action: str, target: str, **details) -> None:
    session.add(AdminAuditEvent(
        actor_user_id=actor, request_id=request_id, action=action, target_id=target, details=details,
    ))


class AdminAccountService:
    def __init__(self, session: AsyncSession, actor: User, request_id: str):
        self.session = session
        self.actor = actor
        self.request_id = request_id

    async def list_users(self, query: str, status: str | None, limit: int, offset: int) -> dict[str, Any]:
        filters = []
        if query:
            filters.append(or_(User.username.icontains(query, autoescape=True), User.display_name.icontains(query, autoescape=True)))
        filters.append(User.status == status if status else User.status.in_(("active", "disabled")))
        rows = (await self.session.scalars(
            select(User).where(*filters).order_by(User.created_at.desc(), User.user_id).offset(offset).limit(limit)
        )).all()
        total = await self.session.scalar(select(func.count()).select_from(User).where(*filters))
        return {"items": [serialize_user(user) for user in rows], "total": total, "limit": limit, "offset": offset}

    async def lock_admin(self) -> None:
        await self.session.execute(text(ACCOUNT_ADMIN_LOCK_SQL))
        actor = await self.session.scalar(
            select(User).where(User.user_id == self.actor.user_id).with_for_update()
            .execution_options(populate_existing=True)
        )
        if actor is None or actor.role != "admin" or actor.status != "active":
            raise AppError(code="ADMIN_REQUIRED", message="需要管理员权限。", status_code=403)

    async def get_user(self, user_id: str, *, lock: bool = False) -> User:
        query = select(User).where(User.user_id == user_id)
        user = await self.session.scalar(query.with_for_update() if lock else query)
        if user is None:
            raise AppError(code="ACCOUNT_NOT_FOUND", message="账号不存在。", status_code=404)
        return user

    async def _assert_username_available(self, username: str, exclude_id: str | None = None) -> None:
        query = select(User.user_id).where(func.lower(User.username) == username.lower())
        if exclude_id is not None:
            query = query.where(User.user_id != exclude_id)
        if await self.session.scalar(query.limit(1)):
            raise AppError(code="USERNAME_TAKEN", message="该用户名已被占用。", status_code=409)

    async def _preserve_admin(self, user: User, role: str, status: str) -> None:
        if user.role == "admin" and user.status == "active" and (role, status) != ("admin", "active"):
            remaining = await self.session.scalar(select(User.user_id).where(
                User.role == "admin", User.status == "active", User.user_id != user.user_id,
            ).limit(1))
            if remaining is None:
                raise AppError(code="LAST_ADMIN", message="至少需要保留一位启用的管理员。", status_code=409)

    async def _revoke_sessions(self, user: User) -> None:
        await self.session.execute(delete(UserSession).where(UserSession.user_id == user.user_id))

    def _audit(self, action: str, user: User, **details) -> None:
        audit(self.session, self.actor.user_id, self.request_id, action, user.user_id, **details)

    async def _commit_user(self, user: User) -> None:
        await self.session.flush()
        await self.session.refresh(user)
        await self.session.commit()

    async def create(self, body: AdminUserCreate) -> User:
        password = body.password.get_secret_value()
        validate_new_password(password, body.role)
        await self.lock_admin()
        await self._assert_username_available(body.username)
        user = User(
            user_id=f"u_{uuid4().hex[:20]}", username=body.username, display_name=body.display_name,
            role=body.role, status="active", password_hash=await asyncio.to_thread(hash_password, password),
        )
        self.session.add(user)
        self._audit("user.create", user, role=body.role)
        await self._commit_user(user)
        return user

    async def update(self, user_id: str, body: AdminUserUpdate) -> User:
        await self.lock_admin()
        user = await self.get_user(user_id, lock=True)
        if user.status in ("deleted", "purging"):
            raise AppError(code="ACCOUNT_UNAVAILABLE", message="请先恢复账号再修改。", status_code=409)
        changes = {key: value for key, value in body.model_dump(exclude_unset=True).items() if getattr(user, key) != value}
        if "username" in changes:
            await self._assert_username_available(changes["username"], user.user_id)
        await self._preserve_admin(user, changes.get("role", user.role), changes.get("status", user.status))
        for key, value in changes.items():
            setattr(user, key, value)
        if {"username", "role", "status"} & changes.keys():
            await self._revoke_sessions(user)
        if changes:
            self._audit("user.update", user, fields=sorted(changes), role=user.role, status=user.status)
        await self._commit_user(user)
        return user

    async def reset_password(self, user_id: str, new_password: str) -> User:
        await self.lock_admin()
        user = await self.get_user(user_id, lock=True)
        if user.status in ("deleted", "purging"):
            raise AppError(code="ACCOUNT_UNAVAILABLE", message="请先恢复账号再重置密码。", status_code=409)
        validate_new_password(new_password, user.role)
        user.password_hash = await asyncio.to_thread(hash_password, new_password)
        user.must_change_password = False
        await self._revoke_sessions(user)
        self._audit("user.reset_password", user)
        await self._commit_user(user)
        return user

    async def remove(self, user_id: str) -> User:
        await self.lock_admin()
        user = await self.get_user(user_id, lock=True)
        if user.status not in ("deleted", "purging"):
            await self._preserve_admin(user, user.role, "deleted")
            user.status = "deleted"
            user.deleted_at = datetime.now(timezone.utc)
            await self._revoke_sessions(user)
            self._audit("user.delete", user)
        await self._commit_user(user)
        return user

    async def restore(self, user_id: str) -> User:
        await self.lock_admin()
        user = await self.get_user(user_id, lock=True)
        if user.status != "deleted":
            raise AppError(code="ACCOUNT_NOT_DELETED", message="该账号当前无法恢复。", status_code=409)
        user.status = "disabled"
        user.deleted_at = None
        self._audit("user.restore", user, status=user.status)
        await self._commit_user(user)
        return user

    async def enqueue_purge(self, user_id: str, confirmation: str) -> User:
        await self.lock_admin()
        user = await self.get_user(user_id, lock=True)
        if confirmation != user.username or user.status not in ("deleted", "purging"):
            raise AppError(code="PURGE_CONFIRMATION_REQUIRED", message="请先删除账号并输入完整用户名确认。", status_code=409)
        if user.status == "deleted":
            now = datetime.now(timezone.utc)
            user.status = "purging"
            await self.session.execute(update(Attachment).where(
                Attachment.user_id == user_id, Attachment.cleaned_at.is_(None),
            ).values(expires_at=now, is_active=False, next_attempt_at=None))
            # 归档附件平时保留，永久删除时交给同一清理 worker。
            await self.session.execute(update(Attachment).where(
                Attachment.user_id == user_id, Attachment.status == "archived",
            ).values(status="expired"))
            self._audit("user.purge_requested", user)
        await self._commit_user(user)
        return user
