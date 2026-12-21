"""Recover real workflows with new sessions and rebuilt graphs against disposable Postgres."""

import json
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import select

from app.core.exceptions import AppError
from app.main import app
from app.modules.ask.agent import academic_advisor, orchestrator
from app.modules.ask.agent.schemas import RouteResult
from app.modules.channel import workflow as channel_flow
from app.modules.channel.schemas import CompanyDrafts
from app.modules.channel.service import ChannelService
from app.modules.conversation.models import ConversationTurn, TurnStep
from app.modules.conversation.recovery import Step, execution_steps
from app.modules.conversation.service import ConversationService
from app.modules.proposal.generator import ProposalGenerator, Review
from app.modules.team import workflow as team_flow
from app.modules.team.service import TeamAgentService
from tests.test_ask_retry import client, configure_ask, create_conversation, event
from tests.test_channel import FakeModel as ChannelModel, FakeProviders
from tests.test_team_replan import COLLEGE, ROLES, FakeModel, FakeRetriever, _draft


async def new_conversation(factory, module):
    async with factory() as session:
        return (await ConversationService(session).create_conversation("test-user", module=module))["conversation_id"]


async def saved_steps(factory):
    async with factory() as session:
        return list(await session.scalars(select(TurnStep.name)))


def test_team_retry_only_searches_failed_role(run_postgres, monkeypatch):
    async def check(engine, factory):
        configure_ask(monkeypatch, factory, lambda state: {})
        monkeypatch.setattr(team_flow.faculty_repo, "get_teachers_by_ids", lambda ids: {
            tid: {"teacher_id": tid, "name": tid, "college": COLLEGE} for tid in ids
        })
        monkeypatch.setattr(team_flow.faculty_repo, "search_teachers", lambda **kwargs: [])
        monkeypatch.setattr(app.state, "team_service", None, raising=False)
        cid = await new_conversation(factory, "team")
        body = {"conversation_id": cid, "client_turn_id": str(uuid4()), "college": COLLEGE,
                "requirement": "请安排三人分工", "count": 3}
        retriever = FakeRetriever()
        a, b, c = [r["query"] for r in ROLES[:3]]
        lookup = retriever.retrieve_teachers
        calls = Counter()

        async def search(**kwargs):
            query = kwargs["queries"][0]
            calls[query] += 1
            if query == c and calls[query] <= 3:
                raise AppError("TEACHER_SEARCH_FAILED", "检索服务暂时不可用", 503)
            return await lookup(**kwargs)

        retriever.retrieve_teachers = search

        def install():
            model = FakeModel([_draft(3)])
            service = TeamAgentService.__new__(TeamAgentService)
            service.graph = team_flow.build_team_graph(model)
            service.retriever = retriever
            app.state.team_service = service
            return model

        async with client() as http:
            first = install()
            failure = await http.post("/api/v1/team/recommend", json=body)
            assert failure.status_code == 503, failure.text
            saved = await saved_steps(factory)
            assert "team.plan" in saved and len(saved) == 3
            assert first.planning_inputs and calls == {a: 1, b: 1, c: 3}
            await engine.dispose()
            second = install()
            response = await http.post("/api/v1/team/recommend", json=body, headers={"Accept": "text/event-stream"})
            result = event(response, "done")
            assert len(result["members"]) == 3
            assert not second.planning_inputs and calls == {a: 1, b: 1, c: 4}
            assert await saved_steps(factory) == []
            replay = await http.post("/api/v1/team/recommend", json=body)
            assert replay.json()["data"] == result and calls[c] == 4

    run_postgres(check)


def test_ask_rebuilds_collector_without_repeating_research(run_postgres, monkeypatch):
    async def check(engine, factory):
        configure_ask(monkeypatch, factory, lambda state: {})
        route = AsyncMock(return_value=RouteResult(intent="academic_advisor", reason="查询研究方向"))
        monkeypatch.setattr(orchestrator.intent_router, "route", route)
        monkeypatch.setattr(orchestrator, "init_chitchat_agent", lambda: lambda state: {})
        monkeypatch.setattr(academic_advisor, "init_chat_model", Mock())
        calls = []

        async def research(*args, context, **kwargs):
            calls.append("search")
            context.collector.register_teacher_citation("demo-001", "兰剑", COLLEGE, "", "", "方向", "智能存储系统")

        async def answer(model, messages, *args, **kwargs):
            calls.append("answer")
            assert "智能存储系统" in messages[-1].text
            if calls.count("answer") == 1:
                raise AppError("ASK_TIMEOUT", "模拟作答超时", 504)
            return AIMessage(content="智能存储系统[c1]")

        monkeypatch.setattr(academic_advisor, "create_agent", lambda **kw: SimpleNamespace(ainvoke=research))
        monkeypatch.setattr(academic_advisor, "stream_answer", answer)
        cid = await create_conversation(factory)
        body = {"conversation_id": cid, "client_turn_id": str(uuid4()), "question": "查询做存储的老师"}
        async with client() as http:
            app.state.agent = orchestrator.init_lzu_orchestrator(InMemorySaver())
            failed = await http.post("/api/v1/ask", json=body)
            assert event(failed, "error")["code"] == "ASK_TIMEOUT"
            assert set(await saved_steps(factory)) == {"ask.route", "ask.evidence"}
            await engine.dispose()
            app.state.agent = orchestrator.init_lzu_orchestrator(InMemorySaver())
            result = event(await http.post("/api/v1/ask", json=body), "done")
            assert result["teacher_ids"] == ["demo-001"] and result["citations"][0]["citation_id"] == "c1"
            assert calls == ["search", "answer", "answer"] and route.await_count == 1
            assert await saved_steps(factory) == []

    run_postgres(check)


