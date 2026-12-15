from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.common.models import Base, CreatedAtMixin, UpdatedAtMixin


class Attachment(Base, CreatedAtMixin, UpdatedAtMixin):
    """用户上传附件元数据与解析结果表（持久化在 PG，支持多用户与多实例隔离）"""

    __tablename__ = "attachments"

    attachment_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        index=True,
    )
    conversation_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("conversations.conversation_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    filename: Mapped[str] = mapped_column(String(255))
    file_path: Mapped[str] = mapped_column(Text)
    parse_profile: Mapped[str] = mapped_column(Text, server_default="local")
    status: Mapped[str] = mapped_column(String(32), default="parsing")
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    full_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    job_attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    job_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    index_key: Mapped[str | None] = mapped_column(String(96), nullable=True)
    cleaned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    phase: Mapped[str | None] = mapped_column(String(24), nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retry_base_attempt: Mapped[int] = mapped_column(Integer, server_default="0")


class TeacherDocument(Base, CreatedAtMixin, UpdatedAtMixin):
    """只有文档找教师的上传才入历史。已分析段落及批注独立于原始附件的清理周期。"""

    __tablename__ = "teacher_documents"

    attachment_id: Mapped[str] = mapped_column(
        ForeignKey("attachments.attachment_id", ondelete="CASCADE"), primary_key=True,
    )
    last_page: Mapped[int] = mapped_column(Integer, server_default="0")
    results: Mapped[dict] = mapped_column(JSONB, server_default="{}")


class AttachmentEvent(Base, CreatedAtMixin):
    __tablename__ = "attachment_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    attachment_id: Mapped[str] = mapped_column(ForeignKey("attachments.attachment_id", ondelete="CASCADE"), index=True)
    attempt: Mapped[int] = mapped_column(Integer)
    phase: Mapped[str] = mapped_column(String(24))
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
