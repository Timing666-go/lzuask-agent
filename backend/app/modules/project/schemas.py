from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

ProjectKind = Literal["program_guide", "framework_agreement", "enterprise_challenge"]
ProjectStatus = Literal["open", "closed", "review", "cooperation"]


class ProjectSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    q: str = Field(min_length=1, max_length=120)
    kind: ProjectKind | None = None
    saved_only: bool = False
    client_turn_id: UUID


class ProjectCard(BaseModel):
    project_id: str
    project_code: str | None = None
    project_level: str | None = None
    year: int | None = None
    guide_status: str | None = None
    page_start: int | None = None
    page_end: int | None = None
    guide_fields: dict | None = None
    semantic_match: bool = False
    kind: ProjectKind
    title: str
    organization: str
    summary: str
    tags: list[str]
    conditions: list[str]
    source_title: str
    source_url: str
    source_excerpt: str
    source_revision: int
    published_at: datetime | None
    closes_at: datetime | None
    status: ProjectStatus
    saved: bool
    matched_terms: list[str]


class ProjectSearchResult(BaseModel):
    items: list[ProjectCard]
    total: int
    saved_count: int
    notice: str = ""
