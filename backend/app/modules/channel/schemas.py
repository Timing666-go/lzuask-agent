from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.modules.conversation.schemas import WorkflowRequest


CooperationPurpose = Literal["joint_application", "technology_transfer", "pilot_validation"]
RiskStatus = Literal["clear", "flagged", "unverified"]


class ChannelSearchRequest(WorkflowRequest):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    requirement: str = Field(min_length=2, max_length=500)
    purpose: CooperationPurpose | None = None
    region: str = Field(default="", max_length=35)


class SearchPlan(BaseModel):
    expanded_requirement: str = Field(default="", max_length=160)
    fallback_topic: str = Field(default="", max_length=32)
    topic: str = Field(min_length=2, max_length=80)
    application: str = Field(default="", max_length=65)
    engineering: str = Field(default="", max_length=65)


class CompanyDraft(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    company_name: str
    business_scope: str = ""
    research_need_quote: str = ""
    parent_group: str = ""
    parent_quote: str = Field(default="", description="同时包含公司名及其所属集团名、明确隶属关系的连续原文")
    source_ids: list[int] = Field(default_factory=list)


class CompanyDrafts(BaseModel):
    companies: list[CompanyDraft] = Field(default_factory=list)


@dataclass(frozen=True)
class SearchHit:
    title: str
    url: str
    snippet: str
    site: str = ""
    published_at: str = ""


class CompanyCheck(BaseModel):
    name: str = ""
    credit_code: str = ""
    registration_status: str = ""
    business_products: list[str] = Field(default_factory=list)
    # 风险项尚未查齐时保留待核验状态。
    risk_status: RiskStatus = "unverified"
    risk_items: list[str] = Field(default_factory=list)
    checked_at: datetime | None = None
    note: str = ""


class CompanySource(BaseModel):
    title: str
    url: str


class ChannelCompany(BaseModel):
    company_name: str
    business_scope: str = ""
    research_need: str = ""
    parent_group: str = ""
    sources: list[CompanySource] = Field(default_factory=list)


class ChannelSearchResult(BaseModel):
    expanded_requirement: str = ""
    companies: list[ChannelCompany]
    warnings: list[str] = Field(default_factory=list)

