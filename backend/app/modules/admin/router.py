from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import AwareDatetime
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.responses import ok_response
from app.core.config import settings
from app.core.exceptions import AppError
from app.infra.database import get_session
from app.modules.admin.models import AdminAuditEvent
from app.modules.admin.schemas import AdminPasswordUpdate, AdminUserCreate, AdminUserUpdate, ConfirmPurge, UserStatus
from app.modules.admin.service import AdminAccountService, audit, serialize_user
from app.modules.attachment.models import Attachment, AttachmentEvent
from app.modules.auth.deps import require_current_user
from app.modules.auth.models import User

AttachmentPhase = Literal["queued", "parsing", "indexing", "retry_wait", "ready", "failed", "cleaning", "expired", "archived"]
AttachmentFilter = AttachmentPhase | Literal["in_progress"]
IN_PROGRESS_PHASES = ("queued", "parsing", "indexing", "retry_wait", "cleaning")


async def require_admin(request: Request, response: Response, user: User = Depends(require_current_user)) -> User:
    if user.role != "admin":
        raise AppError(code="ADMIN_REQUIRED", message="需要管理员权限。", status_code=403)
    if request.method in ("POST", "PATCH", "DELETE"):
        origin = request.headers.get("origin")
        origin_setting = settings.app.admin_ui_origin.rstrip("/")
        allowed = origin_setting or str(request.base_url).rstrip("/")
        if request.headers.get("X-Admin-Action") != "1" or (origin is not None and origin != allowed):
            raise AppError(code="ADMIN_ORIGIN_REQUIRED", message="请从配置的管理台发起操作。", status_code=403)
    response.headers["Cache-Control"] = "no-store"
    return user


Admin = Annotated[User, Depends(require_admin)]
Session = Annotated[AsyncSession, Depends(get_session)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]
router = APIRouter(prefix="/api/v1/admin", tags=["管理台"])


def _accounts(session: AsyncSession, admin: User, request: Request) -> AdminAccountService:
    return AdminAccountService(session, admin, request.state.request_id)


def _dashboard(uid: str, slug: str, **params) -> str:
    base = settings.app.grafana_url.rstrip("/")
    return f"{base}/d/{uid}/{slug}?{urlencode(params)}"


def _attachment(row: Attachment, username: str) -> dict:
    return {
        "attachment_id": row.attachment_id, "filename": row.filename,
        "user_id": row.user_id, "username": username, "conversation_id": row.conversation_id,
        "status": row.status, "phase": row.phase or row.status, "attempts": row.job_attempts,
        "lease_expires_at": row.job_lease_until, "next_attempt_at": row.next_attempt_at,
        "expires_at": row.expires_at, "cleaned_at": row.cleaned_at, "error": row.error_message,
        "created_at": row.created_at, "updated_at": row.updated_at,
    }


@router.get("/overview")
async def overview(request: Request, admin: Admin, session: Session):
    phase = func.coalesce(Attachment.phase, Attachment.status)
    phase_counts = dict((await session.execute(select(phase, func.count()).group_by(phase))).all())
    return ok_response(request, {
        "admin": serialize_user(admin), "attachment_counts": phase_counts,
        "active_users": await session.scalar(select(func.count()).select_from(User).where(User.status == "active")),
        "links": {
            "health": "/healthz", "readiness": "/api/v1/admin/readiness",
            "logs": _dashboard("lzuask-logs", "backend-logs", **{"from": "now-1h", "to": "now"}),
            "performance": _dashboard("lzuask-performance", "service-performance", **{"from": "now-1h", "to": "now"}),
        },
    })


@router.get("/users")
async def list_users(request: Request, admin: Admin, session: Session, q: Annotated[str, Query(max_length=120)] = "",
                     status: UserStatus | None = None, limit: Limit = 25, offset: Offset = 0):
    return ok_response(request, await _accounts(session, admin, request).list_users(q.strip(), status, limit, offset))


@router.get("/users/{user_id}")
async def user_detail(user_id: str, request: Request, admin: Admin, session: Session):
    return ok_response(request, serialize_user(await _accounts(session, admin, request).get_user(user_id)))


@router.post("/users", status_code=201)
async def create_user(body: AdminUserCreate, request: Request, admin: Admin, session: Session):
    user = await _accounts(session, admin, request).create(body)
    return ok_response(request, serialize_user(user))


@router.patch("/users/{user_id}")
async def update_user(user_id: str, body: AdminUserUpdate, request: Request, admin: Admin, session: Session):
    return ok_response(request, serialize_user(await _accounts(session, admin, request).update(user_id, body)))


@router.post("/users/{user_id}/reset-password")
async def reset_password(user_id: str, body: AdminPasswordUpdate, request: Request, admin: Admin, session: Session):
    user = await _accounts(session, admin, request).reset_password(user_id, body.new_password.get_secret_value())
    return ok_response(request, serialize_user(user))


@router.delete("/users/{user_id}")
async def delete_user(user_id: str, request: Request, admin: Admin, session: Session):
    return ok_response(request, serialize_user(await _accounts(session, admin, request).remove(user_id)))


@router.post("/users/{user_id}/restore")
async def restore_user(user_id: str, request: Request, admin: Admin, session: Session):
    return ok_response(request, serialize_user(await _accounts(session, admin, request).restore(user_id)))


