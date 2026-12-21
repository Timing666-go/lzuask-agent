"""从当前账号的会话快照读取历史教师名单，不另存回答或证据。"""
from datetime import datetime, time, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.modules.conversation.models import Conversation, ConversationTurn
from app.modules.memory.models import UserMemoryProfile
from app.modules.memory.schemas import CAMPUS_TZ, MemoryEpisode, MemorySource, TeacherHistoryQuery

EPISODE_CLEAR_EVENT = "teacher_episodes"
_RECALL_LIMIT = 12


def _from_turn(turn: ConversationTurn, *, recommendations_only: bool) -> MemoryEpisode | None:
    teachers: dict[str, str] = {}
    cited_ids = set(turn.teacher_ids or [])
    snapshot = turn.request_snapshot or {}
    if recommendations_only:
        cited_ids.intersection_update(snapshot.get("displayed_recommendation_ids") or [])
    for citation in turn.citations or []:
        teacher_id = citation.get("teacher_id")
        if citation.get("source_type") != "teacher" or teacher_id not in cited_ids or teacher_id in teachers:
            continue
        title = str(citation.get("title") or "").partition(" - ")[0].strip()[:64]
        if not title:
            continue
        teachers[teacher_id] = title
        if len(teachers) == 6:
            break
    if not teachers or not turn.attempt_id:
        return None
    filters = set(snapshot.get("filter_teacher_ids") or ())
    return MemoryEpisode(
        turn.attempt_id, turn.created_at, tuple(teachers.values()),
        tuple(title for teacher_id, title in teachers.items() if teacher_id in filters),
    )


async def read_teacher_history(
    session: AsyncSession, *, user_id: str, query: TeacherHistoryQuery,
    conversation_id: str, previous_refs: list[str] | None = None,
) -> tuple[MemoryEpisode, ...]:
    # 只回读本账号明确允许回顾的成功轮次。旧版的 episode 引用仍然按 attempt_id 校验。
    turn = ConversationTurn
    statement = (
        select(turn, UserMemoryProfile.field_events[EPISODE_CLEAR_EVENT].astext)
        .options(load_only(turn.id, turn.attempt_id, turn.created_at, turn.teacher_ids, turn.citations, turn.request_snapshot))
        .join(Conversation, Conversation.conversation_id == turn.conversation_id)
        .outerjoin(UserMemoryProfile, UserMemoryProfile.user_id == Conversation.user_id)
        .where(
            Conversation.user_id == user_id, Conversation.module == "ask",
            turn.status == "answered", turn.attempt_id.is_not(None),
            turn.request_snapshot["teacher_history_enabled"].as_boolean().is_(True),
        )
    )
    if query.other_conversation and conversation_id:
        statement = statement.where(Conversation.conversation_id != conversation_id)
    if query.recommendations_only:
        statement = statement.where(func.jsonb_array_length(turn.request_snapshot["displayed_recommendation_ids"]) > 0)

    ids = None
    if previous_refs is not None:
        # 跨天重试时不重新计算“昨天”，也不引入后来新增的结果。
        ids = [ref.removeprefix("episode:") for ref in previous_refs if ref.startswith("episode:")]
        if not ids:
            return ()
        statement = statement.where(turn.attempt_id.in_(ids))
    else:
        if query.mode == "dates":
            start = datetime.combine(query.start_date, time.min, CAMPUS_TZ)
            end = datetime.combine(query.end_date, time.min, CAMPUS_TZ) + timedelta(days=1)
            statement = statement.where(turn.created_at >= start, turn.created_at < end)
        if query.topic:
            statement = statement.where(or_(
                turn.question.icontains(query.topic, autoescape=True),
                turn.answer_text.icontains(query.topic, autoescape=True),
            ))
        statement = statement.order_by(turn.created_at.desc(), turn.id.desc()).limit(_RECALL_LIMIT)

    active: dict[str, MemoryEpisode] = {}
    for row, cutoff in await session.execute(statement):
        if cutoff and MemorySource(row.created_at, row.id).order <= cutoff:
            continue
        episode = _from_turn(row, recommendations_only=query.recommendations_only)
        if episode:
            active[episode.episode_id] = episode
            if ids is None and query.mode == "latest":
                break
    if ids is not None:
        return tuple(active[key] for key in ids if key in active)
    return tuple(active.values())
