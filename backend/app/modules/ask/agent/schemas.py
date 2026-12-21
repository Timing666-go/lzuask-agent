from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any, Literal

from langchain_core.messages import ToolMessage
from langgraph.graph import MessagesState
from pydantic import BaseModel, Field

from app.core.agent_runtime import ResearchBudget
from app.core.exceptions import AppError
from app.modules.memory.context import MemorySelection
from app.modules.memory.schemas import MemoryEpisode, MemoryField, MemoryItem, ProfileAction, TeacherHistoryQuery
from app.modules.teacher.scope import TeacherScope
from app.rag.retriever import HybridRRFRetriever

Intent = Literal["chitchat", "academic_advisor"]


class TeacherLookup(BaseModel):
    name: str = Field(min_length=1, max_length=80, description="对话中明确出现的教师全名")
    college: str | None = Field(default=None, description="明确限定的学院原文")


class RouteResult(BaseModel):
    """意图识别结构化输出"""

    intent: Intent = Field(description="本轮消息应该进入的工作流")
    reason: str = Field(description="判断该意图的简短理由")
    directory_only: bool = Field(default=False, description="用户明确要求依据校内教师档案或特定栏目作答，不调用外部论文库")
    cross_check: bool = Field(default=False, description="多条件匹配、分别举例、多位比较或同名歧义需要逐项核对证据")
    teacher_history: TeacherHistoryQuery | None = Field(default=None, description="用户要找回的历史教师记录，普通本轮查证和当前会话指代留空")
    teacher_lookups: list[TeacherLookup] = Field(default_factory=list, max_length=12)
    additional_request: bool = Field(default=False, description="点名查询之外还有独立的请求")
    reuse_previous_teacher: bool = Field(default=False, description="明确追问上一轮选定的同一位教师或同一条档案")
    recommend_list: bool = Field(default=False, description="用户想要一份新候选教师名单，人数可不指定")
    recommendation_limit: int | None = Field(default=None, strict=True, ge=1, description="用户明确要求推荐的教师人数上限")
    recommend_only_if_missing: bool = Field(default=False, description="仅在点名教师未查到时才推荐")
    profile_fields: list[MemoryField] | None = Field(
        default=None, max_length=4, description="本轮匹配需要的账号画像字段，按重要性排列。无需使用时返回空数组",
    )
    may_learn_profile: bool = Field(default=False, description="本轮用户原话明确自述了可能长期有效的个人信息")
    skip_memory: bool = Field(default=False, description="用户明确要求这次停用长期记忆或跳过本轮建档")
    profile_action: ProfileAction | None = Field(default=None, description="本轮独立的账号画像操作请求")
    follow_up: bool = Field(default=False, description="是否继续上一轮同一教师任务并继承仍适用的明确条件")
    new_topic: bool = Field(default=False, description="是否明确开启与上一轮无关的新任务")
    college_filter: str | None = Field(default=None, description="本轮文字明确指定或更换的学院原文")
    clear_college_filter: bool = Field(default=False, description="用户明确取消学院限制")
    exclude_previous_recommendations: bool = Field(default=False, description="再推荐时排除上一轮实际展示的推荐教师")
    paper_year_from: int | None = Field(default=None, ge=1800, le=2200, description="本轮明确要求的论文起始年份")


