from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

MemoryField = Literal[
    "academic_role", "discipline", "department", "research_method", "research_capability",
    "research_topic", "research_interest", "preferred_region", "cooperation_mode",
    "project_preference", "response_preference",
]
MemoryCategory = Literal["basic_info", "expertise", "interests", "preferences"]
MemoryOperation = Literal["add", "replace", "forget", "update"]
MemoryCommand = Literal["show", "remember", "replace", "forget", "clear"]
WorkflowMemoryModule = Literal["team", "channel", "project", "proposal"]

WORKFLOW_PROFILE_FIELDS: tuple[MemoryField, ...] = (
    "research_topic", "preferred_region", "cooperation_mode", "project_preference",
)
WORKFLOW_MEMORY_NAMES: dict[str, str] = {
    "team": "组团队", "channel": "拓渠道", "project": "接项目", "proposal": "拟方案",
}

PROFILE_FIELDS: dict[MemoryCategory, tuple[MemoryField, ...]] = {
    "basic_info": ("academic_role", "discipline", "department"),
    "expertise": ("research_method", "research_capability"),
    "interests": ("research_topic", "research_interest"),
    "preferences": ("preferred_region", "cooperation_mode", "project_preference", "response_preference"),
}
CATEGORY_LABELS: dict[MemoryCategory, str] = {
    "basic_info": "基础背景",
    "expertise": "知识与能力",
    "interests": "兴趣与研究方向",
    "preferences": "个人偏好",
}

FIELD_LABELS: dict[MemoryField, str] = {
    "academic_role": "学术身份",
    "discipline": "专业",
    "department": "所在院系",
    "research_method": "熟悉的研究方法或工具",
    "research_capability": "能承担的科研工作",
    "research_topic": "研究方向",
    "research_interest": "长期关注的研究主题",
    "preferred_region": "合作地区偏好",
    "cooperation_mode": "合作方式偏好",
    "project_preference": "项目偏好",
    "response_preference": "回答偏好",
}


# 业务日期按北京时间解释，数据库时间戳仍使用带时区的 datetime。
CAMPUS_TZ = timezone(timedelta(hours=8))


class TeacherHistoryQuery(BaseModel):
    """仅用于查找用户明确指代的历史教师，账号和会话范围由后端提供。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    evidence: str = Field(min_length=1, max_length=280, description="本轮提及以往教师的连续原话")
    mode: Literal["latest", "dates", "topic"]
    topic: str | None = Field(default=None, min_length=1, max_length=80, description="本轮原话中明确的历史主题或教师姓名")
    start_date: date | None = Field(default=None, description="dates 的起始日期，含当天")
    end_date: date | None = Field(default=None, description="dates 的结束日期，含当天")
    other_conversation: bool = False
    recommendations_only: bool = False

    @model_validator(mode="after")
    def validate_scope(self):
        if self.mode == "topic" and not self.topic:
            raise ValueError("按主题回顾需要关键词")
        if self.topic and self.topic not in self.evidence:
            raise ValueError("历史关键词必须来自本轮引文")
        if self.mode == "dates":
            if not self.start_date or not self.end_date or not self.start_date <= self.end_date < date.max:
                raise ValueError("历史日期范围无效")
        elif self.start_date or self.end_date:
            raise ValueError("指定日期必须按日期检索")
        return self


class ProfileAction(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    command: Literal["show", "remember", "replace", "forget"]
    evidence: str = Field(min_length=1, max_length=280, description="本轮明确要求操作账号画像的用户原文")
    field: MemoryField | None = Field(default=None, description="查看指定字段时填写，查看整个画像时留空")


# 结构化输出先约束可操作字段、原文和作用范围，再通过服务端过滤。
class MemoryCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    field: MemoryField
    values: list[str] = Field(default_factory=list, max_length=6)
    operation: MemoryOperation
    target_ref: str | None = Field(default=None, max_length=80, description="局部更新时复制已有条目的 memory_id:revision")
    previous_value: str | None = Field(default=None, max_length=96, description="局部更新时原话明确提及的旧方向")
    scope: Literal["user", "task", "other", "uncertain"]
    evidence: str = Field(min_length=1, max_length=280)


class ProfileUpdateArgs(BaseModel):
    """从当前用户消息提交有原文依据的账号画像变更。"""

    model_config = ConfigDict(extra="forbid")
    edits: list[MemoryCandidate] = Field(max_length=len(FIELD_LABELS), description="没有可写入的变更时传空列表")


PROFILE_UPDATE_TOOL = "update_user_profile"


class MemoryItem(BaseModel):
    memory_id: str
    field: MemoryField
    value: str
    revision: int
    source_turn_ids: list[int] = Field(default_factory=list)
    observed_order: str = ""

    @property
    def reference(self) -> str:
        # 聊天快照按条目 ID 和版本引用画像，重生成时可判断原版本是否仍然有效。
        return f"{self.memory_id}:{self.revision}"


@dataclass(frozen=True, slots=True)
class MemorySource:
    observed_at: datetime
    turn_id: int | None

    @property
    def order(self) -> str:
        # 先按消息的 UTC 时间、再按补齐位数的轮次 ID 排序。不同 Worker 据此得到相同的先后顺序。
        return f"{self.observed_at.astimezone(timezone.utc).isoformat(timespec='microseconds')}:{self.turn_id or 0:020d}"


@dataclass(frozen=True, slots=True)
class MemoryChange:
    written: tuple[MemoryItem, ...] = ()
    removed: int = 0
    processed: bool = False


@dataclass(frozen=True, slots=True)
class MemoryEpisode:
    episode_id: str
    occurred_at: datetime
    teachers: tuple[str, ...]
    selected_teachers: tuple[str, ...]

    @property
    def reference(self) -> str:
        return f"episode:{self.episode_id}"