@router.post("/users/{user_id}/purge", status_code=202)
async def purge_user(user_id: str, body: ConfirmPurge, request: Request, admin: Admin, session: Session):
    return ok_response(request, serialize_user(
        await _accounts(session, admin, request).enqueue_purge(user_id, body.confirm_username)
    ))


@router.get("/audit")
async def audit_log(request: Request, admin: Admin, session: Session, target_id: str | None = None,
                    limit: Limit = 25, offset: Offset = 0):
    query = select(AdminAuditEvent)
    if target_id:
        query = query.where(AdminAuditEvent.target_id == target_id)
    events = (await session.scalars(query.order_by(AdminAuditEvent.id.desc()).offset(offset).limit(limit))).all()
    return ok_response(request, {"items": [
        {"id": event.id, "actor_user_id": event.actor_user_id, "action": event.action,
         "target_id": event.target_id, "request_id": event.request_id,
         "details": event.details, "created_at": event.created_at}
        for event in events
    ], "limit": limit, "offset": offset})


@router.get("/attachments")
async def attachments(request: Request, admin: Admin, session: Session, phase: AttachmentFilter | None = None,
                      q: Annotated[str, Query(max_length=120)] = "", user_id: str | None = None,
                      created_from: AwareDatetime | None = None, created_to: AwareDatetime | None = None,
                      limit: Limit = 25, offset: Offset = 0):
    filters = []
    current_phase = func.coalesce(Attachment.phase, Attachment.status)
    if phase == "in_progress":
        filters.append(current_phase.in_(IN_PROGRESS_PHASES))
    elif phase:
        filters.append(current_phase == phase)
    if user_id:
        filters.append(Attachment.user_id == user_id)
    if created_from:
        filters.append(Attachment.created_at >= created_from)
    if created_to:
        filters.append(Attachment.created_at < created_to)
    if q.strip():
        filters.append(or_(
            Attachment.filename.icontains(q.strip(), autoescape=True),
            Attachment.attachment_id == q.strip(),
        ))
    sort = (Attachment.created_at.desc(), Attachment.attachment_id)
    rows = (await session.execute(select(Attachment, User.username).join(User).where(*filters)
                                  .order_by(*sort).offset(offset).limit(limit))).all()
    total = await session.scalar(select(func.count()).select_from(Attachment).where(*filters))
    return ok_response(request, {
        "items": [_attachment(row, name) for row, name in rows], "total": total, "limit": limit, "offset": offset,
    })


async def _load_attachment(session: AsyncSession, attachment_id: str, *, lock: bool = False):
    query = select(Attachment, User).join(User).where(Attachment.attachment_id == attachment_id)
    result = await session.execute(query.with_for_update(of=Attachment) if lock else query)
    row = result.one_or_none()
    if row is None:
        raise AppError(code="ATTACHMENT_NOT_FOUND", message="附件不存在。", status_code=404)
    return row


@router.get("/attachments/{attachment_id}")
async def attachment_detail(attachment_id: str, request: Request, admin: Admin, session: Session,
                            limit: Limit = 50, offset: Offset = 0):
    attachment, owner = await _load_attachment(session, attachment_id)
    events = (await session.scalars(select(AttachmentEvent).where(AttachmentEvent.attachment_id == attachment_id)
                                    .order_by(AttachmentEvent.id.desc()).offset(offset).limit(limit))).all()
    since = int((attachment.created_at - timedelta(minutes=1)).timestamp() * 1000)
    link = _dashboard("lzuask-logs", "backend-logs", **{
        "var-attachment_id": attachment_id, "from": since, "to": "now",
    })
    return ok_response(request, {
        "attachment": _attachment(attachment, owner.username), "logs_url": link,
        "events": [
            {"id": event.id, "phase": event.phase, "attempt": event.attempt, "code": event.code,
             "duration_ms": event.duration_ms, "created_at": event.created_at, "request_id": event.request_id,
             "logs_url": f"{link}&{urlencode({'var-attempt': event.attempt})}"}
            for event in events
        ],
        "limit": limit, "offset": offset,
    })


@router.post("/attachments/{attachment_id}/retry", status_code=202)
async def retry_attachment(attachment_id: str, request: Request, admin: Admin, session: Session):
    # 与账号删除串行，避免永久删除已入队的账号重新取得附件任务。
    await _accounts(session, admin, request).lock_admin()
    attachment, owner = await _load_attachment(session, attachment_id, lock=True)
    now = datetime.now(timezone.utc)
    if (attachment.status != "failed" or not attachment.file_path or attachment.cleaned_at
        or attachment.expires_at <= now or owner.status in ("deleted", "purging")
        or (attachment.job_lease_until and attachment.job_lease_until > now)):
        raise AppError(code="ATTACHMENT_NOT_RETRYABLE", message="仅可重试仍有效的失败附件。", status_code=409)
    attachment.status = "parsing"
    attachment.phase = "queued"
    attachment.error_message = None
    attachment.job_lease_until = None
    attachment.next_attempt_at = None
    attachment.retry_base_attempt = attachment.job_attempts
    session.add(AttachmentEvent(attachment_id=attachment_id, attempt=attachment.job_attempts,
                                phase="queued", code="ADMIN_RETRY", request_id=request.state.request_id))
    audit(session, admin.user_id, request.state.request_id, "attachment.retry", attachment_id)
    await session.flush()
    await session.refresh(attachment)
    await session.commit()
    return ok_response(request, _attachment(attachment, owner.username))
