from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.common.models import Base, CreatedAtMixin, UpdatedAtMixin

COMPLETED_TURN_STATUSES = ("answered", "insufficient_evidence")


class Conversation(Base, CreatedAtMixin, UpdatedAtMixin):
    """用户会话表"""

    __tablename__ = "conversations"

    conversation_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        index=True,
    )
    title: Mapped[str] = mapped_column(String(200), default="")
    module: Mapped[str] = mapped_column(String(16), server_default="ask")


class ConversationTurn(Base, CreatedAtMixin, UpdatedAtMixin):
    """会话问答轮次快照表（与前端 ConversationTurn 完全同形）"""

    __tablename__ = "conversation_turns"
    __table_args__ = (
        UniqueConstraint("conversation_id", "turn_index", name="uq_conv_turn_index"),
        Index("uq_conv_client_turn_id", "conversation_id", "client_turn_id", unique=True),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("conversations.conversation_id", ondelete="CASCADE"),
        index=True,
    )
    turn_index: Mapped[int] = mapped_column(Integer, index=True)
    client_turn_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    attempt_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    attempt_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    request_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    workflow_result: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    question: Mapped[str] = mapped_column(Text)
    college: Mapped[str] = mapped_column(String(120), default="")
    status: Mapped[str] = mapped_column(String(32), default="pending")
    route: Mapped[str] = mapped_column(String(32), default="")
    answer_text: Mapped[str] = mapped_column(Text, default="")
    teacher_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    citations: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    image_urls: Mapped[list[str]] = mapped_column(JSONB, default=list)
    attachments: Mapped[list[dict[str, str]]] = mapped_column(JSONB, default=list)


class TurnStep(Base):
    """未完成轮次的内部检查点，不经会话详情接口返回。"""

    __tablename__ = "conversation_turn_steps"

    turn_id: Mapped[int] = mapped_column(ForeignKey("conversation_turns.id", ondelete="CASCADE"), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), primary_key=True)
    signature: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
