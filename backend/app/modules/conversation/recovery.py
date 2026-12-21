"""按轮次保存已完成的业务步骤。只持久化显式选择的 JSON，不序列化运行时对象。"""
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

from pydantic_core import to_jsonable_python
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.exceptions import AppError
from app.modules.conversation.models import ConversationTurn, TurnStep


def _signature(*parts: Any) -> str:
    # PostgreSQL JSONB 可能重排对象键，不能把键顺序变化误判为输入变化。
    raw = json.dumps(to_jsonable_python(parts), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(raw.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class _Run:
    sessions: async_sessionmaker[AsyncSession]
    attempt: tuple[str, int, str]
    signature: str
    previous: dict[str, TurnStep]


_current: ContextVar[_Run | None] = ContextVar("turn_steps", default=None)


@asynccontextmanager
async def execution_steps(
    session: AsyncSession, attempt: tuple[str, int, str] | None, *inputs: Any,
) -> AsyncIterator[None]:
    # 无会话请求没有可恢复的轮次。只读前一次尝试的结果，不在同一轮内缓存重复调用。
    run = None
    if attempt is not None:
        sessions = async_sessionmaker(session.bind, expire_on_commit=False)
        async with sessions() as reader:
            rows = (await reader.scalars(select(TurnStep).where(TurnStep.turn_id == attempt[1]))).all()
        signature = _signature("v1", inputs)
        run = _Run(sessions, attempt, signature, {row.name: row for row in rows})
    token = _current.set(run)
    try:
        yield
    finally:
        _current.reset(token)


class Step:
    def __init__(self, name: str, *dependencies: Any):
        self.name = name
        self.run = _current.get()
        self.signature = _signature(self.run.signature, dependencies) if self.run else ""

    def load(self) -> dict | None:
        saved = self.run.previous.get(self.name) if self.run else None
        return saved.payload if saved and saved.signature == self.signature else None

    async def save(self, payload: dict) -> None:
        if self.run is None or self.load() is not None:
            return
        conversation_id, turn_id, attempt_id = self.run.attempt
        # 每个并行分支独立短事务。与 start/finish 对同一轮的更新互斥，过期任务不能写回。
        async with self.run.sessions.begin() as db:
            active = await db.scalar(select(ConversationTurn.id).where(
                ConversationTurn.conversation_id == conversation_id, ConversationTurn.id == turn_id,
                ConversationTurn.attempt_id == attempt_id, ConversationTurn.status == "pending",
            ).with_for_update())
            if active is None:
                raise AppError("TURN_EXPIRED", "这次任务已结束，请重新提交。", 409)
            stmt = insert(TurnStep).values(
                turn_id=turn_id, name=self.name, signature=self.signature, payload=payload,
            )
            await db.execute(stmt.on_conflict_do_update(
                index_elements=[TurnStep.turn_id, TurnStep.name],
                set_={"signature": stmt.excluded.signature, "payload": stmt.excluded.payload},
            ))
