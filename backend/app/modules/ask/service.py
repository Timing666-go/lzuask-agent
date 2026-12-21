import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime, timezone

from anyio import CancelScope
from langchain_core.messages import BaseMessage, HumanMessage, RemoveMessage
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.graph.state import CompiledStateGraph
from openai import APIError, APITimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.context_budget import budgeted
from app.modules.conversation.history import History, load_history, schedule_summary
from app.core.exceptions import AppError
from app.core.redaction import RedactionBuffer, redact_answer, redact_text
from app.core.logging import get_logger
from app.core.metrics import DB_ACQUIRE, ModelMetrics
from app.core.streaming import EmitEvent, stream_events
from app.infra.checkpointer import ask_thread_id
from app.infra.database import AsyncSessionFactory
from app.modules.ask.agent.schemas import LzuAgentContext
from app.modules.ask.schemas import AskRequest
from app.modules.attachment.service import AttachmentService
from app.modules.conversation.models import COMPLETED_TURN_STATUSES, ConversationTurn
from app.modules.conversation.service import ConversationService
from app.modules.conversation.recovery import execution_steps
from app.modules.image.service import load_image_inputs
from app.modules.memory.context import MemorySelection
from app.modules.memory.episodes import read_teacher_history
from app.modules.memory.extraction import memory_command, skip_profile
from app.modules.memory.retrieval import retrieve_user_context
from app.modules.memory.schemas import MemoryCommand, MemoryEpisode, MemoryItem, MemorySource, TeacherHistoryQuery
from app.modules.memory.service import apply_memory_command, read_profile
from app.modules.teacher.scope import TeacherScope
from app.rag.retriever import HybridRRFRetriever

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class AskStream:
    events: AsyncGenerator[str, None]
    on_close: Callable[[], Awaitable[None]] | None = None


