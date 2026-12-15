import asyncio
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, Depends, File, Request, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.responses import ok_response
from app.core.config import DATA_ROOT
from app.core.exceptions import AppError
from app.infra.database import get_session
from app.modules.auth.deps import require_current_user
from app.modules.auth.models import User
from app.modules.auth.service import lock_active_account
from app.modules.image.models import UploadedImage

router = APIRouter(prefix="/api/v1/images", tags=["图片管理"])

MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB


def detect_image_type(raw: bytes) -> tuple[str, str] | None:
    """按文件头魔数识别图片类型（不信任扩展名）"""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "image/webp", ".webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", ".gif"
    return None


@router.post("")
async def upload_image(
    request: Request,
    file: UploadFile = File(...),
    user: User = Depends(require_current_user),
    session: AsyncSession = Depends(get_session),
):
    raw = await file.read()
    if not raw:
        raise AppError(code="INVALID_ARGUMENT", message="上传的图片为空。", status_code=400)
    if len(raw) > MAX_IMAGE_BYTES:
        raise AppError(
            code="FILE_TOO_LARGE",
            message="图片大小不能超过 10MB。",
            status_code=400,
        )
    detected = detect_image_type(raw)
    if detected is None:
        raise AppError(
            code="UNSUPPORTED_FILE_TYPE",
            message="仅支持 PNG、JPEG、WebP、GIF 格式图片。",
            status_code=400,
        )

    content_type, ext = detected
    await lock_active_account(session, user.user_id)
    image_id = f"img_{uuid4().hex[:20]}"
    save_dir = DATA_ROOT / "uploads" / "images"
    save_dir.mkdir(parents=True, exist_ok=True)
    save_path = save_dir / f"{image_id}{ext}"
    await asyncio.to_thread(save_path.write_bytes, raw)

    record = UploadedImage(
        image_id=image_id,
        user_id=user.user_id,
        filename=file.filename or f"{image_id}{ext}",
        content_type=content_type,
        bytes_size=len(raw),
        file_path=str(save_path),
    )
    try:
        session.add(record)
        await session.commit()
    except Exception:
        await asyncio.to_thread(save_path.unlink, missing_ok=True)
        raise

    return ok_response(
        request,
        {
            "image_id": record.image_id,
            "filename": record.filename,
            "content_type": record.content_type,
            "bytes": record.bytes_size,
            "url": f"/api/v1/images/{record.image_id}",
        },
    )


@router.get("/{image_id}")
async def view_image(
    image_id: str,
    user: User = Depends(require_current_user),
    session: AsyncSession = Depends(get_session),
):
    record = await session.scalar(
        select(UploadedImage).where(
            UploadedImage.image_id == image_id,
            UploadedImage.user_id == user.user_id,
        )
    )
    if record is None or not Path(record.file_path).is_file():
        raise AppError(
            code="IMAGE_NOT_FOUND",
            message="图片不存在或已过期。",
            status_code=404,
        )
    return FileResponse(path=record.file_path, media_type=record.content_type)