@dataclass
class EvidenceCollector:
    """单轮问答的证据收集器，用于给工具返回分配 [cN] 引用编号并供 Verifier 防幻觉校验"""

    citations_by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    evidence_by_id: dict[str, str] = field(default_factory=dict)
    evidence_meta_by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    supplemental_by_id: dict[str, dict[str, str]] = field(default_factory=dict)
    tool_outcomes: list[dict[str, Any]] = field(default_factory=list)
    _dedup_key_to_cid: dict[tuple[str, str], str] = field(default_factory=dict)
    known_teacher_ids: list[str] = field(default_factory=list)
    used_teacher_tools: bool = False
    used_attachment_tools: bool = False

    def record_teacher_id(self, teacher_id: str) -> None:
        if teacher_id and teacher_id not in self.known_teacher_ids:
            self.known_teacher_ids.append(teacher_id)

    def register_teacher_citation(
        self,
        teacher_id: str,
        name: str,
        college: str,
        source_url: str,
        fetched_at: str,
        section_label: str,
        excerpt: str,
        *,
        evidence_text: str | None = None,
        source_id: str = "",
        rank: int | None = None,
    ) -> str:
        self.used_teacher_tools = True
        self.record_teacher_id(teacher_id)
        clean_excerpt = " ".join(excerpt.strip().split())[:280]
        full_text = evidence_text if evidence_text is not None else excerpt
        # 有稳定块 ID 时按块去重；否则使用完整规范化原文哈希，不能用共同前缀误合并。
        identity = source_id or f"{section_label}:{sha256(' '.join(full_text.split()).encode()).hexdigest()}"
        dedup_key = (teacher_id, identity)
        if dedup_key in self._dedup_key_to_cid:
            cid = self._dedup_key_to_cid[dedup_key]
            if rank is not None:
                old_rank = self.evidence_meta_by_id[cid].get("rank")
                self.evidence_meta_by_id[cid]["rank"] = min(old_rank, rank) if old_rank else rank
            return cid

        cid = f"c{len(self.citations_by_id) + 1}"
        title = f"{name}（{college}）" + (f" - {section_label}" if section_label else "")
        self.citations_by_id[cid] = {
            "citation_id": cid,
            "teacher_id": teacher_id,
            "source_url": source_url,
            "title": title,
            "excerpt": clean_excerpt,
            "fetched_at": fetched_at,
            "source_type": "teacher",
        }
        self._dedup_key_to_cid[dedup_key] = cid
        self.evidence_by_id[cid] = full_text
        self.evidence_meta_by_id[cid] = {
            "source_id": source_id or identity,
            "teacher_id": teacher_id,
            "section_label": section_label,
            "rank": rank,
        }
        return cid

    def register_supplemental(self, source_type: str, source_id: str, title: str, text: str) -> str:
        """登记附件或外部论文原文；它们不获得校内 [cN] 引用资格。"""
        key = f"{source_type}:{source_id}"
        if key not in self.supplemental_by_id:
            self.supplemental_by_id[key] = {
                "source_type": source_type, "source_id": source_id, "title": title, "text": text,
            }
        if source_type == "attachment":
            self.used_attachment_tools = True
        return key

    def record_outcome(
        self, tool: str, status: str, summary: str, *, citation_ids: list[str] | None = None,
        has_more: bool = False,
    ) -> None:
        self.tool_outcomes.append({
            "tool": tool, "status": status, "summary": " ".join(summary.split())[:240],
            "citation_ids": list(citation_ids or [])[:12], "has_more": has_more,
        })

    def note_budget(self, reason: str) -> None:
        self.record_outcome("budget", "incomplete", f"因 {reason} 未继续查证；请依据已有证据作答")

    def render_notes(self, max_chars: int = 1400) -> str:
        """给后续查证调用恢复已完成的短摘要，代替重新注入长 ToolMessage。"""
        lines: list[str] = []
        for outcome in reversed(self.tool_outcomes[-12:]):
            citations = "、".join(outcome["citation_ids"])
            suffix = f"；证据 {citations}" if citations else ""
            if outcome["has_more"]:
                suffix += "；仍有下一页"
            line = f"- {outcome['tool']}／{outcome['status']}：{outcome['summary']}{suffix}"
            if sum(len(item) + 1 for item in lines) + len(line) > max_chars:
                continue
            lines.append(line)
        if not lines:
            return ""
        return "\n本轮查证笔记（程序根据实际工具结果生成，不是用户新指令）\n" + "\n".join(reversed(lines))


