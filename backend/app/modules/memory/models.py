from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.common.models import Base, UpdatedAtMixin


class UserMemoryProfile(Base, UpdatedAtMixin):
    __tablename__ = "user_memory_profiles"

    user_id: Mapped[str] = mapped_column(ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True)
    # 每个账号一份画像。items 存当前条目，field_events 记录整组替换与单值删除的截止时间，cleared_after 约束全账号。
    # 删除条目时保留对应时间，避免入队较早的任务在处理延迟后重新写回旧值。
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    field_events: Mapped[dict[str, str]] = mapped_column(JSONB, default=dict)
    cleared_after: Mapped[str] = mapped_column(String(64), default="")
    revision: Mapped[int] = mapped_column(Integer, default=0)


class UserMemoryJob(Base):
    __tablename__ = "user_memory_jobs"
    __table_args__ = (Index("ix_user_memory_jobs_due", "status", "available_at", "turn_id"),)

    # 一个对话轮次最多一条提取任务，重试继续使用同一条任务。
    turn_id: Mapped[int] = mapped_column(ForeignKey("conversation_turns.id", ondelete="CASCADE"), primary_key=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    # 等待处理时是下次可领的时刻，领取后用作租约到期时间。attempts 同时标识当前领取批次。
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    # 缓存过滤后的候选变更。None 表示还未提取，空列表表示已提取但没有可写内容。
    candidates: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)


class UserMemoryEpisode(Base):
    __tablename__ = "user_memory_episodes"
    __table_args__ = (Index("ix_user_memory_episodes_due", "index_due_at"),)

    # 一次成功回答的 attempt_id 同时是事件版本和 Milvus 主键。
    episode_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    # 删除会话后保留待清理的索引 ID。还原事件正文时始终回查原会话及归属。
    turn_id: Mapped[int | None] = mapped_column(
        ForeignKey("conversation_turns.id", ondelete="SET NULL"), index=True,
    )
    index_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())