class AskService:
    def __init__(
        self,
        session: AsyncSession,
        agent: CompiledStateGraph,
        stateless_agent: CompiledStateGraph,
        *,
        retriever: HybridRRFRetriever,
    ) -> None:
        self.session = session
        self.agent = agent
        self.stateless_agent = stateless_agent
        self.retriever = retriever

    async def prepare_and_stream(
        self, user_id: str, request_id: str, body: AskRequest,
    ) -> AskStream:
        conversations = ConversationService(self.session)
        conversation_id = body.conversation_id
        client_turn_id = str(body.client_turn_id) if body.client_turn_id else None
        conv = turn = None
        insertion_index = None
        if conversation_id:
            with DB_ACQUIRE.labels("prepare").time():
                await self.session.connection()
            conv, turn = await conversations.lock_turn(
                user_id, conversation_id, client_turn_id=client_turn_id,
                turn_id=body.turn_id, turn_index=body.turn_index,
            )
            if turn is None and body.before_client_turn_id:
                insertion_index = await conversations.find_turn_index(
                    conversation_id, str(body.before_client_turn_id),
                )
        if turn and turn.status in COMPLETED_TURN_STATUSES and body.turn_index is None:
            answer = {
                "status": turn.status, "route": turn.route or "rag", "answer": turn.answer_text,
                "teacher_ids": turn.teacher_ids or [], "citations": turn.citations or [], "turn_id": turn.id,
                "output_incomplete": bool((turn.workflow_result or {}).get("output_incomplete")),
            }
            await self.session.rollback()

            async def replay(emit: EmitEvent) -> dict:
                await emit("start", {"request_id": request_id, "route": answer["route"], "turn_id": answer["turn_id"]})
                return redact_answer(answer)

            return AskStream(stream_events(replay, request_id, track_ask=True, replay=True))

        snapshot = (turn.request_snapshot or {}) if turn else {}
        question = (turn.question if turn else body.question).strip()
        college = turn.college if turn else body.filters.college if body.filters else None
        mode = snapshot.get("mode", body.mode)
        teacher_ids = snapshot.get("filter_teacher_ids", body.filters.teacher_ids if body.filters else [])
        image_ids = [url.rstrip("/").rsplit("/", 1)[-1] for url in turn.image_urls] if turn else body.image_ids
        explicit_ids = [item["attachment_id"] for item in turn.attachments] if turn else body.attachment_ids
        context_ids = snapshot.get("context_attachment_ids", explicit_ids)

        if not question:
            raise AppError("INVALID_ARGUMENT", "提问内容不能为空。", 400)
        command = memory_command(question)
        if len(context_ids) > 5 or len(image_ids) > 4:
            raise AppError("INVALID_ARGUMENT", "单次提问最多携带 5 个附件和 4 张图片。", 400)
        try:
            scope = await asyncio.to_thread(TeacherScope().narrow, college, teacher_ids)
        except ValueError as exc:
            raise AppError("INVALID_TEACHER_SCOPE", str(exc), 400) from exc

        attachments = AttachmentService(self.session)
        context_attachments = await attachments.resolve_attachments(user_id, context_ids)
        attachment_refs = list(turn.attachments) if turn else [
            {"attachment_id": item.attachment_id, "filename": item.filename} for item in context_attachments
        ]
        if turn is None and not context_attachments and conversation_id:
            active = await attachments.find_active_attachment(user_id, conversation_id)
            if active and active.status == "ready":
                context_attachments = [active]

        messages: list[BaseMessage] = []
        window = History(body.history[-24:])
        if conv is not None:
            # PostgreSQL 中目标轮之前的记录是重试的唯一会话上下文。
            messages.append(RemoveMessage(id=REMOVE_ALL_MESSAGES))
            window = await load_history(
                self.session, conv.conversation_id, before_index=turn.turn_index if turn else insertion_index,
            )

        history = window.rows[-settings.app.history_keep_turns:]
        memory = MemorySelection()
        profile_items: tuple[MemoryItem, ...] = ()
        skip_memory = skip_profile(question)
        previous_refs = snapshot.get("memory_refs", []) if turn else None
        if command is None and not skip_memory and previous_refs != []:
            profile_items = tuple(await read_profile(self.session, user_id))
            memory = await retrieve_user_context(
                self.session, user_id, question,
                allow_teacher_profile=mode != "general",
                previous_refs=previous_refs,
                profile_items=profile_items,
            )

        async def load_history_teachers(query: TeacherHistoryQuery) -> tuple[MemoryEpisode, ...]:
            async with AsyncSessionFactory() as session:
                return await read_teacher_history(
                    session, user_id=user_id, query=query, previous_refs=previous_refs,
                    conversation_id=conversation_id or "",
                )

        context = LzuAgentContext(
            user_id=user_id,
            conversation_id=conversation_id or "",
            retriever=self.retriever,
            mode=mode,
            teacher_scope=scope,
            memory=memory,
            profile_candidates=profile_items if turn is None and mode != "general" else (),
            skip_memory=skip_memory,
            load_teacher_history=load_history_teachers,
            attachment_ids=[item.attachment_id for item in context_attachments],
            attachment_filenames=[item.filename for item in context_attachments],
            image_ids=list(image_ids),
            image_inputs=await load_image_inputs(self.session, user_id, image_ids),
            question=question,
            previous_constraints=(
                {
                    **(history[-1].request_snapshot or {}).get("constraints", {}),
                    "displayed_recommendation_ids": (history[-1].request_snapshot or {}).get("displayed_recommendation_ids", []),
                }
                if history and isinstance(history[-1], ConversationTurn) else {}
            ),
        )
        context.constraint_source_turn_id = context.previous_constraints.get("source_turn_id")
        messages.extend(window.messages(question))
        for prior in window.rows:
            answer_text = prior.answer_text if isinstance(prior, ConversationTurn) else prior.answer
            if prior.question and answer_text:
                context.previous_route = prior.route
                context.previous_teacher_ids = tuple(prior.teacher_ids or ())
                context.history_teacher_ids.extend(context.previous_teacher_ids)
        messages.append(HumanMessage(content=question))

        attempt = None
        source = MemorySource(datetime.now(timezone.utc), None)
        if conv is not None:
            turn = await conversations.start_turn(
                conv, turn, client_turn_id=client_turn_id, insertion_index=insertion_index,
                question=question, college=scope.college or "",
                image_urls=[f"/api/v1/images/{image_id}" for image_id in image_ids],
                attachments=attachment_refs,
                snapshot={
                    "mode": mode, "filter_teacher_ids": list(scope.teacher_ids),
                    "context_attachment_ids": context.attachment_ids,
                    # 保存选中版本的引用，重生成时重新核对画像和源会话仍然有效。
                    "memory_refs": memory.references,
                    "constraints": {
                        "college": scope.college, "named_teacher_ids": [],
                        "paper_year_from": None, "excluded_recommendation_ids": [],
                    },
                    "displayed_recommendation_ids": [],
                },
            )
            assert turn.attempt_id is not None
            attempt = (turn.conversation_id, turn.id, turn.attempt_id)
            source = MemorySource(turn.created_at, turn.id)
        else:
            await self.session.rollback()

        return self._build_stream(request_id, messages, context, attempt, source, command, window,
                                  [item.index_key or item.attachment_id for item in context_attachments])

    def _build_stream(
        self,
        request_id: str,
        messages: list[BaseMessage],
        context: LzuAgentContext,
        attempt: tuple[str, int, str] | None,
        source: MemorySource,
        command: MemoryCommand | None,
        window: History,
        attachment_versions: list[str],
    ) -> AskStream:
        settled = False

        async def finish_failed(message: str) -> None:
            nonlocal settled
            if attempt is None or settled:
                return
            with CancelScope(shield=True):
                try:
                    async with AsyncSessionFactory() as session:
                        await ConversationService(session).finish_turn(
                            *attempt, status="failed", error=message, memory_refs=context.memory.references,
                        )
                    settled = True
                except Exception:
                    logger.exception("问答失败状态写回失败", request_id=request_id)

        async def close() -> None:
            await finish_failed("回答已中断，可以重新生成。")

        @budgeted("ask")
        async def run(emit: EmitEvent) -> dict:
            nonlocal settled
            start: dict[str, str | int] = {
                "request_id": request_id,
                "route": "general" if command is not None or context.mode == "general" else "rag",
            }
            if attempt is not None:
                start["turn_id"] = attempt[1]
            try:
                async with asyncio.timeout(settings.app.ask_timeout_seconds):
                    await emit("start", start)
                    question = messages[-1].text
                    # 整项删除有精确指令入口。其他画像操作经问答图路由后交给同一个画像服务。
                    async with execution_steps(
                        self.session, attempt, "ask", context.mode, context.teacher_scope,
                        context.previous_constraints, attachment_versions, context.image_ids,
                        [msg.text for msg in messages],
                    ):
                        result = await self._run_graph(messages, context, emit) if command is None else None
                    routed_action = context.profile_action
                    profile_command = command or (routed_action.command if routed_action else None)
                    if attempt is not None or profile_command is not None:
                        async with AsyncSessionFactory() as session:
                            if profile_command is not None:
                                answer = await apply_memory_command(
                                    session, context.user_id, source, question, profile_command,
                                    field=routed_action.field if routed_action else None,
                                )
                                result = {
                                    "status": "answered", "route": "general", "answer": redact_text(answer),
                                    "teacher_ids": [], "citations": [],
                                }
                            else:
                                with DB_ACQUIRE.labels("persist").time():
                                    await session.connection()
                            assert result is not None
                            if attempt is not None:
                                saved = await ConversationService(session).finish_turn(
                                    *attempt, status=result["status"], route=result["route"],
                                    answer_text=result["answer"], teacher_ids=result["teacher_ids"],
                                    citations=result["citations"],
                                    college=context.lookup_scope.college or "",
                                    request_snapshot=context.task_snapshot(attempt[1]),
                                    workflow_result={"output_incomplete": bool(result.get("output_incomplete"))},
                                    learn_user_memory=(
                                        profile_command is None and not context.skip_memory and context.may_learn_profile
                                    ),
                                    memory_refs=context.memory.references,
                                    remember_teacher_event=(
                                        profile_command is None and context.mode != "general" and not context.skip_memory
                                        and not context.needs_teacher_history
                                    ),
                                )
                                if not saved:
                                    raise AppError("TURN_EXPIRED", "这轮回答已结束，请重新提问。", 409)
                                result["turn_id"] = attempt[1]
                                if profile_command is None and not context.skip_memory and not context.new_topic:
                                    schedule_summary(attempt[0], window, question, result["answer"])
                            else:
                                await session.commit()
                    assert result is not None
                    settled = True
                    if profile_command is not None:
                        await emit("delta", {"text": result["answer"]})
                    return result
            except (TimeoutError, APITimeoutError) as exc:
                error = AppError("ASK_TIMEOUT", "本轮问答超时，请稍后重试。", 504)
                await finish_failed(error.message)
                raise error from exc
            except asyncio.CancelledError:
                await close()
                raise
            except APIError as exc:
                error = AppError("ASK_MODEL_FAILED", "问答模型服务暂时不可用，请稍后重试。", 502)
                await finish_failed(error.message)
                raise error from exc
            except Exception as exc:
                await finish_failed(
                    exc.message if isinstance(exc, AppError) else "问答服务处理失败，请稍后重试。"
                )
                raise

        events = stream_events(run, request_id, track_ask=True)
        return AskStream(events, on_close=close if attempt is not None else None)

    async def _run_graph(
        self,
        messages: list[BaseMessage],
        context: LzuAgentContext,
        emit: EmitEvent,
    ) -> dict | None:
        agent = self.agent if context.conversation_id else self.stateless_agent
        config = {"recursion_limit": 24, "callbacks": [ModelMetrics()]}
        durability = None
        if context.conversation_id:
            config["configurable"] = {"thread_id": ask_thread_id(context.conversation_id)}
            durability = "exit"
        final: dict = {}
        buffer = RedactionBuffer()
        async with aclosing(agent.astream(
            {"messages": messages},
            config=config,
            context=context,
            durability=durability,
            stream_mode=["custom", "values"],
            version="v2",
        )) as updates:
            async for part in updates:
                if part["type"] == "values":
                    final = part["data"]
                elif part["type"] == "custom":
                    event, payload = part["data"]
                    if event == "delta":
                        text = buffer.feed(payload["text"])
                        if not text:
                            continue
                        payload = {**payload, "text": text}
                    await emit(event, payload)

        if context.profile_action is not None:
            return None
        answer = final.get("verified_answer") or ""
        if not answer:
            raise AppError("EMPTY_MODEL_RESPONSE", "模型暂未生成可用回答，请重试。", 502)
        if tail := buffer.flush():
            await emit("delta", {"text": tail})
        return redact_answer({
            "status": final.get("verified_status") or "answered",
            "route": final.get("route") or "general",
            "answer": answer,
            "citations": final.get("verified_citations") or [],
            "teacher_ids": final.get("verified_teacher_ids") or [],
            "output_incomplete": bool(final.get("output_incomplete") or context.output_incomplete),
        })
