from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, TypedDict

from langgraph.graph import MessagesState
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.core.agent_runtime import ResearchBudget
from app.core.exceptions import AppError
from app.modules.conversation.schemas import WorkflowRequest
from app.modules.conversation.workflow import PlanningContext
from app.rag.retriever import HybridRRFRetriever


TeacherID = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
MAX_TEAM_PLANS = 5
MAX_EVIDENCE_QUOTE_LENGTH = 320
_COUNT_NUMBER = r"(?P<number>\d+|[零〇一二两三四五六七八九十百]+)"
_COUNT_END = r"(?=\s*(?:$|[，、。；：！？,.;:!?）)]|负责|承担|参与|即可|就行|就好|来|做))"
_TEACHER_NOUN = r"(?:教师|老师|导师|教授|专家|成员|人)"
_MEMBER_UNIT = (
    rf"(?:人(?!次|类|工)|[位名个]\s*{_TEACHER_NOUN}|"
    rf"[位名]\s*(?:擅长|熟悉|懂|研究|从事)[^，、。；！？,.!?;\n]{{0,24}}?{_TEACHER_NOUN}|[位名]{_COUNT_END})"
)
_MEMBER_AMOUNT = (
    rf"\s*{_COUNT_NUMBER}\s*{_MEMBER_UNIT}"
)
_MEMBER_COUNTS = (
    # 同时有团队总人数和补员目标时，取明确要求新增的人数。
    re.compile(rf"(?:再\s*(?:找|推荐|请|加)|还\s*(?:需(?:要)?|缺|要)|补(?:充|招|齐)?|新增(?:推荐)?){_MEMBER_AMOUNT}"),
    re.compile(rf"人数\s*(?:为|是|[:：=])?\s*{_COUNT_NUMBER}\s*(?:{_MEMBER_UNIT}|{_COUNT_END})"),
    re.compile(
        rf"(?:每套(?:方案)?(?:\s*(?:需(?:要)?|要|有|包含|推荐|匹配|由))?|"
        rf"每组(?:需(?:要)?|要)?)\s*[:：=]?\s*{_MEMBER_AMOUNT}"
    ),
    re.compile(
        rf"(?<!不)(?:推荐|匹配|找(?:出)?|请|邀请|需要|想要|要|希望|给我|安排|组(?:建|成|个)?)"
        rf"(?:一支|一个)?{_MEMBER_AMOUNT}"
    ),
    re.compile(rf"(?:^|[，、；。;,\n]){_MEMBER_AMOUNT}{_COUNT_END}"),
)
_CHINESE_COUNTS = {char: value for value, char in enumerate("零一二三四五六七八九")}
_CHINESE_COUNTS.update({"〇": 0, "两": 2})
_COUNT_NEGATION = re.compile(r"(?:无需|无须|不用|不必|不)(?:需要|想要|要|再|需|想){0,2}\s*$")


def _requested_count(requirement: str) -> int | None:
    for pattern in _MEMBER_COUNTS:
        for match in pattern.finditer(requirement):
            if _COUNT_NEGATION.search(requirement[:match.start()]):
                continue
            number = match["number"]
            return int(number) if number.isdecimal() else _CHINESE_COUNTS.get(number, 10)
    return None


class TeamRecommendRequest(WorkflowRequest):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    requirement: str = Field(min_length=1, max_length=1000)
    college: str | None = Field(default=None, max_length=160)
    count: int = Field(default=3, strict=True, ge=1, le=6)
    plan_count: int = Field(default=3, strict=True, ge=1, le=MAX_TEAM_PLANS)
    # 已有教师用于检索和校验时排除，已有分工用于规划还缺哪些岗位。
    existing_teacher_ids: list[TeacherID] = Field(default_factory=list, max_length=12)
    existing_capabilities: str = Field(default="", max_length=500)
    attachment_ids: list[Annotated[str, StringConstraints(min_length=1, max_length=64)]] = Field(
        default_factory=list, max_length=1,
    )

    @model_validator(mode="after")
    def check_existing(self) -> TeamRecommendRequest:
        if len(self.existing_teacher_ids) != len(set(self.existing_teacher_ids)):
            raise ValueError("已有教师 ID 重复")
        if "count" not in self.model_fields_set:
            count = _requested_count(self.requirement)
            if count is not None:
                if not 1 <= count <= 6:
                    raise ValueError("每套方案支持推荐 1 至 6 位教师")
                self.count = count
        return self


