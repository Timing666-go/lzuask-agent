from collections.abc import Sequence
from difflib import SequenceMatcher
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.memory.context import MemorySelection, select_memory
from app.modules.memory.extraction import skip_profile, value_key
from app.modules.memory.schemas import MemoryField, MemoryItem, WorkflowMemoryModule
from app.modules.memory.service import read_profile

_TEACHER_FIELDS = frozenset((
    "research_topic", "research_capability", "research_method", "research_interest",
    "discipline", "department", "academic_role", "cooperation_mode",
))
_WORKFLOW_FIELDS: dict[WorkflowMemoryModule, tuple[MemoryField, ...]] = {
    "team": ("research_topic", "cooperation_mode"),
    "channel": ("research_topic", "preferred_region", "cooperation_mode"),
    "project": ("research_topic", "project_preference"),
    "proposal": ("research_topic", "cooperation_mode", "project_preference"),
}


def _profile_order(question: str, item: MemoryItem) -> tuple[bool, bool, int]:
    value = value_key(item.value)
    matched = SequenceMatcher(None, question, value, autojunk=False).find_longest_match().size
    mentioned = value in question or matched >= 3
    # 半年未确认只降低优先级，用户明确点名时仍可取回，不按年龄强制删除科研方向。
    cutoff = (datetime.now(timezone.utc) - timedelta(days=180)).isoformat()
    stale = bool(item.observed_order and item.observed_order < cutoff)
    return not mentioned, stale, -matched


def _rank_profile(
    items: Sequence[MemoryItem], question: str, *, fields: Sequence[MemoryField],
) -> tuple[MemoryItem, ...]:
    allowed = set(fields)
    query = value_key(question[:600])
    ranked = sorted(
        sorted((item for item in items if item.field in allowed),
               key=lambda item: (item.observed_order, item.revision), reverse=True),
        key=lambda item: _profile_order(query, item),
    )
    # 选中的字段各先保留一条，再按相关性补充这些字段的其他取值。
    first_by_field: dict[MemoryField, MemoryItem] = {}
    for item in ranked:
        first_by_field.setdefault(item.field, item)
    priority = [first_by_field[field] for field in dict.fromkeys(fields) if field in first_by_field]
    return (*priority, *(item for item in ranked if item not in priority))


def select_teacher_profile(
    items: Sequence[MemoryItem], question: str, *, fields: Sequence[MemoryField],
) -> tuple[MemoryItem, ...]:
    return _rank_profile(items, question, fields=tuple(field for field in fields if field in _TEACHER_FIELDS))


async def retrieve_workflow_profile(
    session: AsyncSession, user_id: str, question: str, *, module: WorkflowMemoryModule,
) -> MemorySelection:
    if skip_profile(question):
        return MemorySelection()
    items = await read_profile(session, user_id)
    ranked = _rank_profile(items, question, fields=_WORKFLOW_FIELDS[module])
    return select_memory(MemorySelection(profile=ranked), available_tokens=192)


async def retrieve_user_context(
    session: AsyncSession,
    user_id: str,
    question: str,
    *,
    allow_teacher_profile: bool,
    previous_refs: list[str] | None = None,
    profile_items: Sequence[MemoryItem] | None = None,
) -> MemorySelection:
    if skip_profile(question) or previous_refs == []:
        return MemorySelection()

    items = await read_profile(session, user_id) if profile_items is None else profile_items
    if previous_refs is not None:
        # 重生成只读快照里的有效引用。画像改动、清空或会话删除都会让旧版本失效。
        by_ref = {item.reference: item for item in items}
        items = [by_ref[ref] for ref in previous_refs if ref in by_ref]

    profile = ()
    if allow_teacher_profile and previous_refs is not None:
        profile = tuple(item for item in items if item.field in _TEACHER_FIELDS)
    preferences = [item for item in items if item.field == "response_preference"]
    if previous_refs is None:
        preferences.sort(key=lambda item: -item.revision)

    return select_memory(MemorySelection(profile=profile, response_preferences=tuple(preferences)))
