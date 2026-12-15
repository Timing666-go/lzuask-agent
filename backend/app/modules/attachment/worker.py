import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter

from sqlalchemy import or_, select, update

from app.core.config import DATA_ROOT, settings
from app.core.logging import get_logger
from app.core.metrics import ATTACHMENT_STAGES
from app.infra.database import AsyncSessionFactory
from app.modules.attachment.models import Attachment, AttachmentEvent, TeacherDocument
from app.rag.cloud_parser import DocumentParseError, parse_cloud_document
from app.rag.pipeline import AttachmentEmbeddingFailed, AttachmentIndexTextTooLong, AttachmentRAGPipeline

logger = get_logger(__name__)
_LEASE = timedelta(minutes=2)
_MAX_ATTEMPTS = 3


class AttachmentLeaseLost(RuntimeError):
    pass


async def _claim_job(*, cloud: bool | None = None) -> tuple[Attachment, bool] | None:
    now = datetime.now(timezone.utc)
    async with AsyncSessionFactory.begin() as session:
        query = select(Attachment).where(
            Attachment.cleaned_at.is_(None),
            Attachment.status != "archived",
            or_(Attachment.job_lease_until.is_(None), Attachment.job_lease_until <= now),
            or_(Attachment.next_attempt_at.is_(None), Attachment.next_attempt_at <= now),
            or_(Attachment.status == "parsing", Attachment.expires_at <= now),
        )
        if cloud is not None:
            query = query.where(Attachment.parse_profile != "local" if cloud else Attachment.parse_profile == "local")
        attachment = await session.scalar(
            query.order_by(Attachment.expires_at, Attachment.attachment_id).limit(1).with_for_update(skip_locked=True)
        )
        if attachment is None:
            return None
        previous_phase = attachment.phase
        waited = max(0, (now - (attachment.updated_at or attachment.created_at)).total_seconds())
        expired = attachment.expires_at <= now
        if not expired:
            if attachment.job_attempts - attachment.retry_base_attempt >= _MAX_ATTEMPTS:
                attachment.status = "failed"
                attachment.phase = "failed"
                attachment.error_message = "附件解析多次中断，请重新上传。"
                attachment.job_lease_until = None
                _event(session, attachment, "failed", code="LEASE_EXHAUSTED")
                return None
            attachment.job_attempts += 1
        attachment.phase = "cleaning" if expired else "parsing"
        attachment.next_attempt_at = None
        attachment.job_lease_until = now + _LEASE
        wait_ms = round(waited * 1000) if previous_phase in ("queued", "retry_wait") else None
        _event(session, attachment, attachment.phase, duration_ms=wait_ms)
    if wait_ms is not None:
        ATTACHMENT_STAGES.labels(previous_phase).observe(waited)
    _log_phase(attachment, attachment.phase)
    return attachment, expired


def _event(session, attachment: Attachment, phase: str, *, duration_ms=None, code=None) -> None:
    session.add(AttachmentEvent(
        attachment_id=attachment.attachment_id, attempt=attachment.job_attempts,
        phase=phase, duration_ms=duration_ms, code=code,
    ))


def _log_phase(attachment: Attachment, phase: str, **fields) -> None:
    logger.info("attachment_phase", attachment_id=attachment.attachment_id,
                attempt=attachment.job_attempts, phase=phase, **fields)


async def _update_job(attachment: Attachment, *, previous_phase_seconds=None, code=None, **values) -> bool:
    phase = values.get("phase")
    duration_ms = round(previous_phase_seconds * 1000) if previous_phase_seconds is not None else None
    async with AsyncSessionFactory.begin() as session:
        # 保留完整解析文本供零命中回查；预览与模型摘录在读取阶段单独控制。
        changed = await session.scalar(
            update(Attachment).where(
                Attachment.attachment_id == attachment.attachment_id,
                Attachment.job_lease_until == attachment.job_lease_until,
                Attachment.job_lease_until > datetime.now(timezone.utc),
            ).values(**values).returning(Attachment.attachment_id)
        )
        if changed and phase:
            _event(session, attachment, phase, duration_ms=duration_ms, code=code)
    if changed and phase:
        _log_phase(attachment, phase, duration_ms=duration_ms, code=code)
        if previous_phase_seconds is not None:
            ATTACHMENT_STAGES.labels(attachment.phase).observe(previous_phase_seconds)
        attachment.phase = phase
    return changed is not None


def _index_key(attachment: Attachment, attempt: int) -> str:
    # 复用 Milvus 的现有 attachment_id 字段，新旧集合无需重建。
    return f"{attachment.attachment_id}:{attempt}"


def _uploaded_path(attachment: Attachment) -> Path:
    path = Path(attachment.file_path).resolve()
    if not path.is_relative_to((DATA_ROOT / "uploads" / "attachments").resolve()):
        raise ValueError("附件文件不在上传目录内")
    return path


def _parse(attachment: Attachment) -> str:
    from app.rag.parser import parse_document_to_markdown, replace_inline_image_data

    path = _uploaded_path(attachment)
    if attachment.parse_profile == "local":
        content = parse_document_to_markdown(path)
    else:
        content = parse_cloud_document(path, attachment.parse_profile, settings.documents)
    markdown = replace_inline_image_data(content)
    if not markdown.strip():
        raise ValueError("附件正文为空")
    return markdown


