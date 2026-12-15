from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

MAX_SECTIONS = 8
SectionId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,47}$")]
Heading = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]

# 早期文稿只保存固定编号。只在读取旧版本时用此表补标题。
SECTION_TITLES: dict[SectionId, str] = {
    "background": "合作背景与需求",
    "objectives": "合作目标与技术路径",
    "responsibilities": "责任主体与任务分工",
    "timeline": "实施安排与里程碑",
    "deliverables": "交付成果与验收建议",
    "open_items": "待确认事项",
}


class ProposalInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    brief: str = Field(min_length=1, max_length=4000)
    partner: str = Field(default="", max_length=160)
    college: str = Field(default="", max_length=160)
    writing_requirements: str = Field(default="", max_length=1600)
    project_id: str | None = Field(default=None, min_length=1, max_length=80)
    project_revision: int | None = Field(default=None, gt=0)
    attachment_ids: list[str] = Field(default_factory=list, max_length=6)

    @model_validator(mode="after")
    def check_refs(self) -> "ProposalInput":
        if (self.project_id is None) != (self.project_revision is None):
            raise ValueError("项目引用须同时指定项目和资料版本。")
        if len(set(self.attachment_ids)) != len(self.attachment_ids):
            raise ValueError("参考材料有重复。")
        return self


class OutlineItem(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: Heading
    point: str = Field(default="", max_length=400)


class Outline(BaseModel):
    sections: list[OutlineItem] = Field(min_length=1, max_length=MAX_SECTIONS)


class PlanRequest(ProposalInput):
    base_revision: int = Field(default=0, ge=0)
    requested_titles: list[Heading] = Field(default_factory=list, max_length=MAX_SECTIONS)
    previous_token: UUID | None = None


class OutlineEdit(Outline):
    model_config = ConfigDict(extra="forbid")
    outline_token: UUID


class GenerateProposalRequest(OutlineEdit):
    client_turn_id: UUID


class ProposalSection(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    section_id: SectionId
    heading: str = Field(default="", max_length=100)
    markdown: str = Field(min_length=1, max_length=3500)
    evidence_ids: list[str] = Field(default_factory=list, max_length=8)


class ProposalContent(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=160)
    sections: list[ProposalSection] = Field(min_length=1, max_length=MAX_SECTIONS)

    @model_validator(mode="after")
    def order_sections(self) -> "ProposalContent":
        items = {section.section_id: section for section in self.sections}
        if len(items) != len(self.sections):
            raise ValueError("章节编号不能重复。")
        return self


class SaveProposalRequest(ProposalContent):
    base_revision: int = Field(gt=0)


class ProposalEvidence(BaseModel):
    evidence_id: str
    title: str
    excerpt: str
    url: str | None = None
    attachment_id: str | None = None
    source_revision: int | None = None
