import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.infra.database import AsyncSessionFactory
from app.modules.auth.models import User
from app.modules.conversation.models import Conversation, ConversationTurn
from app.modules.memory.extraction import extract_candidates
from app.modules.memory.models import UserMemoryJob
from app.modules.memory.schemas import WORKFLOW_MEMORY_NAMES, MemoryCandidate, MemorySource
from app.modules.memory.service import current_topics, update_user_profile

logger = get_logger(__name__)
_LEASE = timedelta(seconds=45)
_MAX_ATTEMPTS = 3


@dataclass(frozen=True, slots=True)
class _Claim:
    user_id: str
    turn_id: int
    question: str
    source: MemorySource
    attempt: int
    candidates: list[dict[str, Any]] | None
    workflow_name: str | None


async def _claim_job(factory: async_sessionmaker[AsyncSession]) -> _Claim | None:
    now = datetime.now(timezone.utc)
    async with factory.begin() as session:
        # 入队时该轮已经回答成功。后来重生成回复，仍可用同一条用户原话提取画像。
        row = (await session.execute(
            select(
                UserMemoryJob, Conversation.user_id, Conversation.module, ConversationTurn.question,
                ConversationTurn.created_at, ConversationTurn.request_snapshot["profile_input"].astext,
            )
            .join(ConversationTurn, ConversationTurn.id == UserMemoryJob.turn_id)
            .join(Conversation, Conversation.conversation_id == ConversationTurn.conversation_id)
            .join(User, User.user_id == Conversation.user_id)
            .where(
                UserMemoryJob.status == "pending",
                UserMemoryJob.available_at <= now,
                User.status == "active",
            )
            .order_by(UserMemoryJob.available_at, UserMemoryJob.turn_id)
            .limit(1)
            # 并发 Worker 跳过别的 Worker 正在领取的任务行，可继续领取其他到期任务。
            .with_for_update(of=UserMemoryJob, skip_locked=True)
        )).first()
        if row is None:
            return None
        job, user_id, module, question, created_at, profile_input = row
        if job.attempts >= _MAX_ATTEMPTS:
            job.status = "failed"
            job.candidates = None
            return None
        job.attempts += 1
        # 领取事务很快提交。租约期间任务暂不可领，到期后才能由下一次尝试接手。
        job.available_at = now + _LEASE
        return _Claim(
            user_id, job.turn_id, question if profile_input is None else profile_input,
            MemorySource(created_at, job.turn_id), job.attempts, job.candidates, WORKFLOW_MEMORY_NAMES.get(module),
        )


async def _update_claim(session: AsyncSession, claim: _Claim, **values: Any) -> bool:
    # 同时核对领取次数和租约有效期，防止超时后恢复的 Worker 提交已由新 Worker 接手的结果。
    updated = await session.scalar(
        update(UserMemoryJob)
        .where(
            UserMemoryJob.turn_id == claim.turn_id,
            UserMemoryJob.status == "pending",
            UserMemoryJob.attempts == claim.attempt,
            UserMemoryJob.available_at > datetime.now(timezone.utc),
        )
        .values(**values)
        .returning(UserMemoryJob.turn_id)
    )
    return updated is not None


async def process_one_memory_job(factory: async_sessionmaker[AsyncSession]) -> bool:
    claim = await _claim_job(factory)
    if claim is None:
        return False
    try:
        if claim.candidates is None:
            async with factory() as session:
                topics = await current_topics(session, claim.user_id, claim.source)
            edits = await extract_candidates(claim.question, workflow_name=claim.workflow_name, topics=topics)
            # 先单独提交过滤后的候选，再合并画像。后续重试可以直接读取候选，省去重复的模型请求。
            async with factory.begin() as session:
                if not await _update_claim(session, claim, candidates=[edit.model_dump(mode="json") for edit in edits]):
                    return True
        else:
            edits = [MemoryCandidate.model_validate(item) for item in claim.candidates]

        async with factory() as session:
            await update_user_profile(session, claim.user_id, claim.source, claim.question, edits)
            # 画像更新与任务标记完成一起提交。若合并时租约已失效，退出会话会回滚画像更新。
            if await _update_claim(session, claim, status="done", candidates=None):
                await session.commit()
    except Exception as exc:
        logger.warning(
            "memory_job_failed", turn_id=claim.turn_id, attempt=claim.attempt,
            error_type=type(exc).__name__,
        )
        async with factory.begin() as session:
            # 达到尝试上限就结束任务，否则按尝试次数延时重试。
            if claim.attempt >= _MAX_ATTEMPTS:
                await _update_claim(session, claim, status="failed", candidates=None)
            else:
                await _update_claim(
                    session, claim, available_at=datetime.now(timezone.utc) + timedelta(seconds=2 ** claim.attempt),
                )
    return True


async def run_memory_worker(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            if await process_one_memory_job(AsyncSessionFactory):
                continue
        except Exception as exc:
            logger.warning("memory_worker_unavailable", error_type=type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=1)
        except TimeoutError:
            pass
