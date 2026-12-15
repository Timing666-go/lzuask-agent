from sqlalchemy import ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.common.models import Base, CreatedAtMixin


class UploadedImage(Base, CreatedAtMixin):
    """用户上传图片元数据表"""

    __tablename__ = "uploaded_images"

    image_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        index=True,
    )
    filename: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(80))
    bytes_size: Mapped[int] = mapped_column(Integer)
    file_path: Mapped[str] = mapped_column(Text)