def test_channel_recovers_hits_after_analysis_failure(run_postgres, monkeypatch):
    async def check(engine, factory):
        configure_ask(monkeypatch, factory, lambda state: {})
        monkeypatch.setattr(app.state, "channel_limiter", app.state.ask_limiter, raising=False)
        monkeypatch.setattr(app.state, "channel_service", None, raising=False)
        cid = await new_conversation(factory, "channel")
        body = {"conversation_id": cid, "client_turn_id": str(uuid4()), "requirement": "电池回收"}
        providers = FakeProviders()
        async with client() as http:
            for first in (True, False):
                model = ChannelModel()
                if first:
                    original = model.with_structured_output
                    model.with_structured_output = lambda schema, **kw: (
                        SimpleNamespace(ainvoke=AsyncMock(side_effect=ValueError("invalid")))
                        if schema is CompanyDrafts else original(schema, **kw)
                    )
                service = ChannelService.__new__(ChannelService)
                service.providers = providers
                service.graph = channel_flow.build_channel_graph(model, providers)
                app.state.channel_service = service
                response = await http.post("/api/v1/channel/search", json=body)
                if first:
                    assert response.status_code == 502, response.text
                    assert len(await saved_steps(factory)) == 3
                else:
                    assert response.json()["data"]["companies"]
                    assert not model.planning_inputs and len(providers.queries) == 2
                    assert await saved_steps(factory) == []

    run_postgres(check)


def test_proposal_retries_revision_without_rewriting_draft(run_postgres, monkeypatch):
    async def check(engine, factory):
        configure_ask(monkeypatch, factory, lambda state: {})
        monkeypatch.setattr(app.state, "proposal_generator", None, raising=False)
        cid = await new_conversation(factory, "proposal")
        url = f"/api/v1/proposals/{cid}"
        calls = []

        async def review(*args, **kwargs):
            calls.append("review")
            return Review(issues=[{"section_id": "s1", "correction": "补充验收指标"}])

        def writer(name):
            async def stream(*args, **kwargs):
                calls.append(name)
                if name == "Revisions" and calls.count(name) == 1:
                    raise TimeoutError
                data = {"sections": [{"section_id": "s1", "markdown": "修改稿" if name == "Revisions" else "初稿"}]}
                if name == "ProposalContent":
                    data["title"] = "验收方案"
                yield SimpleNamespace(tool_call_chunks=[{"name": name, "args": json.dumps(data)}])
            return SimpleNamespace(astream=stream)

        def install():
            generator = ProposalGenerator.__new__(ProposalGenerator)
            generator.writer = writer("ProposalContent")
            generator.reviewer = SimpleNamespace(ainvoke=review)
            generator.reviser = writer("Revisions")
            app.state.proposal_generator = generator

        async with client() as http:
            install()
            outline = (await http.post(url + "/outline", json={
                "brief": "合作验收", "requested_titles": ["验收"],
            })).json()["data"]
            request = {"outline_token": outline["outline_token"], "sections": outline["sections"],
                       "client_turn_id": str(uuid4())}
            failure = await http.post(url + "/generate", json=request)
            assert failure.status_code == 504, failure.text
            reopened = (await http.get(url)).json()["data"]["outline"]
            assert reopened["resume_client_turn_id"] == request["client_turn_id"]
            install()
            result = await http.post(url + "/generate", json=request, headers={"Accept": "text/event-stream"})
            assert event(result, "delta")["text"] == "初稿"
            assert event(result, "done")["draft"]["sections"][0]["markdown"] == "修改稿"
            assert calls == ["ProposalContent", "review", "Revisions", "Revisions"]
            assert await saved_steps(factory) == []

    run_postgres(check)


def test_expired_attempt_cannot_overwrite_steps_or_finish(run_postgres):
    from datetime import datetime, timedelta, timezone

    async def check(engine, factory):
        cid = await new_conversation(factory, "team")
        key = str(uuid4())

        async def start():
            async with factory() as db:
                service = ConversationService(db)
                conv, prior = await service.lock_turn("test-user", cid, client_turn_id=key,
                                                       turn_id=None, turn_index=None, module="team")
                turn = await service.start_turn(conv, prior, client_turn_id=key, insertion_index=None, question="任务",
                                                college="", image_urls=[], attachments=[], snapshot={})
                return cid, turn.id, turn.attempt_id

        original = await start()
        async with factory() as db, execution_steps(db, original, "team", ["file-v1"]):
            await Step("plan").save({"count": 2})
            late = Step("search")
        # 模拟进程意外退出，未运行 finish_turn，等待租约过期后由新的请求接管。
        async with factory.begin() as db:
            row = await db.get(ConversationTurn, original[1])
            row.attempt_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await engine.dispose()
        current = await start()
        assert current[1] == original[1] and current[2] != original[2]
        async with factory() as db, execution_steps(db, current, "team", ["file-v1"]):
            assert Step("plan").load() == {"count": 2}
            await Step("search").save({"id": "new"})
        with pytest.raises(AppError, match="任务已结束"):
            await late.save({"id": "old"})
        async with factory() as db:
            assert not await ConversationService(db).finish_turn(*original, status="answered")
        async with factory() as db, execution_steps(db, current, "team", ["file-v2"]):
            assert Step("plan").load() is None
        async with factory() as db, execution_steps(db, current, "team", ["file-v1"]):
            assert Step("search").load() == {"id": "new"}
            assert await ConversationService(db).finish_turn(*current, status="answered")
        assert not await saved_steps(factory)

    run_postgres(check)