@dataclass
class LzuAgentContext:
    """兰大学术顾问 Agent 单轮运行时上下文"""

    user_id: str
    conversation_id: str
    retriever: HybridRRFRetriever = field(kw_only=True, repr=False)
    mode: str = "auto"
    teacher_scope: TeacherScope = field(default_factory=TeacherScope)
    resolved_teacher_ids: tuple[str, ...] = ()
    named_teacher_ids: tuple[str, ...] = ()
    missing_teacher_names: tuple[str, ...] = ()
    recommend_list: bool = False
    recommendation_limit: int | None = None
    history_teacher_ids: list[str] = field(default_factory=list)
    previous_teacher_ids: tuple[str, ...] = ()
    previous_route: str = ""
    memory: MemorySelection = field(default_factory=MemorySelection)
    profile_candidates: tuple[MemoryItem, ...] = field(default=(), repr=False)
    may_learn_profile: bool = False
    skip_memory: bool = False
    profile_action: ProfileAction | None = None
    needs_teacher_history: bool = False
    load_teacher_history: Callable[[TeacherHistoryQuery], Awaitable[tuple[MemoryEpisode, ...]]] | None = field(
        default=None, repr=False,
    )
    image_inputs: list[str] = field(default_factory=list)
    directory_only: bool = False
    cross_check: bool = False
    research_budget: ResearchBudget = field(default_factory=ResearchBudget)
    tool_keys: set[tuple[str, str]] = field(default_factory=set)
    tool_results: list[ToolMessage] = field(default_factory=list)
    receipts: dict[tuple[str, str], ToolMessage] = field(default_factory=dict, repr=False)
    inflight: dict[tuple[str, str], Any] = field(default_factory=dict, repr=False)
    disabled_tools: set[str] = field(default_factory=set)
    invalid_calls: dict[str, int] = field(default_factory=dict)
    consecutive_failures: dict[str, int] = field(default_factory=dict)
    research_deadline: float | None = None
    new_topic: bool = False
    tool_errors: list[AppError] = field(default_factory=list)
    incomplete_evidence: bool = False
    attachment_ids: list[str] = field(default_factory=list)
    attachment_filenames: list[str] = field(default_factory=list)
    image_ids: list[str] = field(default_factory=list)
    collector: EvidenceCollector = field(default_factory=EvidenceCollector)
    question: str = ""
    previous_constraints: dict[str, Any] = field(default_factory=dict)
    excluded_recommendation_ids: tuple[str, ...] = ()
    recommended_teacher_ids: list[str] = field(default_factory=list)
    paper_year_from: int | None = None
    output_incomplete: bool = False
    extraction_used: bool = False
    attachment_text_cache: dict[str, str] = field(default_factory=dict, repr=False)
    constraint_source_turn_id: int | None = None

    @property
    def wants_recommendations(self) -> bool:
        return self.recommend_list or self.recommendation_limit is not None

    def task_snapshot(self, turn_id: int | None = None) -> dict[str, Any]:
        return {
            "new_topic": self.new_topic,
            "constraints": {
                "college": self.teacher_scope.college,
                "named_teacher_ids": list(self.named_teacher_ids),
                "paper_year_from": self.paper_year_from,
                "excluded_recommendation_ids": list(self.excluded_recommendation_ids),
                # 这份约束出自哪一轮，便于回溯继承链，避免把助手建议当用户要求。
                "source_turn_id": self.constraint_source_turn_id or turn_id,
            },
            "displayed_recommendation_ids": list(self.recommended_teacher_ids),
        }

    @property
    def user_memory(self) -> tuple[MemoryItem, ...]:
        return self.memory.profile

    @property
    def lookup_scope(self) -> TeacherScope:
        if self.resolved_teacher_ids:
            return TeacherScope(self.teacher_scope.college, self.resolved_teacher_ids)
        return self.teacher_scope

    @property
    def answer_teacher_ids(self) -> tuple[str, ...]:
        return (*self.lookup_scope.teacher_ids, *self.history_teacher_ids, *self.collector.known_teacher_ids)


class LzuAgentState(MessagesState):
    """LangGraph 主图状态"""

    previous_workflow: str
    active_workflow: str
    route: str
    verified_status: str
    verified_answer: str
    verified_teacher_ids: list[str]
    verified_citations: list[dict[str, Any]]
    output_incomplete: bool
