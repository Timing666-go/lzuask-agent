from uuid import UUID

from sqlalchemy import ARRAY, String, Text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.common.models import Base, CreatedAtMixin


class TeacherParentChunk(Base, CreatedAtMixin):
    """教师档案父知识块（完整章节上下文存储于 PostgreSQL）"""

    __tablename__ = "teacher_parent_chunks"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    teacher_id: Mapped[str] = mapped_column(String(64), index=True)
    name: Mapped[str] = mapped_column(String(120))
    college: Mapped[str] = mapped_column(String(160), index=True)
    section_path: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    content: Mapped[str] = mapped_column(Text)
