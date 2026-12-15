import asyncio
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from langchain_core.documents import Document
from langchain_milvus import Milvus
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.logging import get_logger
from app.infra.database import AsyncSessionFactory
from app.modules.conversation.models import Conversation, ConversationTurn
from app.modules.memory.models import UserMemoryEpisode, UserMemoryProfile
from app.modules.memory.schemas import MemoryEpisode, MemorySource

logger = get_logger(__name__)
EPISODE_CLEAR_EVENT = "teacher_episodes"
_SEARCH_TIMEOUT = 3.0
_RECALL_LIMIT = 12
_RRF_K = 60


class EpisodeIndex:
    def __init__(self, store: Milvus) -> None:
        self.store = store

    async def put(self, user_id: str, episode: MemoryEpisode) -> None:
        # Milvus 只存教师查阅事件的检索文本。原会话与有效版本仍由 PostgreSQL 决定。
        selected = "指定查阅 " + "、".join(episode.selected_teachers) if episode.selected_teachers else ""
        text = "\n".join((*episode.teachers, selected, *episode.evidence))
        metadata = {"user_id": user_id}
        if await self.store.aclient.has_collection(self.store.collection_name):
            await self.store.aupsert(
                ids=[episode.episode_id], documents=[Document(page_content=text, metadata=metadata)],
            )
        else:
            await self.store.aadd_texts([text], metadatas=[metadata], ids=[episode.episode_id])

    async def remove(self, episode_id: str) -> None:
        client = self.store.aclient
        if await client.has_collection(self.store.collection_name):
            await client.delete(self.store.collection_name, ids=[episode_id])

    async def search(self, user_id: str, question: str) -> list[str]:
        client = self.store.aclient
        collection = self.store.collection_name
        # 两路召回在 Milvus 内都先按账号过滤，SQL 回查时再校验归属和版本。
        escaped_user = user_id.replace("\\", "\\\\").replace('"', '\\"')
        account_filter = f'user_id == "{escaped_user}"'
        query = question[:400]
        try:
            async with asyncio.timeout(_SEARCH_TIMEOUT):
                if not await client.has_collection(collection):
                    return []
        except Exception as exc:
            logger.warning("memory_episode_index_unavailable", error_type=type(exc).__name__)
            return []

        async def lane(field: str, metric: str, *, dense: bool) -> list[str]:
            try:
                async with asyncio.timeout(_SEARCH_TIMEOUT):
                    data = await self.store.embedding_func.aembed_query(query) if dense else query
                    rows = await client.search(
                        collection, data=[data], anns_field=field, filter=account_filter,
                        search_params={"metric_type": metric, "params": {}}, limit=_RECALL_LIMIT,
                        timeout=_SEARCH_TIMEOUT, consistency_level="Strong",
                    )
                    return list(dict.fromkeys(str(hit["id"]) for hit in (rows[0] if rows else [])))
            except Exception as exc:
                logger.warning("memory_episode_recall_failed", field=field, error_type=type(exc).__name__)
                return []

        bm25, dense = await asyncio.gather(
            lane("sparse", "BM25", dense=False), lane("dense", "L2", dense=True),
        )
        scores: dict[str, float] = defaultdict(float)
        for ranking in (bm25, dense):
            for rank, episode_id in enumerate(ranking, start=1):
                scores[episode_id] += 1 / (_RRF_K + rank)
        return sorted(scores, key=scores.__getitem__, reverse=True)


def _from_turn(episode_id: str, turn: ConversationTurn) -> MemoryEpisode | None:
    teachers: dict[str, str] = {}
    evidence: list[str] = []
    cited_ids = set(turn.teacher_ids or [])
    for citation in turn.citations or []:
        teacher_id = citation.get("teacher_id")
        if citation.get("source_type") != "teacher" or teacher_id not in cited_ids or teacher_id in teachers:
            continue
        title = str(citation.get("title") or "").partition(" - ")[0].strip()[:64]
        if not title:
            continue
        teachers[teacher_id] = title
        excerpt = " ".join(str(citation.get("excerpt") or "").split())[:96]
        if excerpt:
            evidence.append(excerpt)
        if len(teachers) == 6:
            break
    if not teachers:
        return None
    filters = set((turn.request_snapshot or {}).get("filter_teacher_ids") or ())
    return MemoryEpisode(
        episode_id, turn.created_at, tuple(teachers.values()),
        tuple(title for teacher_id, title in teachers.items() if teacher_id in filters), tuple(evidence),
    )


