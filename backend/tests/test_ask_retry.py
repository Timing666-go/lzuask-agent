import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from sqlalchemy import text
from starlette.requests import ClientDisconnect

from app.core.security import SlidingWindowRateLimiter
from app.infra.database import get_session
from app.infra.schema import ensure_schema
from app.main import app
from app.modules.ask import service as ask_service
from app.modules.ask.agent.schemas import LzuAgentContext, LzuAgentState
from app.modules.ask.router import AskStreamingResponse
from app.modules.ask.schemas import AskRequest
from app.modules.attachment.models import Attachment
from app.modules.conversation.models import ConversationTurn
from app.modules.conversation.service import ConversationService
from app.modules.teacher.scope import resolve_college


def configure_ask(monkeypatch, factory, node):
    async def session_dependency():
        async with factory() as session:
            yield session

    builder = StateGraph(LzuAgentState, context_schema=LzuAgentContext)
    builder.add_node("answer", node)
    builder.add_edge(START, "answer")
    builder.add_edge("answer", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    monkeypatch.setattr(ask_service, "AsyncSessionFactory", factory)
    monkeypatch.setitem(app.dependency_overrides, get_session, session_dependency)
    monkeypatch.setattr(app.state, "agent", graph, raising=False)
    monkeypatch.setattr(app.state, "stateless_agent", builder.compile(checkpointer=False), raising=False)
    monkeypatch.setattr(app.state, "rag", SimpleNamespace(retriever=object()), raising=False)
    monkeypatch.setattr(app.state, "ask_limiter", SlidingWindowRateLimiter(30, 60), raising=False)
    return graph


def client():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test.local",
        cookies={"lzuask_session": "test-session"},
    )


def event(response, kind):
    assert response.status_code == 200, response.text
    for frame in response.text.strip().split("\n\n"):
        name, _, payload = frame.partition("\n")
        if name == f"event: {kind}":
            return json.loads(payload.removeprefix("data: "))
    raise AssertionError(response.text)


async def create_conversation(factory):
    async with factory() as session:
        return (await ConversationService(session).create_conversation("test-user"))["conversation_id"]


def test_old_turn_retry_preserves_input_history_and_later_rows(run_postgres, monkeypatch):
    async def check(engine, factory):
        seen = []

        async def answer(state: LzuAgentState, runtime: Runtime[LzuAgentContext]):
            messages = [m.text for m in state["messages"]]
            seen.append((messages, runtime.context.teacher_scope.college, runtime.context.attachment_ids))
            return {"verified_answer": "旧轮重试成功", "route": "rag"}

        configure_ask(monkeypatch, factory, answer)
        conv_id = await create_conversation(factory)
        ai_college = resolve_college("AI学院")
        async with factory.begin() as session:
            session.add_all([
                ConversationTurn(conversation_id=conv_id, turn_index=0, status="answered", route="rag",
                                 question="此前问题", answer_text="此前答案"),
                ConversationTurn(conversation_id=conv_id, turn_index=1, status="failed",
                                 question="失败的旧问题", college=ai_college,
                                 attachments=[{"attachment_id": "old-att", "filename": "original.txt"}]),
                ConversationTurn(conversation_id=conv_id, turn_index=2, status="answered", route="rag",
                                 question="后来的问题", answer_text="后来的答案"),
                Attachment(attachment_id="old-att", user_id="test-user", conversation_id=conv_id,
                           filename="original.txt", file_path="", status="ready", is_active=False,
                           expires_at=datetime.now(timezone.utc) + timedelta(hours=1)),
                Attachment(attachment_id="new-att", user_id="test-user", conversation_id=conv_id,
                           filename="new.txt", file_path="", status="ready", is_active=True,
                           expires_at=datetime.now(timezone.utc) + timedelta(hours=1)),
            ])

        async with engine.begin() as conn:
            await conn.execute(text("""
                ALTER TABLE conversation_turns DROP COLUMN client_turn_id, DROP COLUMN attempt_id,
                    DROP COLUMN attempt_expires_at, DROP COLUMN request_snapshot
            """))
        await ensure_schema(engine)
        await ensure_schema(engine)
        async with client() as http:
            URL = f"/api/v1/conversations/{conv_id}"
            before = (await http.get(URL)).json()["data"]["turns"]
            target = before[1]
            response = await http.post("/api/v1/ask", json={
                "conversation_id": conv_id, "turn_id": target["turn_id"],
                "question": "替换问题", "filters": {"college": "信息学院"}, "attachment_ids": ["new-att"],
                "history": [{"question": "伪造的历史", "answer": "伪造的答案"}],
            })
            assert event(response, "start")["turn_id"] == target["turn_id"]
            assert event(response, "done")["answer"] == "旧轮重试成功"
            assert seen == [(["此前问题", "此前答案", "失败的旧问题"], ai_college, ["old-att"])]
            after = (await http.get(URL)).json()["data"]["turns"]
            assert [turn["turn_id"] for turn in after] == [turn["turn_id"] for turn in before]
            assert after[0] == before[0] and after[2] == before[2]
            assert after[1]["attachments"] == target["attachments"]
            assert after[1]["answer"]["status"] == "answered"

            # Older clients may continue to use the displayed turn index.
            indexed = await http.post("/api/v1/ask", json={
                "conversation_id": conv_id, "turn_index": 1, "question": "失败的旧问题",
            })
            assert event(indexed, "done")["turn_id"] == target["turn_id"]
            assert seen[0] == seen[1]

            other_conv = await create_conversation(factory)
            denied = await http.post("/api/v1/ask", json={
                "conversation_id": other_conv, "turn_id": target["turn_id"], "question": "其它会话的轮次",
            })
            assert denied.status_code == 400 and len(seen) == 2

    run_postgres(check)


