from hashlib import sha256
from uuid import uuid4

from langchain_core.exceptions import OutputParserException
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_runtime import record as observe_profile
from app.core.exceptions import AppError
from app.modules.auth.service import lock_active_account
from app.modules.memory.episodes import EPISODE_CLEAR_EVENT, invalidate_episodes
from app.modules.memory.extraction import (
    extract_candidates,
    filter_candidates,
    forgotten_profile_field,
    value_key,
)
from app.modules.memory.models import UserMemoryProfile
from app.modules.memory.schemas import (
    CATEGORY_LABELS,
    FIELD_LABELS,
    PROFILE_FIELDS,
    MemoryCandidate,
    MemoryChange,
    MemoryCommand,
    MemoryField,
    MemoryItem,
    MemorySource,
)

_ITEMS = TypeAdapter(list[MemoryItem])
_SINGLE_VALUE_FIELDS = {"academic_role", "discipline", "department"}
_ACADEMIC_FIELDS = tuple(field for field in FIELD_LABELS if field != "response_preference")


async def read_profile(session: AsyncSession, user_id: str) -> list[MemoryItem]:
    payload = await session.scalar(
        select(UserMemoryProfile.items).where(UserMemoryProfile.user_id == user_id)
    )
    return _ITEMS.validate_python(payload or [])


async def current_topics(session: AsyncSession, user_id: str, source: MemorySource) -> tuple[MemoryItem, ...]:
    # 迟到的任务不能引用用户在它之后才提供的方向。
    topics = [item for item in await read_profile(session, user_id)
              if item.field == "research_topic" and item.observed_order < source.order]
    return tuple(sorted(topics, key=lambda item: item.observed_order, reverse=True)[:16])


def _merge_field(
    before: list[MemoryItem], edits: list[MemoryCandidate], source: MemorySource, revision: int,
    events: dict[str, str],
) -> tuple[list[MemoryItem], MemoryChange]:
    """整组替换截断旧事件；独立方向只与同值的写入、删除比较，不受其他方向完成顺序影响。"""
    field, event = edits[0].field, source.order
    if event <= events.get(field, ""):
        observe_profile("profile_reject", field=field, reason="outdated_field")
        return before, MemoryChange()
    prefix = f"removed:{field}:"

    def marker(key: str) -> str:
        # 不保留已删除的原文。整字段更新或账号清空后可清理被覆盖的删除标记。
        return prefix + sha256(key.encode()).hexdigest()

    original = {value_key(item.value): item for item in before}
    kept = original.copy()
    replace_all = field in _SINGLE_VALUE_FIELDS
    additions: dict[str, str] = {}
    deletions: set[str] = set()
    for edit in edits:
        if edit.operation == "forget":
            replace_all |= not edit.values
            deletions.update(value_key(v) for v in edit.values)
            continue
        if edit.operation == "update":
            key = value_key(edit.previous_value or "")
            target = original.get(key)
            if not target or target.reference != edit.target_ref or target.observed_order >= event:
                observe_profile("profile_reject", field=field, reason="stale_reference")
                # 引用已过期，不能只执行更新的一半。
                return before, MemoryChange()
            deletions.add(key)
        replace_all |= edit.operation == "replace"
        for value in edit.values:
            additions.setdefault(value_key(value), value)
    if deletions.intersection(additions):
        return before, MemoryChange()
    if replace_all:
        kept = {k: item for k, item in original.items() if item.observed_order > event}
        events[field] = event
        for key in list(events):
            if key.startswith(prefix) and events[key] <= event:
                del events[key]
    applied = replace_all
    for key in deletions:
        if events.get(marker(key), "") >= event or (key in kept and kept[key].observed_order > event):
            observe_profile("profile_reject", field=field, reason="outdated_delete")
            continue
        kept.pop(key, None)
        if not replace_all:
            events[marker(key)] = event
        applied = True
    written = []
    for key, value in additions.items():
        previous = original.get(key)
        if (previous and previous.observed_order >= event) or events.get(marker(key), "") >= event:
            observe_profile("profile_reject", field=field, reason="outdated_add")
            continue
        events.pop(marker(key), None)
        ids = list(previous.source_turn_ids) if previous else []
        if source.turn_id is not None:
            ids = [i for i in ids if i != source.turn_id] + [source.turn_id]
        record = MemoryItem(memory_id=previous.memory_id if previous else uuid4().hex, field=field,
                            value=value, revision=revision, source_turn_ids=ids[-5:], observed_order=event)
        kept[key] = record
        written.append(record)
        applied = True
        if field in _SINGLE_VALUE_FIELDS:
            break
    return list(kept.values()), MemoryChange(tuple(written), len(original.keys() - kept.keys()), applied)