async def read_active_episodes(
    session: AsyncSession,
    episode_ids: list[str],
    *,
    user_id: str | None = None,
    exclude_conversation_id: str = "",
) -> dict[str, tuple[str, MemoryEpisode]]:
    if not episode_ids:
        return {}
    statement = (
        select(
            UserMemoryEpisode.episode_id, Conversation.user_id, ConversationTurn,
            UserMemoryProfile.field_events[EPISODE_CLEAR_EVENT].astext,
        )
        .select_from(UserMemoryEpisode)
        .join(ConversationTurn, ConversationTurn.id == UserMemoryEpisode.turn_id)
        .join(Conversation, Conversation.conversation_id == ConversationTurn.conversation_id)
        .outerjoin(UserMemoryProfile, UserMemoryProfile.user_id == Conversation.user_id)
        .where(
            UserMemoryEpisode.episode_id.in_(episode_ids),
            UserMemoryEpisode.episode_id == ConversationTurn.attempt_id,
            ConversationTurn.status == "answered",
        )
    )
    if user_id is not None:
        statement = statement.where(Conversation.user_id == user_id)
    if exclude_conversation_id:
        statement = statement.where(Conversation.conversation_id != exclude_conversation_id)

    active = {}
    for episode_id, owner, turn, cutoff in await session.execute(statement):
        if cutoff and MemorySource(turn.created_at, turn.id).order <= cutoff:
            continue
        episode = _from_turn(episode_id, turn)
        if episode is not None:
            active[episode_id] = (owner, episode)
    return active


async def invalidate_episodes(session: AsyncSession, user_id: str, source: MemorySource) -> None:
    old_turns = (
        select(ConversationTurn.id)
        .join(Conversation, ConversationTurn.conversation_id == Conversation.conversation_id)
        .where(
            Conversation.user_id == user_id,
            or_(
                ConversationTurn.created_at < source.observed_at,
                and_(
                    ConversationTurn.created_at == source.observed_at,
                    ConversationTurn.id <= (source.turn_id or 0),
                ),
            ),
        )
    )
    await session.execute(
        update(UserMemoryEpisode).where(UserMemoryEpisode.turn_id.in_(old_turns)).values(index_due_at=func.now())
    )


async def process_one_episode(
    factory: async_sessionmaker[AsyncSession], index: EpisodeIndex,
) -> bool:
    async with factory.begin() as session:
        row = await session.scalar(
            select(UserMemoryEpisode)
            .where(or_(
                UserMemoryEpisode.index_due_at <= func.now(),
                and_(UserMemoryEpisode.index_due_at.is_(None), UserMemoryEpisode.turn_id.is_(None)),
            ))
            .order_by(UserMemoryEpisode.index_due_at.nulls_first(), UserMemoryEpisode.episode_id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if row is None:
            return False
        active = (await read_active_episodes(session, [row.episode_id])).get(row.episode_id)
        # 单个事件持有行锁至索引操作完成，避免另一个 Worker 同时索引和删除同一版本。
        # 索引操作可重复执行，失败保留任务，下次处理仍先检查原会话。
        try:
            async with asyncio.timeout(settings.rag.query_timeout_seconds):
                if active is None:
                    await index.remove(row.episode_id)
                    await session.delete(row)
                else:
                    await index.put(*active)
                    row.index_due_at = None
        except Exception as exc:
            logger.warning("memory_episode_index_failed", error_type=type(exc).__name__)
            row.index_due_at = datetime.now(timezone.utc) + timedelta(seconds=15)
    return True


async def run_episode_worker(stop: asyncio.Event, index: EpisodeIndex) -> None:
    while not stop.is_set():
        try:
            if await process_one_episode(AsyncSessionFactory, index):
                continue
        except Exception as exc:
            logger.warning("memory_episode_worker_unavailable", error_type=type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=1)
        except TimeoutError:
            pass
