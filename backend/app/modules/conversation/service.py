from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import AppError
from app.core.redaction import redact_answer, redact_fields
from app.infra.checkpointer import ask_thread_id
from app.modules.auth.service import lock_active_account
from app.modules.conversation.models import COMPLETED_TURN_STATUSES, Conversation, ConversationTurn, TurnStep
from app.modules.conversation.schemas import ConversationModule
from app.modules.memory.models import UserMemoryJob


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def running_turn_condition(now: datetime):
    legacy_cutoff = now - timedelta(seconds=settings.app.ask_timeout_seconds + 30)
    return and_(
        ConversationTurn.status == "pending",
        or_(
            ConversationTurn.attempt_expires_at > now,
            and_(ConversationTurn.attempt_expires_at.is_(None), ConversationTurn.updated_at > legacy_cutoff),
        ),
    )


class ConversationService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_conversations(self, user_id: str, *, module: ConversationModule = "ask") -> list[dict[str, Any]]:
        count_subq = (
            select(
                ConversationTurn.conversation_id,
                func.count(ConversationTurn.id).label("turn_count"),
            )
            .group_by(ConversationTurn.conversation_id)
            .subquery()
        )
        rows = (
            await self.session.execute(
                select(
                    Conversation,
                    func.coalesce(count_subq.c.turn_count, 0).label("turn_count"),
                )
                .outerjoin(
                    count_subq,
                    Conversation.conversation_id == count_subq.c.conversation_id,
                )
                .where(Conversation.user_id == user_id, Conversation.module == module)
                .order_by(Conversation.updated_at.desc())
            )
        ).all()

        return [
            {
                "conversation_id": conv.conversation_id,
                "module": conv.module,
                "title": conv.title,
                "created_at": _iso(conv.created_at),
                "updated_at": _iso(conv.updated_at),
                "turn_count": int(turn_count),
            }
            for conv, turn_count in rows
        ]

    async def create_conversation(
        self,
        user_id: str,
        title: str = "",
        *,
        module: ConversationModule = "ask",
    ) -> dict[str, Any]:
        await lock_active_account(self.session, user_id)
        conv = Conversation(
            conversation_id=f"conv_{uuid4().hex[:16]}",
            user_id=user_id,
            title=title.strip()[:200],
            module=module,
        )
        self.session.add(conv)
        await self.session.commit()
        await self.session.refresh(conv)
        return {
            "conversation_id": conv.conversation_id,
            "module": conv.module,
            "title": conv.title,
            "created_at": _iso(conv.created_at),
            "updated_at": _iso(conv.updated_at),
            "turn_count": 0,
        }

    async def get_owned(
        self, user_id: str, conversation_id: str, *, for_update: bool = False, module: ConversationModule | None = None,
    ) -> Conversation:
        query = select(Conversation).where(
            Conversation.conversation_id == conversation_id,
            Conversation.user_id == user_id,
        )
        if module is not None:
            query = query.where(Conversation.module == module)
        if for_update:
            query = query.with_for_update()
        conv = await self.session.scalar(query)
        if conv is None:
            raise AppError("CONVERSATION_NOT_FOUND", "会话不存在或无权访问。", 404)
        return conv

    async def get_conversation_detail(
        self,
        user_id: str,
        conversation_id: str,
    ) -> dict[str, Any]:
        conv = await self.get_owned(user_id, conversation_id)
        turns = (
            await self.session.scalars(
                select(ConversationTurn)
                .where(ConversationTurn.conversation_id == conversation_id)
                .order_by(ConversationTurn.turn_index.asc())
            )
        ).all()

        turn_payloads: list[dict[str, Any]] = []
        for t in turns:
            item: dict[str, Any] = {
                "turn_id": t.id,
                "question": t.question,
                "college": t.college or "",
                "answer": redact_answer({
                    "status": t.status,
                    "route": t.route or "",
                    "answer": t.answer_text or "",
                    "teacher_ids": t.teacher_ids or [],
                    "citations": t.citations or [],
                    "output_incomplete": bool((t.workflow_result or {}).get("output_incomplete")),
                }),
                "image_urls": t.image_urls or [],
                "attachments": t.attachments or [],
            }
            if t.client_turn_id:
                item["client_turn_id"] = t.client_turn_id
            if t.error:
                item["error"] = t.error
            if conv.module != "ask":
                item["workflow_input"] = (t.request_snapshot or {}).get("workflow_input", {})
                item["workflow_result"] = redact_fields(conv.module, t.workflow_result)
            turn_payloads.append(item)

        return {
            "conversation_id": conv.conversation_id,
            "module": conv.module,
            "title": conv.title,
            "created_at": _iso(conv.created_at),
            "updated_at": _iso(conv.updated_at),
            "turn_count": len(turn_payloads),
            "turns": turn_payloads,
        }

    async def rename_conversation(
        self,
        user_id: str,
        conversation_id: str,
        title: str,
    ) -> None:
        conv = await self.get_owned(user_id, conversation_id)
        cleaned = title.strip()
        if not cleaned:
            raise AppError(
                code="INVALID_ARGUMENT",
                message="会话标题不能为空。",
                status_code=400,
            )
        conv.title = cleaned[:200]
        conv.updated_at = datetime.now(timezone.utc)
        await self.session.commit()

    async def _check_pending(self, conversation_id: str, now: datetime) -> None:
        active = await self.session.scalar(select(ConversationTurn.id).where(
            ConversationTurn.conversation_id == conversation_id, running_turn_condition(now),
        ).limit(1))
        if active is not None:
            raise AppError("CONVERSATION_BUSY", "这段会话还有一条回答正在生成。", 409)
        await self.session.execute(update(ConversationTurn).where(
            ConversationTurn.conversation_id == conversation_id, ConversationTurn.status == "pending",
        ).values(status="failed", error="上一次回答中断，请重试。", attempt_expires_at=None))

    async def delete_conversation(
        self,
        user_id: str,
        conversation_id: str,
        agent=None,
    ) -> None:
        conv = await self.get_owned(user_id, conversation_id, for_update=True)
        await self._check_pending(conversation_id, datetime.now(timezone.utc))
        if conv.module == "ask" and agent is not None and agent.checkpointer is not None:
            await agent.checkpointer.adelete_thread(ask_thread_id(conversation_id))
            await agent.checkpointer.adelete_thread(conversation_id)
        await self.session.delete(conv)
        await self.session.commit()

    async def get_recent_turns(
        self, conversation_id: str, before_index: int | None, limit: int = 6,
    ) -> list[ConversationTurn]:
        query = select(ConversationTurn).where(
            ConversationTurn.conversation_id == conversation_id,
            ConversationTurn.status.in_(COMPLETED_TURN_STATUSES),
        )
        if before_index is not None:
            query = query.where(ConversationTurn.turn_index < before_index)
        turns = (await self.session.scalars(query.order_by(ConversationTurn.turn_index.desc()).limit(limit))).all()
        return list(reversed(turns))

    async def lock_turn(
        self,
        user_id: str,
        conversation_id: str,
        *,
        client_turn_id: str | None,
        turn_id: int | None,
        turn_index: int | None,
        module: ConversationModule = "ask",
    ) -> tuple[Conversation, ConversationTurn | None]:
        await lock_active_account(self.session, user_id)
        conv = await self.get_owned(user_id, conversation_id, for_update=True, module=module)
        query = select(ConversationTurn).where(ConversationTurn.conversation_id == conversation_id)
        if turn_id is not None:
            turn = await self.session.scalar(query.where(ConversationTurn.id == turn_id))
        elif turn_index is not None:
            turn = await self.session.scalar(query.order_by(ConversationTurn.turn_index).offset(turn_index).limit(1))
        elif client_turn_id is not None:
            turn = await self.session.scalar(query.where(ConversationTurn.client_turn_id == client_turn_id))
        else:
            turn = None
        if turn is None and (turn_id is not None or turn_index is not None):
            raise AppError("INVALID_ARGUMENT", "指定的重试轮次不存在。", 400)
        return conv, turn

    async def find_turn_index(self, conversation_id: str, client_turn_id: str) -> int:
        position = await self.session.scalar(select(ConversationTurn.turn_index).where(
            ConversationTurn.conversation_id == conversation_id, ConversationTurn.client_turn_id == client_turn_id,
        ))
        if position is None:
            raise AppError("TURN_ANCHOR_NOT_FOUND", "无法确定原问题的位置，请刷新会话后重试。", 409)
        return position

    async def start_turn(
        self,
        conv: Conversation,
        turn: ConversationTurn | None,
        *,
        client_turn_id: str | None,
        insertion_index: int | None,
        question: str,
        college: str,
        image_urls: list[str],
        attachments: list[dict[str, str]],
        snapshot: dict[str, Any],
        timeout_seconds: float | None = None,
    ) -> ConversationTurn:
        conversation_id = conv.conversation_id
        now = datetime.now(timezone.utc)
        await self._check_pending(conversation_id, now)

        if turn is None:
            if insertion_index is None:
                insertion_index = await self.session.scalar(
                    select(func.coalesce(func.max(ConversationTurn.turn_index) + 1, 0))
                    .where(ConversationTurn.conversation_id == conversation_id)
                )
            else:
                # 两次平移避开同一会话内的序号唯一约束。
                siblings = update(ConversationTurn).where(ConversationTurn.conversation_id == conversation_id)
                await self.session.execute(siblings.where(
                    ConversationTurn.turn_index >= insertion_index,
                ).values(turn_index=-ConversationTurn.turn_index - 1))
                await self.session.execute(siblings.where(
                    ConversationTurn.turn_index <= -insertion_index - 1,
                ).values(turn_index=-ConversationTurn.turn_index))
            turn = ConversationTurn(
                conversation_id=conversation_id,
                turn_index=insertion_index,
                client_turn_id=client_turn_id,
            )
            self.session.add(turn)

        turn.question = question
        turn.college = college
        turn.status = "pending"
        turn.route = ""
        turn.answer_text = ""
        turn.teacher_ids = []
        turn.citations = []
        turn.error = None
        turn.image_urls = image_urls
        turn.attachments = attachments
        turn.request_snapshot = snapshot
        turn.workflow_result = None
        turn.attempt_id = uuid4().hex
        timeout = settings.app.ask_timeout_seconds if timeout_seconds is None else timeout_seconds
        turn.attempt_expires_at = now + timedelta(seconds=timeout + 30)
        turn.updated_at = now
        if not conv.title:
            conv.title = question.strip().replace("\n", " ")[:40]
        conv.updated_at = now
        await self.session.flush()
        await self.session.commit()
        return turn

    async def finish_turn(
        self,
        conversation_id: str,
        turn_id: int,
        attempt_id: str,
        *,
        status: str,
        route: str = "",
        answer_text: str = "",
        teacher_ids: list[str] | None = None,
        citations: list[dict[str, Any]] | None = None,
        error: str | None = None,
        learn_user_memory: bool = False,
        remember_teacher_event: bool = False,
        memory_refs: list[str] | None = None,
        workflow_result: dict[str, Any] | None = None,
        college: str | None = None,
        request_snapshot: dict[str, Any] | None = None,
    ) -> bool:
        conv = await self.session.scalar(
            select(Conversation).where(
                Conversation.conversation_id == conversation_id,
            ).with_for_update()
        )
        if conv is None:
            return False
        turn = await self.session.scalar(
            select(ConversationTurn).where(
                ConversationTurn.conversation_id == conversation_id,
                ConversationTurn.id == turn_id,
                ConversationTurn.status == "pending",
                ConversationTurn.attempt_id == attempt_id,
            ).with_for_update()
        )
        if turn is None:
            return False
        if status in COMPLETED_TURN_STATUSES:
            # 先锁轮次，确保最后一次并行写入不会落在清理之后。
            await self.session.execute(delete(TurnStep).where(TurnStep.turn_id == turn_id))
        turn.status = status
        turn.route = route
        turn.answer_text = answer_text
        turn.teacher_ids = teacher_ids or []
        turn.citations = citations or []
        turn.error = error
        turn.workflow_result = workflow_result
        if college is not None:
            turn.college = college
        if request_snapshot is not None:
            turn.request_snapshot = {**(turn.request_snapshot or {}), **request_snapshot}
        turn.attempt_expires_at = None
        if memory_refs is not None:
            # 路由可能在开始流式问答后补选画像。保存本次尝试选中的版本，供重生成复用。
            turn.request_snapshot = {**(turn.request_snapshot or {}), "memory_refs": memory_refs}
        conv.updated_at = datetime.now(timezone.utc)
        # 成功保存回复和按轮次 ID 幂等入队在同一事务中，Worker 负责后续提取。
        if learn_user_memory and status in COMPLETED_TURN_STATUSES:
            await self.session.execute(
                insert(UserMemoryJob).values(turn_id=turn.id).on_conflict_do_nothing()
            )
        if remember_teacher_event and status == "answered" and route in ("rag", "mixed") and teacher_ids and citations:
            # 仅在原轮次标记允许回顾。重新生成会覆盖快照，删除会话会级联删除轮次。
            turn.request_snapshot = {**(turn.request_snapshot or {}), "teacher_history_enabled": True}
        await self.session.commit()
        return True
