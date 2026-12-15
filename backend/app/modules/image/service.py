import asyncio
import base64
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.image.models import UploadedImage


async def load_image_inputs(session: AsyncSession, user_id: str, image_ids: list[str]) -> list[str]:
    """从当前账号的图片记录构造模型可读的数据地址，保持上传顺序。"""
    if not image_ids:
        return []
    rows = (await session.scalars(select(UploadedImage).where(
        UploadedImage.user_id == user_id, UploadedImage.image_id.in_(image_ids),
    ))).all()
    by_id = {row.image_id: row for row in rows}
    images = []
    for image_id in image_ids:
        record = by_id.get(image_id)
        if record is None:
            raise AppError("IMAGE_NOT_FOUND", "所选图片不存在或已过期，请重新上传。", 404)
        try:
            raw = await asyncio.to_thread(Path(record.file_path).read_bytes)
        except FileNotFoundError as exc:
            raise AppError("IMAGE_NOT_FOUND", "所选图片不存在或已过期，请重新上传。", 404) from exc
        images.append(f"data:{record.content_type};base64,{base64.b64encode(raw).decode('ascii')}")
    return images