def test_same_client_turn_replays_and_missing_first_turn_can_be_inserted(run_postgres, monkeypatch):
    async def check(_engine, factory):
        started = asyncio.Event()
        resume = asyncio.Event()
        messages_seen = []

        async def answer(state: LzuAgentState):
            texts = [msg.text for msg in state["messages"]]
            messages_seen.append(texts)
            if texts[-1] == "后发已入库":
                started.set()
                await resume.wait()
            return {"verified_answer": f"答复 {texts[-1]}", "route": "rag"}

        configure_ask(monkeypatch, factory, answer)
        conv_id = await create_conversation(factory)
        missing_key, anchor_key = str(uuid4()), str(uuid4())
        base = {"conversation_id": conv_id}
        missing = {**base, "question": "先失败的提问", "client_turn_id": missing_key}
        anchor = {**base, "question": "后发已入库", "client_turn_id": anchor_key}

        async with client() as http:
            invalid = await http.post("/api/v1/ask", json={**missing, "filters": {"college": "不存在的学院"}})
            assert invalid.status_code == 400
            active = asyncio.create_task(http.post("/api/v1/ask", json=anchor))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                duplicate = await http.post("/api/v1/ask", json=anchor)
                assert duplicate.status_code == 409
                assert duplicate.json()["error"]["code"] == "CONVERSATION_BUSY"
            finally:
                resume.set()
                original_answer = event(await active, "done")

            replay = await http.post("/api/v1/ask", json={**anchor, "question": "重复请求传来不同内容"})
            assert event(replay, "done") == original_answer
            assert messages_seen == [["后发已入库"]]
            missing_anchor = await http.post("/api/v1/ask", json={**missing, "before_client_turn_id": str(uuid4())})
            assert missing_anchor.status_code == 409
            assert missing_anchor.json()["error"]["code"] == "TURN_ANCHOR_NOT_FOUND"

            inserted = await http.post("/api/v1/ask", json={**missing, "before_client_turn_id": anchor_key})
            assert event(inserted, "done")["answer"] == "答复 先失败的提问"
            assert messages_seen[-1] == ["先失败的提问"]
            history = (await http.get(f"/api/v1/conversations/{conv_id}")).json()["data"]["turns"]
            assert [turn["client_turn_id"] for turn in history] == [missing_key, anchor_key]
            assert history[1]["turn_id"] == original_answer["turn_id"]

    run_postgres(check)


@pytest.mark.parametrize("disconnect_at", ["http.response.start", "http.response.body"])
def test_disconnected_stream_settles_attempt_even_before_first_text(run_postgres, monkeypatch, disconnect_at):
    async def check(_engine, factory):
        async def answer(_state: LzuAgentState):
            await asyncio.Event().wait()
            return {}

        graph = configure_ask(monkeypatch, factory, answer)
        conv_id = await create_conversation(factory)
        request = AskRequest(conversation_id=conv_id, question="断开的轮次", client_turn_id=uuid4())
        async with factory() as session:
            service = ask_service.AskService(session, graph, graph, retriever=object())
            prepared = await service.prepare_and_stream("test-user", "test-disconnect", request)

        async def send(message):
            if message["type"] == disconnect_at:
                raise OSError("peer disconnected")

        async def receive():
            await asyncio.Event().wait()

        with pytest.raises(ClientDisconnect):
            await AskStreamingResponse(prepared)({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
        async with factory() as session:
            detail = await ConversationService(session).get_conversation_detail("test-user", conv_id)
            assert detail["turns"][0]["answer"]["status"] == "failed"
            assert "中断" in detail["turns"][0]["error"]

    run_postgres(check)