def _index(attachment: Attachment, pipeline: AttachmentRAGPipeline, key: str, markdown: str) -> None:
    if not pipeline.index_attachment(attachment.user_id, key, attachment.filename, markdown):
        raise ValueError("附件无可索引内容")


def _cleanup(attachment: Attachment, pipeline: AttachmentRAGPipeline) -> None:
    if attachment.file_path:
        _uploaded_path(attachment).unlink(missing_ok=True)
    keys = [attachment.attachment_id, *(_index_key(attachment, n) for n in range(1, attachment.job_attempts + 1))]
    pipeline.delete_attachment_indexes(keys)


async def _with_heartbeat(attachment: Attachment, operation, *args):
    task = asyncio.create_task(asyncio.to_thread(operation, attachment, *args))
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=20)
            if done:
                return task.result()
            renewed = datetime.now(timezone.utc) + _LEASE
            if not await _update_job(attachment, job_lease_until=renewed):
                raise AttachmentLeaseLost
            attachment.job_lease_until = renewed
    finally:
        await asyncio.gather(task, return_exceptions=True)


async def process_attachment_job(pipeline: AttachmentRAGPipeline, *, cloud: bool | None = None) -> bool:
    claimed = await _claim_job(cloud=cloud)
    if claimed is None:
        return False
    attachment, expired = claimed
    key = _index_key(attachment, attachment.job_attempts)
    indexing_started = False
    started = perf_counter()
    try:
        if expired:
            await _with_heartbeat(attachment, _cleanup, pipeline)
            await _update_job(
                attachment, status="expired", is_active=False, file_path="", full_text=None,
                error_message=None, index_key=None, cleaned_at=datetime.now(timezone.utc), job_lease_until=None,
                phase="expired", previous_phase_seconds=perf_counter() - started,
            )
            return True

        # Keep the complete cloud result during indexing so a retry can reuse it.
        markdown = attachment.full_text or await _with_heartbeat(attachment, _parse)
        now = datetime.now(timezone.utc)
        if attachment.expires_at <= now:
            await _update_job(attachment, job_lease_until=None)
            return True
        renewed = now + _LEASE
        checkpoint = {"full_text": markdown} if attachment.parse_profile != "local" else {}
        if not await _update_job(attachment, job_lease_until=renewed, **checkpoint,
                                 phase="indexing", previous_phase_seconds=perf_counter() - started):
            raise AttachmentLeaseLost
        attachment.job_lease_until = renewed
        indexing_started = True
        started = perf_counter()
        await _with_heartbeat(attachment, _index, pipeline, key, markdown)
        if attachment.expires_at <= datetime.now(timezone.utc):
            await _update_job(attachment, job_lease_until=None)
        elif not await _update_job(
            attachment, status="ready", full_text=markdown, index_key=key,
            error_message=None, job_lease_until=None,
            phase="ready", previous_phase_seconds=perf_counter() - started,
        ):
            raise AttachmentLeaseLost
    except AttachmentLeaseLost:
        if indexing_started:
            await asyncio.to_thread(pipeline.delete_attachment_indexes, [key])
    except Exception as exc:
        text_too_long = isinstance(exc, AttachmentIndexTextTooLong)
        error_code = "INDEX_TEXT_TOO_LONG" if text_too_long else {
            "parsing": "PARSE_FAILED", "indexing": "INDEX_FAILED", "cleaning": "CLEANUP_FAILED",
        }[attachment.phase]
        logger.error("attachment_job_failed", attachment_id=attachment.attachment_id,
                     attempt=attachment.job_attempts, phase=attachment.phase, code=error_code, error_type=type(exc).__name__)
        now = datetime.now(timezone.utc)
        attempts = attachment.job_attempts - attachment.retry_base_attempt
        duration = perf_counter() - started
        batch_failed = isinstance(exc, AttachmentEmbeddingFailed)
        if not expired and (isinstance(exc, DocumentParseError) or text_too_long or batch_failed or attempts >= _MAX_ATTEMPTS):
            if text_too_long or batch_failed:
                message = f"附件建索引失败：{exc}"
            elif isinstance(exc, DocumentParseError):
                message = str(exc)
            elif error_code == "INDEX_FAILED":
                message = "附件建索引失败，请稍后重试。"
            else:
                message = "附件解析失败，请重新上传。"
            await _update_job(
                attachment, status="failed", error_message=message, job_lease_until=None,
                phase="failed", previous_phase_seconds=duration, code=error_code,
            )
        else:
            delay = 30 if expired else 2 ** attempts
            await _update_job(attachment, job_lease_until=None, next_attempt_at=now + timedelta(seconds=delay),
                              phase="retry_wait", previous_phase_seconds=duration, code=error_code)
    return True


async def run_attachment_worker(stop: asyncio.Event, pipeline: AttachmentRAGPipeline, *, cloud: bool | None = None) -> None:
    while not stop.is_set():
        try:
            if await process_attachment_job(pipeline, cloud=cloud):
                continue
        except Exception:
            logger.exception("附件队列暂时不可用")
        try:
            await asyncio.wait_for(stop.wait(), timeout=2)
        except asyncio.TimeoutError:
            pass
