import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import exists, or_, select, update

from app.core.config import DATA_ROOT
from app.core.logging import get_logger
from app.infra.checkpointer import ask_thread_id
from app.infra.database import AsyncSessionFactory
from app.modules.admin.service import audit
from app.modules.attachment.models import Attachment
from app.modules.auth.models import User
from app.modules.conversation.models import Conversation, ConversationTurn
from app.modules.conversation.service import running_turn_condition
from app.modules.image.models import UploadedImage

logger = get_logger(__name__)
_LEASE = timedelta(minutes=2)


@dataclass
class AccountPurge:
    user_id: str
    lease: datetime
    images: list[str]
    conversations: list[str]


def _delete_images(paths: list[str]) -> None:
    directory = (DATA_ROOT / "uploads" / "images").resolve()
    paths_to_remove = []
    for raw_path in paths:
        if raw_path:
            path = Path(raw_path).resolve()
            if not path.is_relative_to(directory):
                raise ValueError("图片文件不在上传目录内")
            paths_to_remove.append(path)
    for path in paths_to_remove:
        path.unlink(missing_ok=True)


async def _claim_purge() -> AccountPurge | None:
    now = datetime.now(timezone.utc)
    async with AsyncSessionFactory.begin() as session:
        attachments_pending = exists().where(Attachment.user_id == User.user_id, Attachment.cleaned_at.is_(None))
        asks_running = exists().where(
            Conversation.user_id == User.user_id, ConversationTurn.conversation_id == Conversation.conversation_id,
            running_turn_condition(now),
        )
        user = await session.scalar(select(User).where(
            User.status == "purging", ~attachments_pending, ~asks_running,
            or_(User.purge_retry_at.is_(None), User.purge_retry_at <= now),
        ).order_by(User.deleted_at, User.user_id).limit(1).with_for_update(skip_locked=True))
        if user is None:
            return None
        images = await session.scalars(select(UploadedImage.file_path).where(UploadedImage.user_id == user.user_id))
        conversations = await session.scalars(select(Conversation.conversation_id).where(Conversation.user_id == user.user_id))
        user.purge_retry_at = now + _LEASE
        return AccountPurge(user.user_id, user.purge_retry_at, list(images), list(conversations))


async def _reschedule(job: AccountPurge, until: datetime) -> bool:
    async with AsyncSessionFactory.begin() as session:
        updated = await session.scalar(update(User).where(
            User.user_id == job.user_id, User.status == "purging", User.purge_retry_at == job.lease,
        ).values(purge_retry_at=until).returning(User.user_id))
    if updated:
        job.lease = until
    return updated is not None


async def purge_one_account(checkpointer) -> bool:
    job = await _claim_purge()
    if job is None:
        return False
    try:
        await asyncio.to_thread(_delete_images, job.images)
        for conversation_id in job.conversations:
            now = datetime.now(timezone.utc)
            if job.lease <= now + timedelta(seconds=60):
                if not await _reschedule(job, now + _LEASE):
                    return True
            async with asyncio.timeout(30):
                await checkpointer.adelete_thread(ask_thread_id(conversation_id))
                await checkpointer.adelete_thread(conversation_id)
    except Exception as exc:
        logger.error("account_purge_retry", target_id=job.user_id, error_type=type(exc).__name__)
        await _reschedule(job, datetime.now(timezone.utc) + timedelta(minutes=1))
        return True
    async with AsyncSessionFactory.begin() as session:
        user = await session.scalar(select(User).where(
            User.user_id == job.user_id, User.status == "purging", User.purge_retry_at == job.lease,
        ).with_for_update())
        if user is None:
            return True
        audit(session, "system", "", "user.purge_completed", job.user_id)
        await session.delete(user)
    logger.info("account_purged", target_id=job.user_id)
    return True


async def run_account_purge(stop: asyncio.Event, checkpointer) -> None:
    while not stop.is_set():
        try:
            if await purge_one_account(checkpointer):
                continue
        except Exception as exc:
            logger.error("account_purge_unavailable", error_type=type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=5)
        except asyncio.TimeoutError:
            pass
