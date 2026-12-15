from typing import Any

from sqlalchemy import Boolean, ForeignKey, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.common.models import Base, CreatedAtMixin


class ProposalRevision(Base, CreatedAtMixin):
    """每次生成或保存产生不可变版本。并发生成可以保存为旁支。"""

    __tablename__ = "proposal_revisions"

    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.conversation_id", ondelete="CASCADE"), primary_key=True,
    )
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    base_revision: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(16))
    became_current: Mapped[bool] = mapped_column(Boolean)
    content: Mapped[dict[str, Any]] = mapped_column(JSONB)
    inputs: Mapped[dict[str, Any]] = mapped_column(JSONB)
    sources: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    attachments: Mapped[list[dict[str, str]]] = mapped_column(JSONB)


class PendingOutline(Base):
    """一份会话只有一份待确认大纲。令牌随保存更新，防止另一窗口确认旧内容。"""
    __tablename__ = "proposal_pending_outlines"

    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.conversation_id", ondelete="CASCADE"), primary_key=True,
    )
    token: Mapped[str] = mapped_column(String(36))
    base_revision: Mapped[int] = mapped_column(Integer)
    inputs: Mapped[dict[str, Any]] = mapped_column(JSONB)
    sections: Mapped[list[dict[str, str]]] = mapped_column(JSONB)
    attachments: Mapped[list[dict[str, str]]] = mapped_column(JSONB)