class PlannedRole(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: ShortText
    task: str = Field(min_length=1, max_length=300)
    query: ShortText


class RolePlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    roles: list[PlannedRole] = Field(max_length=6)
    clarification: str = Field(default="", max_length=180)


class ReplacementRole(PlannedRole):
    role_id: int = Field(strict=True, ge=1, le=6)
    requirement_quote: ShortText


class GapReview(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    decision: Literal["keep", "replan"]
    reason: str = Field(min_length=1, max_length=300)
    replacements: list[ReplacementRole] = Field(default_factory=list, max_length=6)

    @model_validator(mode="after")
    def check_decision(self) -> GapReview:
        if (self.decision == "replan") != bool(self.replacements):
            raise ValueError("改岗决定与替换列表不一致")
        return self


class RankedEvidence(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    evidence_id: int = Field(strict=True, ge=1)
    reason: str = Field(min_length=1, max_length=300)


class EvidenceRanking(BaseModel):
    choices: list[RankedEvidence] = Field(max_length=6 * MAX_TEAM_PLANS)


class ProposedMember(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    teacher_id: TeacherID
    role_id: int = Field(strict=True, ge=1, le=6)
    chunk_id: str = Field(min_length=1, max_length=256)
    evidence_quote: str = Field(min_length=4, max_length=MAX_EVIDENCE_QUOTE_LENGTH)
    reason: str = Field(min_length=1, max_length=300)


class TeamDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recommendations: list[ProposedMember] = Field(max_length=6)


class Role(TypedDict):
    role_id: int
    name: str
    task: str
    query: str


@dataclass(slots=True)
class TeamRunContext:
    retriever: HybridRRFRetriever = field(kw_only=True, repr=False)
    on_progress: Callable[[dict[str, Any]], Awaitable[None]] | None = None
    planning: PlanningContext = field(default_factory=PlanningContext, repr=False)
    research_budget: ResearchBudget = field(default_factory=ResearchBudget)
    supplemental_rounds: int = 0
    last_evidence: frozenset[tuple[int, str, str]] | None = None
    stalled_rounds: int = 0
    searches_completed: int = 0
    search_errors: list[AppError] = field(default_factory=list)
    incomplete: bool = False
    tool_keys: set[tuple[str, str, int]] = field(default_factory=set)
    role_versions: dict[int, int] = field(default_factory=dict)
    fallback_plan: TeamPlanSnapshot | None = None

    async def emit(self, kind: str, **fields: Any) -> None:
        if self.on_progress is not None:
            await self.on_progress({"kind": kind, **fields})


@dataclass(frozen=True, slots=True)
class TeamEvidence:
    chunk_id: str
    teacher_id: str
    title: str
    content: str
    source_url: str


class Candidate(TypedDict):
    teacher: dict[str, Any]
    chunks: dict[str, TeamEvidence]


# 第一层按岗位 ID 分组，第二层按教师 ID 分组，同一教师在不同岗位可以有不同证据。
RoleCandidates = dict[int, dict[str, Candidate]]
EvidenceKey = tuple[int, str, str]


@dataclass(frozen=True, slots=True)
class TeamPlanSnapshot:
    roles: list[Role]
    candidates: RoleCandidates
    drafts: list[TeamDraft]
    offered_evidence: dict[EvidenceKey, str]
    incomplete: bool
    search_error_count: int

    async def restore(self, context: TeamRunContext) -> TeamState:
        context.incomplete = self.incomplete
        if context.role_versions:
            await context.emit("planned", roles=self.roles)
        return {
            "roles": self.roles,
            "candidates": self.candidates,
            "drafts": self.drafts,
            "offered_evidence": self.offered_evidence,
            "errors": [],
            "status": "insufficient",
        }


def merge_candidates(previous: RoleCandidates, update: RoleCandidates) -> RoleCandidates:
    """Keep evidence from parallel searches and later lookups for the same role."""
    merged = previous.copy()
    for role_id, found in update.items():
        candidates = merged.get(role_id, {}).copy()
        for teacher_id, incoming in found.items():
            current = candidates.get(teacher_id)
            # 并行工具和后续补查都可能写同一个候选。按片段 ID 合并，并保留已经登记的原文。
            chunks = current["chunks"].copy() if current else {}
            for chunk_id, chunk in incoming["chunks"].items():
                chunks.setdefault(chunk_id, chunk)
            candidates[teacher_id] = {"teacher": incoming["teacher"], "chunks": chunks}
        merged[role_id] = candidates
    return merged


class TeamState(MessagesState, total=False):
    request: TeamRecommendRequest
    project_material: str
    roles: list[Role]
    candidates: Annotated[RoleCandidates, merge_candidates]
    drafts: list[TeamDraft]
    offered_evidence: dict[EvidenceKey, str]
    errors: list[str]
    model_rounds: int
    repair_count: int
    replacement_roles: dict[int, Role]
    pre_replan: TeamPlanSnapshot
    status: Literal["ok", "insufficient", "failed", "clarify"]
    clarification: str



@dataclass(slots=True)
class TeamTaskState:
    college: str | None
    topic: str
    count: int
    last_recommended_ids: list[str] = field(default_factory=list)
    plan_count: int = 3


@dataclass(slots=True)
class TeamMemberRecommendation:
    teacher_id: str
    name: str
    college: str
    title: str | None
    role: str
    evidence_quote: str
    reason: str
    source_url: str
    role_id: int


@dataclass(slots=True)
class TeamPlanOption:
    members: list[TeamMemberRecommendation]
    gaps: list[Role]
    note: str


@dataclass(slots=True)
class TeamPlanResult:
    status: Literal["ok", "insufficient", "clarify"]
    state: TeamTaskState
    members: list[TeamMemberRecommendation]
    note: str
    roles: list[Role] = field(default_factory=list)
    gaps: list[Role] = field(default_factory=list)
    simulated: bool = False
    plans: list[TeamPlanOption] = field(default_factory=list)
