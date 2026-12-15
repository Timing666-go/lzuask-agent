import asyncio
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile
from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.responses import ok_response
from app.core.exceptions import AppError
from app.infra.database import get_session
from app.modules.attachment.models import Attachment, TeacherDocument
from app.modules.attachment.service import AttachmentService
from app.modules.auth.deps import require_current_user
from app.modules.auth.models import User
from app.modules.teacher.document_match import match_page, pages

router = APIRouter(prefix="/api/v1/attachments", tags=["附件管理"])


@router.post("")
async def upload_attachment(
    request: Request,
    file: UploadFile = File(...),
    conversation_id: str | None = Form(default=None),
    teacher_document: bool = Form(default=False),
    user: User = Depends(require_current_user),
    session: AsyncSession = Depends(get_session),
):
    service = AttachmentService(session)
    data = await service.upload(
        user.user_id,
        file,
        conversation_id=conversation_id,
        request_id=request.state.request_id,
        teacher_document=teacher_document,
    )
    return ok_response(request, data)


@router.get("/teacher-history")
async def teacher_history(
    request: Request, user: User = Depends(require_current_user), session: AsyncSession = Depends(get_session),
):
    now = datetime.now(timezone.utc)
    rows = await session.execute(
        select(Attachment.attachment_id, Attachment.filename, Attachment.status, Attachment.error_message,
               Attachment.expires_at, TeacherDocument.updated_at, TeacherDocument.last_page)
        .join(TeacherDocument).where(
            Attachment.user_id == user.user_id,
            or_(Attachment.expires_at > now, TeacherDocument.last_page > 0),
        ).order_by(TeacherDocument.updated_at.desc())
    )
    return ok_response(request, {"items": [{
        "attachment_id": row.attachment_id, "filename": row.filename,
        "status": "ready" if row.last_page else row.status, "ready": bool(row.last_page) or row.status == "ready",
        "message": row.error_message, "updated_at": row.updated_at,
        "last_page": row.last_page, "expired": row.expires_at <= now,
    } for row in rows]})


@router.get("/teacher-history/{attachment_id}")
async def saved_notes(
    attachment_id: str, request: Request,
    user: User = Depends(require_current_user), session: AsyncSession = Depends(get_session),
):
    results = await session.scalar(
        select(TeacherDocument.results).join(Attachment).where(
            TeacherDocument.attachment_id == attachment_id, Attachment.user_id == user.user_id,
        )
    )
    if results is None:
        raise AppError("DOCUMENT_NOT_FOUND", "文档记录不存在。", 404)
    return ok_response(request, results)


@router.delete("/teacher-history/{attachment_id}", status_code=204)
async def delete_teacher_history(
    attachment_id: str, user: User = Depends(require_current_user), session: AsyncSession = Depends(get_session),
):
    await session.execute(delete(TeacherDocument).where(
        TeacherDocument.attachment_id == attachment_id,
        TeacherDocument.attachment_id.in_(select(Attachment.attachment_id).where(Attachment.user_id == user.user_id)),
    ))
    await session.commit()
    return Response(status_code=204)


@router.get("/{attachment_id}")
async def get_attachment_status(
    request: Request,
    attachment_id: str,
    user: User = Depends(require_current_user),
    session: AsyncSession = Depends(get_session),
):
    service = AttachmentService(session)
    data = await service.get_attachment(user.user_id, attachment_id)
    return ok_response(request, data)


@router.get("/{attachment_id}/teacher-source")
async def teacher_source(
    request: Request, attachment_id: str, response: Response,
    user: User = Depends(require_current_user), session: AsyncSession = Depends(get_session),
):
    """阅读全文不需要先生成批注。分段只用于模型调用和原文定位。"""
    attachment, = await AttachmentService(session).resolve_attachments(user.user_id, [attachment_id])
    parts = pages(attachment.full_text or "")
    if not parts:
        raise AppError("DOCUMENT_PAGE_MISSING", "没有可读取的正文，请检查文件内容。", 400)
    response.headers["Cache-Control"] = "private, no-store"
    return ok_response(request, {"sections": parts})


@router.post("/{attachment_id}/teacher-notes")
async def teacher_notes(
    request: Request,
    attachment_id: str,
    page: int = Query(1, ge=1),
    user: User = Depends(require_current_user),
    session: AsyncSession = Depends(get_session),
):
    attachment, = await AttachmentService(session).resolve_attachments(user.user_id, [attachment_id])
    cached = await session.scalar(select(TeacherDocument.results[str(page)]).where(
        TeacherDocument.attachment_id == attachment_id,
    ))
    parts = pages(attachment.full_text or "")
    if page > len(parts):
        raise AppError("DOCUMENT_PAGE_MISSING", "没有可分析的正文，请检查文件内容。", 400)
    if cached is not None and cached["text"] == parts[page - 1]:
        return ok_response(request, cached)
    allowed, retry_after = request.app.state.ask_limiter.check(user.user_id)
    if not allowed:
        raise AppError("RATE_LIMITED", "请求过于频繁，请稍后再试。", 429, retry_after=retry_after)
    # 在等待模型及向量查询前归还数据库连接。
    await session.close()
    try:
        async with asyncio.timeout(145):
            result = await match_page(parts[page - 1], request.app.state.rag.retriever)
    except TimeoutError as exc:
        raise AppError("DOCUMENT_TIMEOUT", "文档分析超时，请重试本段。", 504) from exc
    data = {
        **result, "text": parts[page - 1], "page": page, "pages": len(parts),
    }
    # 原子合并不同页。删除历史后，即使仍有分析在执行也不会重建该记录。
    await session.execute(update(TeacherDocument).where(
        TeacherDocument.attachment_id == attachment_id,
    ).values(last_page=page, results=TeacherDocument.results.concat({str(page): data})))
    await session.commit()
    return ok_response(request, data)
