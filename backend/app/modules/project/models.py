from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.common.models import Base, CreatedAtMixin


class ProjectDocument(Base, CreatedAtMixin):
    __tablename__ = "project_documents"

    document_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    filename: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20))
    page_count: Mapped[int]
    parser: Mapped[str] = mapped_column(String(40))


class ProjectOpportunity(Base):
    __tablename__ = "project_opportunities"

    project_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    document_id: Mapped[str | None] = mapped_column(ForeignKey("project_documents.document_id"))
    project_code: Mapped[str | None] = mapped_column(String(80))
    project_level: Mapped[str | None] = mapped_column(String(20))
    year: Mapped[int | None]
    guide_status: Mapped[str | None] = mapped_column(String(20))
    page_start: Mapped[int | None]
    page_end: Mapped[int | None]
    guide_fields: Mapped[dict | None] = mapped_column(JSONB)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    title: Mapped[str] = mapped_column(String(240))
    organization: Mapped[str] = mapped_column(String(240))
    summary: Mapped[str] = mapped_column(Text)
    tags: Mapped[list[str]] = mapped_column(JSONB)
    conditions: Mapped[list[str]] = mapped_column(JSONB)
    source_title: Mapped[str] = mapped_column(String(360))
    source_url: Mapped[str] = mapped_column(Text)
    source_excerpt: Mapped[str] = mapped_column(Text)
    source_revision: Mapped[int] = mapped_column(Integer, server_default="1")
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closes_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published: Mapped[bool] = mapped_column(Boolean, server_default="true")
    owner_user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.user_id", ondelete="CASCADE"), index=True,
    )


class ProjectParentChunk(Base):
    __tablename__ = "project_parent_chunks"

    parent_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("project_opportunities.project_id", ondelete="CASCADE"), unique=True,
    )
    content: Mapped[str] = mapped_column(Text)


class ProjectBookmark(Base, CreatedAtMixin):
    __tablename__ = "project_bookmarks"

    user_id: Mapped[str] = mapped_column(ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("project_opportunities.project_id", ondelete="CASCADE"), primary_key=True,
    )
