import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import UploadFile
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import DATA_ROOT, settings
from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.modules.attachment.models import Attachment, AttachmentEvent, TeacherDocument
from app.modules.auth.service import lock_active_account
from app.modules.conversation.service import ConversationService
from app.rag.parser import SUPPORTED_ATTACHMENT_EXTS
from app.rag.cloud_parser import select_profile

MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024  # 20 MB
logger = get_logger(__name__)


def serialize_attachment(att: Attachment) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "attachment_id": att.attachment_id,
        "filename": att.filename,
        "status": att.status,
        "ready": att.status == "ready",
    }
    if att.status == "failed" and att.error_message:
        payload["message"] = att.error_message
    return payload


class AttachmentService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def upload(
        self,
        user_id: str,
        file: UploadFile,
        conversation_id: str | None = None,
        request_id: str | None = None,
        teacher_document: bool = False,
    ) -> dict[str, Any]:
        filename = (file.filename or "untitled").strip()
        ext = Path(filename).suffix.lower()
        if ext not in SUPPORTED_ATTACHMENT_EXTS:
            raise AppError(
                code="UNSUPPORTED_FILE_TYPE",
                message=f"暂不支持 {ext or '未知'} 格式，支持 PDF/Word/PPT/Excel/TXT/Markdown。",
                status_code=400,
            )

        profile = select_profile(settings.documents, ext)
        raw = await file.read(MAX_ATTACHMENT_BYTES + 1)
        if not raw:
            raise AppError(code="INVALID_ARGUMENT", message="上传的文件为空。", status_code=400)
        if len(raw) > MAX_ATTACHMENT_BYTES:
            raise AppError(
                code="FILE_TOO_LARGE",
                message="附件大小不能超过 20MB。",
                status_code=400,
            )

        await lock_active_account(self.session, user_id)
        if conversation_id:
            await ConversationService(self.session).get_owned(user_id, conversation_id, for_update=True)

        attachment_id = f"att_{uuid4().hex[:20]}"
        save_dir = DATA_ROOT / "uploads" / "attachments"
        save_dir.mkdir(parents=True, exist_ok=True)
        save_path = save_dir / f"{attachment_id}{ext}"
        await asyncio.to_thread(save_path.write_bytes, raw)

        if conversation_id:
            await self.session.execute(
                update(Attachment)
                .where(
                    Attachment.user_id == user_id,
                    Attachment.conversation_id == conversation_id,
                    Attachment.is_active.is_(True),
                )
                .values(is_active=False)
            )

        now = datetime.now(timezone.utc)
        att = Attachment(
            attachment_id=attachment_id,
            user_id=user_id,
            conversation_id=conversation_id or None,
            filename=filename,
            file_path=str(save_path),
            parse_profile=profile,
            status="parsing",
            phase="queued",
            is_active=True,
            expires_at=now + timedelta(hours=settings.rag.attachment_ttl_hours),
        )
        try:
            self.session.add(att)
            await self.session.flush()
            if teacher_document:
                self.session.add(TeacherDocument(attachment_id=attachment_id))
            self.session.add(AttachmentEvent(
                attachment_id=attachment_id, attempt=0, phase="queued", request_id=request_id,
            ))
            await self.session.commit()
        except Exception:
            await asyncio.to_thread(save_path.unlink, missing_ok=True)
            raise
        logger.info("attachment_queued", attachment_id=attachment_id, attempt=0, request_id=request_id)
        return serialize_attachment(att)

    async def get_attachment(self, user_id: str, attachment_id: str) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        att = await self.session.scalar(
            select(Attachment).where(
                Attachment.attachment_id == attachment_id,
                Attachment.user_id == user_id,
                Attachment.expires_at > now,
            )
        )
        if att is None:
            raise AppError(
                code="ATTACHMENT_NOT_FOUND",
                message="附件不存在或已过期，请重新上传。",
                status_code=404,
            )
        return serialize_attachment(att)

    async def get_active_attachment(
        self,
        user_id: str,
        conversation_id: str,
    ) -> dict[str, Any]:
        att = await self.find_active_attachment(user_id, conversation_id)
        if att is None:
            raise AppError(
                code="ATTACHMENT_NOT_FOUND",
                message="当前会话没有激活的附件。",
                status_code=404,
            )
        return serialize_attachment(att)

    async def find_active_attachment(self, user_id: str, conversation_id: str) -> Attachment | None:
        now = datetime.now(timezone.utc)
        return await self.session.scalar(
            select(Attachment)
            .where(
                Attachment.user_id == user_id,
                Attachment.conversation_id == conversation_id,
                Attachment.is_active.is_(True),
                Attachment.expires_at > now,
            )
            .order_by(Attachment.created_at.desc())
            .limit(1)
        )

    async def deactivate_attachment(
        self,
        user_id: str,
        conversation_id: str,
    ) -> None:
        await self.session.execute(
            update(Attachment)
            .where(
                Attachment.user_id == user_id,
                Attachment.conversation_id == conversation_id,
                Attachment.is_active.is_(True),
            )
            .values(is_active=False)
        )
        await self.session.commit()

    async def resolve_attachments(
        self,
        user_id: str,
        attachment_ids: list[str],
        *,
        conversation_id: str | None = None,
    ) -> list[Attachment]:
        if not attachment_ids:
            return []
        now = datetime.now(timezone.utc)
        query = select(Attachment).where(
            Attachment.user_id == user_id,
            Attachment.attachment_id.in_(attachment_ids),
            Attachment.expires_at > now,
        )
        if conversation_id is not None:
            query = query.where(Attachment.conversation_id == conversation_id)
        rows = (await self.session.scalars(query)).all()
        by_id = {r.attachment_id: r for r in rows}
        ordered: list[Attachment] = []
        for aid in attachment_ids:
            att = by_id.get(aid)
            if att is None or att.status not in ("parsing", "failed", "ready"):
                raise AppError(
                    code="ATTACHMENT_NOT_FOUND",
                    message="所选附件不存在或已过期，请重新上传。",
                    status_code=404,
                )
            if att.status == "parsing":
                raise AppError(
                    code="ATTACHMENT_NOT_READY",
                    message=f"附件《{att.filename}》仍在解析中，请稍候片刻再提问。",
                    status_code=409,
                )
            if att.status == "failed":
                raise AppError(
                    code="ATTACHMENT_PARSE_FAILED",
                    message=f"附件《{att.filename}》解析失败，请重新上传。",
                    status_code=400,
                )
            ordered.append(att)
        return ordered