async def consolidate(
    session: AsyncSession, user_id: str, source: MemorySource,
    edits: list[MemoryCandidate], *, clear: bool = False, clear_episodes: bool = False,
) -> MemoryChange:
    if not edits and not clear and not clear_episodes:
        return MemoryChange()

    # 先确认并锁定活跃账号，再锁定画像行，让同一账号的直接命令与后台写入串行合并。
    await lock_active_account(session, user_id)
    await session.execute(
        insert(UserMemoryProfile).values(user_id=user_id).on_conflict_do_nothing()
    )
    profile = (await session.execute(
        select(UserMemoryProfile).where(UserMemoryProfile.user_id == user_id).with_for_update()
    )).scalar_one()

    # 按用户消息的顺序处理变更。Worker 执行较晚时，也不能覆盖这条消息之后已经生效的操作。
    event = source.order
    if event <= profile.cleared_after:
        return MemoryChange()

    field_events = dict(profile.field_events)
    # 升级前的条目只有字段时间。下一次写入时用旧字段时间补齐，避免之后追加新值改变旧条目的时间。
    current = [
        item if item.observed_order else item.model_copy(update={"observed_order": field_events.get(item.field, "")})
        for item in _ITEMS.validate_python(profile.items)
    ]
    revision = profile.revision + 1
    written: list[MemoryItem] = []
    removed = 0
    if clear:
        # 清空会拦截更早的任务，同时保留在这次清空请求之后更新的字段。
        kept = [item for item in current if item.observed_order > event]
        removed = len(current) - len(kept)
        current = kept
        profile.cleared_after = event
        field_events = {key: order for key, order in field_events.items() if order > event}

    applied = clear
    if (clear or clear_episodes) and event > field_events.get(EPISODE_CLEAR_EVENT, ""):
        # 记录截止版本，清空时仍在生成或稍后才入库的更早轮次也无法重新进入记忆。
        field_events[EPISODE_CLEAR_EVENT] = event
        await invalidate_episodes(session, user_id, source)
        applied = True
    by_field: dict[MemoryField, list[MemoryCandidate]] = {}
    for edit in edits:
        by_field.setdefault(edit.field, []).append(edit)
    for field, field_edits in by_field.items():
        before = [item for item in current if item.field == field]
        merged, change = _merge_field(before, field_edits, source, revision, field_events)
        if not change.processed:
            continue
        current = [item for item in current if item.field != field] + merged
        written.extend(change.written)
        removed += change.removed
        applied = True

    if applied:
        profile.items = [item.model_dump(mode="json") for item in current]
        profile.field_events = field_events
        profile.revision = revision
    observe_profile("profile_merge", written=len(written), removed=removed, applied=applied)
    return MemoryChange(tuple(written), removed, applied)


async def update_user_profile(
    session: AsyncSession,
    user_id: str,
    source: MemorySource,
    question: str,
    edits: list[MemoryCandidate],
    *,
    command: MemoryCommand | None = None,
) -> MemoryChange:
    # 工具的模型参数只有 edits。账号、原话和源轮次由执行方绑定，缓存候选重试时也重新核对。
    checked = filter_candidates(question, edits, command=command)
    return await consolidate(session, user_id, source, checked)


def _describe(items: list[MemoryItem] | tuple[MemoryItem, ...]) -> str:
    values_by_field: dict[MemoryField, list[str]] = {}
    for item in items:
        values_by_field.setdefault(item.field, []).append(item.value)
    sections = []
    for category, fields in PROFILE_FIELDS.items():
        lines = [
            f"- **{FIELD_LABELS[field]}** {'、'.join(values_by_field[field])}"
            for field in fields if field in values_by_field
        ]
        if lines:
            sections.append(f"**{CATEGORY_LABELS[category]}**\n\n" + "\n".join(lines))
    return "\n\n".join(sections)


async def apply_memory_command(
    session: AsyncSession, user_id: str, source: MemorySource,
    question: str, command: MemoryCommand,
    *,
    field: MemoryField | None = None,
) -> str:
    if command == "show":
        items = await read_profile(session, user_id)
        if field is not None:
            items = [item for item in items if item.field == field]
            if not items:
                return f"目前没有保存你的{FIELD_LABELS[field]}。"
        elif "科研" in question:
            items = [item for item in items if item.field in _ACADEMIC_FIELDS]
        return "目前记得这些账号画像信息。\n\n" + _describe(items) if items else "目前没有保存你的科研画像或偏好。"

    clear_academic = command == "clear" and "科研" in question
    whole_field = forgotten_profile_field(question) if command == "forget" else None
    try:
        if command == "clear":
            # 定向清空沿用字段删除的顺序保护，旧任务也无法写回这些字段。
            edits = [
                MemoryCandidate(field=field, operation="forget", scope="user", evidence=question)
                for field in _ACADEMIC_FIELDS
            ] if clear_academic else []
        elif whole_field is not None:
            edits = [MemoryCandidate(field=whole_field, operation="forget", scope="user", evidence=question)]
        else:
            edits = await extract_candidates(question, command=command, topics=await current_topics(session, user_id, source))
    except (OutputParserException, ValidationError) as exc:
        raise AppError("INVALID_MEMORY_RESULT", "记忆处理结果格式有误，请重试。", 502) from exc
    if not edits and command != "clear":
        return "我还没定位到你要操作的记忆。可以说「记住我的研究方向是桥梁健康监测」，或「忘记我的回答偏好」。"

    if command == "clear" or whole_field is not None:
        change = await consolidate(
            session, user_id, source, edits, clear=command == "clear" and not clear_academic,
            clear_episodes=clear_academic,
        )
    else:
        change = await update_user_profile(session, user_id, source, question, edits, command=command)
    if not change.processed:
        return "这条记忆操作早于已生效的更新，已保留更新后的结果。"
    if command == "clear":
        return "已清空你的科研画像、科研合作偏好和历史教师记忆。" if clear_academic else "已清空你的账号画像、偏好和历史教师记忆。"
    if command == "forget":
        if change.removed:
            return "已忘记你指定的记忆。"
        return "已处理这条遗忘请求。当前画像中没有可删除的对应条目。"
    return "已更新你的账号记忆。\n\n" + _describe(change.written)
