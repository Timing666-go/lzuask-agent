"""Offline tool execution, turn budgets and rolling checkpoints on disposable Postgres."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import ToolMessage

from app.core.agent_runtime import check_input
from app.core.context_budget import budgeted, node_budget
from app.core.exceptions import AppError
from app.core.model_context import compact_receipt, estimate_text_tokens
from app.modules.ask.agent.schemas import LzuAgentContext
from app.modules.ask.agent.tool_execution import execute_tool, finish_research
from app.modules.conversation import history
from app.modules.conversation.models import ConversationTurn
from app.modules.conversation.service import ConversationService


def request(ctx, call_id, query="成像"):
    return SimpleNamespace(runtime=SimpleNamespace(context=ctx), tool_call={
        "id": call_id, "name": "retrieve_teacher_kb", "args": {"queries": [query]},
    })


def test_concurrent_duplicates_one_logical_charge_and_two_retries(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr("app.core.tool_retry.asyncio.sleep", sleep)

    async def run():
        ctx = LzuAgentContext("u", "c", retriever=None)
        ok = ToolMessage(content='{"status":"ok"}', tool_call_id="a", artifact="原始材料")
        handler = AsyncMock(side_effect=[TimeoutError(), TimeoutError(), ok])
        a, b = await asyncio.gather(*(execute_tool(request(ctx, i), handler) for i in ("a", "b")))
        c = await execute_tool(request(ctx, "c"), handler)
        assert [r.tool_call_id for r in (a, b, c)] == ["a", "b", "c"]
        assert all(r.artifact is None and r.status == "success" for r in (a, b, c))
        assert handler.await_count == 3 and len(ctx.tool_keys) == len(ctx.tool_results) == 1
        assert [x.args[0] for x in sleep.await_args_list] == [0.5, 1.0]
        assert not ctx.inflight and not ctx.tool_errors

    asyncio.run(run())


def test_invalid_parameters_can_change_but_auth_never_retries():
    async def run():
        ctx = LzuAgentContext("u", "c", retriever=None)
        handler = AsyncMock(side_effect=[ValueError("secret"), AppError("FORBIDDEN", "secret", 403)])
        invalid = await execute_tool(request(ctx, "a"), handler)
        assert json.loads(invalid.text)["repairable"] and "secret" not in invalid.text
        denied = await execute_tool(request(ctx, "b", "核磁"), handler)
        assert denied.status == "error" and not json.loads(denied.text)["repairable"]
        assert "secret" not in denied.text
        disabled = await execute_tool(request(ctx, "c", "影像"), handler)
        assert json.loads(disabled.text)["error_code"] == "TOOL_DISABLED"
        assert handler.await_count == 2
        with pytest.raises(AppError, match="未获授权"):
            finish_research(ctx)
        ctx.collector.evidence_by_id["c1"] = "已有可核验的原文"
        finish_research(ctx)
        assert ctx.incomplete_evidence

    asyncio.run(run())


def test_deadline_never_starts_expired_lookup():
    async def run():
        ctx = LzuAgentContext("u", "c", retriever=None, research_deadline=0)
        handler = AsyncMock()
        result = await execute_tool(request(ctx, "a"), handler)
        assert json.loads(result.text)["error_code"] == "TOOL_TIMEOUT"
        handler.assert_not_awaited()

    asyncio.run(run())


def test_budget_is_per_turn_and_reserves_answer():
    @budgeted("ask")
    async def turn():
        for _ in range(3):
            check_input("ask.research", [], overhead=32000)
            await asyncio.sleep(0)
        assert node_budget("ask.research") == 0
        with pytest.raises(AppError):
            check_input("ask.research", [], overhead=1)
        check_input("ask.answer", [], overhead=32000)
        assert node_budget("ask.answer") == 0

    async def run():
        await asyncio.gather(turn(), turn())
        assert node_budget("ask.answer") == 64000

    asyncio.run(run())


def test_second_pass_keeps_structured_ids():
    raw = json.dumps(dict(status="ok", items=[
        dict(citation_id=f"c{i}", teacher_id=f"T{i}", excerpt="很长" * 500) for i in range(4)
    ]), ensure_ascii=False)
    short = compact_receipt(raw, 180)
    assert estimate_text_tokens(short) <= 180
    assert [r["teacher_id"] for r in json.loads(short)["items"]] == ["T0", "T1", "T2", "T3"]


def test_incremental_summary_preserves_speaker_recent_turns_and_retry_boundary(run_postgres, monkeypatch):
    async def check(_engine, factory):
        async with factory() as session:
            cid = (await ConversationService(session).create_conversation("test-user"))["conversation_id"]
        async with factory.begin() as session:
            def row(i):
                return ConversationTurn(
                    conversation_id=cid, turn_index=i, attempt_id=f"a{i}", status="answered",
                    question=f"原始需求{i}", answer_text=f"建议{i}" + "正文" * 1200,
                )
            rows = [row(i) for i in range(1, 8)]
            session.add_all(rows)
        first = dict(turn_id=rows[0].id, speaker="user", quote="原始需求1")
        model = AsyncMock(return_value=history.Summary(items=[
            first, {**first, "speaker": "assistant"}, {**first, "quote": "伪造的条件"},
            {**first, "turn_id": rows[-1].id},
        ]))
        async def concurrent_retry(*args, **kwargs):
            # No DB connection should be held while the model runs (pool size 1).
            async with factory.begin() as session:
                (await session.get(ConversationTurn, rows[0].id)).attempt_id = "new"
            return model.return_value

        monkeypatch.setattr(history, "_model", lambda: SimpleNamespace(ainvoke=concurrent_retry))
        await history.refresh_summary(cid, factory)
        async with factory() as session:
            assert not (await history.load_history(session, cid)).summary
        monkeypatch.setattr(history, "_model", lambda: SimpleNamespace(ainvoke=model))
        await history.refresh_summary(cid, factory)
        async with factory.begin() as session:
            data = await history.load_history(session, cid)
            assert [r.turn_index for r in data.rows] == [4, 5, 6, 7]
            assert json.loads(data.summary)["items"] == [first]
            assert not (await history.load_history(session, cid, before_index=3)).summary
            session.add(row(8))
        model.return_value = history.Summary(items=[first, dict(turn_id=rows[3].id, speaker="user", quote="原始需求4")])
        await history.refresh_summary(cid, factory)
        assert model.await_count == 2 and "原始需求1" in model.await_args.args[0][-1].text
        async with factory.begin() as session:
            data = await history.load_history(session, cid)
            assert len(data.rows) == 4 and len(json.loads(data.summary)["items"]) == 2
            (await session.get(ConversationTurn, rows[0].id)).attempt_id = "retry"
        async with factory.begin() as session:
            data = await history.load_history(session, cid)
            assert len(data.rows) == 8 and not data.summary
            (await session.get(ConversationTurn, rows[5].id)).request_snapshot = {"new_topic": True}
        async with factory() as session:
            data = await history.load_history(session, cid)
            assert [r.turn_index for r in data.rows] == [6, 7, 8] and not data.summary

    run_postgres(check)


def test_real_react_middleware_repair_and_on_demand_read(monkeypatch):
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessage, HumanMessage
    from app.modules.ask.agent import academic_advisor, tools

    observations = []
    schemas = []

    class FakeModel(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            schemas.append({t.name for t in tools})
            return self

        def with_structured_output(self, schema, **kwargs):
            return self

        def _generate(self, messages, *args, **kwargs):
            observations.extend(m for m in messages if isinstance(m, ToolMessage))
            return super()._generate(messages, *args, **kwargs)

    calls = [
        ("search_teachers_sql", {"cursor": "bad-cursor"}),
        ("search_teachers_sql", {"name": "测试老师"}),
        ("read_evidence", {"evidence_id": "c1", "query": "研究方向"}),
    ]
    model = FakeModel(responses=[
        AIMessage("", tool_calls=[{"name": name, "id": str(i), "args": args}])
        for i, (name, args) in enumerate(calls)
    ])
    monkeypatch.setattr(academic_advisor, "init_chat_model", lambda **kwargs: model)
    monkeypatch.setattr(academic_advisor, "get_stream_writer", lambda: lambda event: None)
    monkeypatch.setattr(tools.faculty_repo, "search_teachers", lambda *a, **kw: [
        dict(name="测试老师", teacher_id="T100", college="测试学院", research_interests="智能存储")
    ])
    collect, _ = academic_advisor.init_academic_advisor()
    ctx = LzuAgentContext("u", "c", retriever=None, question="查测试老师")
    asyncio.run(collect({"messages": [HumanMessage(ctx.question)]}, SimpleNamespace(context=ctx)))
    assert json.loads(observations[0].text)["error_code"] == "INVALID_TOOL_ARGUMENT"
    assert "read_evidence" not in schemas[0] and "read_evidence" in schemas[-1]
    assert ctx.collector.tool_outcomes[-1]["tool"] == "read_evidence"
    assert "智能存储" in ctx.tool_results[-1].text and len(ctx.tool_keys) == 3


def test_usage_observations_separate_estimate_from_actual(monkeypatch):
    from app.core import metrics
    from langchain_core.messages import HumanMessage, AIMessage
    observations = []
    monkeypatch.setattr(metrics, "record", lambda stage, **kw: observations.append((stage, kw)))

    async def run():
        callback = metrics.ModelMetrics()
        await callback.on_chat_model_start({}, [[HumanMessage("核验姓名")]], run_id="a")
        message = AIMessage("ok", usage_metadata={
            "input_tokens": 80, "output_tokens": 10, "total_tokens": 90, "input_token_details": {"cache_read": 24},
        })
        await callback.on_llm_end(SimpleNamespace(
            generations=[[SimpleNamespace(message=message)]], llm_output=None,
        ), run_id="a")
        assert not callback.started
        event, stats = observations.pop()
        assert event == "model_usage" and stats["estimated_messages"] != stats["input_tokens"]
        assert (stats["input_tokens"], stats["output_tokens"], stats["cache_read"]) == (80, 10, 24)

    asyncio.run(run())


def test_very_long_relevant_line_wins_over_short_unrelated_sentence():
    from app.modules.teacher.passages import select_teacher_excerpt
    text = "简介" * 800 + "自适应纠删码" + "正文" * 300 + "。其他信息。"
    kept = select_teacher_excerpt(text, "自适应纠删码", 90)
    assert "自适应纠删码" in kept and kept in text and estimate_text_tokens(kept) <= 90


def test_repeated_followup_excludes_all_displayed_recommendations_then_resets():
    from app.modules.ask.agent.orchestrator import _apply_task_constraints
    from app.modules.ask.agent.schemas import RouteResult
    ctx = LzuAgentContext("u", "c", retriever=None, previous_constraints={
        "displayed_recommendation_ids": ["T2", "T3"], "excluded_recommendation_ids": ["T1", "T2"],
        "paper_year_from": 2021,
    }, constraint_source_turn_id=7)
    _apply_task_constraints(RouteResult(
        intent="academic_advisor", reason="换一批", exclude_previous_recommendations=True,
    ), ctx)
    assert ctx.excluded_recommendation_ids == ("T1", "T2", "T3")
    _apply_task_constraints(RouteResult(
        intent="academic_advisor", reason="新任务", new_topic=True, paper_year_from=2025,
    ), ctx)
    assert not ctx.excluded_recommendation_ids and ctx.paper_year_from == 2025
    assert ctx.task_snapshot(12)["constraints"]["source_turn_id"] == 12


def test_history_reserves_each_recent_pair_even_after_a_long_answer():
    from app.core.model_context import message_tokens
    rows = [SimpleNamespace(question=f"需求{i}", answer=f"答复{i}" + "内容" * 2470) for i in range(4)]
    kept = history.History(rows).messages("追问")
    assert len(kept) == 8 and sum(map(message_tokens, kept)) <= 5000
    for i in range(4):
        assert f"需求{i}" in kept[2*i].text and f"答复{i}" in kept[2*i+1].text


def test_summary_coalesces_new_turn_during_generation(monkeypatch):
    async def run():
        entered = asyncio.Event()
        done = asyncio.Event()
        calls = []

        async def refresh(cid, factory):
            calls.append(cid)
            entered.set()
            await done.wait()

        monkeypatch.setattr(history, "refresh_summary", refresh)
        data = history.History([], backlog=True)
        history.schedule_summary("conversation", data, "", "")
        await entered.wait()
        for _ in range(3):
            history.schedule_summary("conversation", data, "", "")
        done.set()
        await asyncio.gather(*history._running.values())
        assert calls == ["conversation", "conversation"]
        assert not history._running

    asyncio.run(run())


def test_team_plans_with_the_retrieved_passage_from_each_document(monkeypatch):
    from app.modules.conversation.workflow import PlanningContext
    from app.modules.team import service
    from app.modules.team.schemas import TeamRecommendRequest

    async def plan(*args, context, **kw):
        batch = context.planning.messages("组队", "项目要求", stage="team.plan")
        assert "甲的检索段" in batch[-1].text and "乙的检索段" in batch[-1].text
        assert "过长原文" not in batch[-1].text
        return {"status": "clarify", "clarification": "请提供细节"}

    obj = service.TeamAgentService.__new__(service.TeamAgentService)
    obj.retriever = AsyncMock()
    obj.retriever.retrieve_attachments.side_effect = [
        [SimpleNamespace(content="甲的检索段")], [SimpleNamespace(content="乙的检索段")],
    ]
    obj.graph = SimpleNamespace(ainvoke=plan)
    monkeypatch.setattr(service.faculty_repo, "get_teachers_by_ids", lambda *_: [])
    documents = (("甲", "过长原文"*5000), ("乙", "过长原文"*5000))
    planning = PlanningContext(documents=documents, attachments=[("u", n, n, t) for n, t in documents])
    asyncio.run(obj.recommend_team(TeamRecommendRequest(requirement="项目要求"), planning=planning))


def test_team_index_timeout_uses_available_original(monkeypatch):
    from app.modules.team.service import TeamAgentService
    monkeypatch.setattr("app.core.tool_retry.asyncio.sleep", AsyncMock())
    obj = TeamAgentService.__new__(TeamAgentService)
    obj.retriever = AsyncMock()
    obj.retriever.retrieve_attachments.side_effect = TimeoutError
    text = "正文" * 6500 + "目标是监测土壤水分。"
    result = asyncio.run(obj.project_material("监测土壤水分", "u", "k", text))
    assert "监测土壤水分" in result and obj.retriever.retrieve_attachments.await_count == 3


def test_scoped_tool_rejection_is_not_reported_as_success():
    async def run():
        ctx = LzuAgentContext("u", "c", retriever=None)
        handler = AsyncMock(return_value=ToolMessage(
            content='{"status":"forbidden","message":"超出本轮范围"}', tool_call_id="a",
        ))
        denied = await execute_tool(request(ctx, "a"), handler)
        assert denied.status == "error" and json.loads(denied.text)["repairable"] is False
        assert not ctx.tool_results and handler.await_count == 1

    asyncio.run(run())


def test_answer_cards_only_use_headers_and_show_actual_offered_text(monkeypatch):
    from langchain_core.messages import AIMessage, HumanMessage
    from app.modules.ask.agent import academic_advisor as advisor
    ctx = LzuAgentContext("u", "c", retriever=None, question="研究方向")
    for tid in ("T1", "T2"):
        ctx.collector.register_teacher_citation(tid, "甲", "学院", "", "", "方向", "无关的旧摘录")
    model = SimpleNamespace(with_structured_output=lambda *a, **kw: None)
    monkeypatch.setattr(advisor, "init_chat_model", lambda **kw: model)
    monkeypatch.setattr(advisor, "get_stream_writer", lambda: lambda event: None)
    monkeypatch.setattr(advisor, "pack_collected_evidence", lambda *a: ["[c1] 甲（学院）\n实际证据内容。文中提到[c2]。"])
    monkeypatch.setattr(advisor, "stream_answer", AsyncMock(return_value=AIMessage("结论[c1]")))
    _, write = advisor.init_academic_advisor()
    asyncio.run(write({"messages": [HumanMessage(ctx.question)]}, SimpleNamespace(context=ctx)))
    assert set(ctx.collector.citations_by_id) == {"c1"}
    assert "实际证据内容" in ctx.collector.citations_by_id["c1"]["excerpt"]


@pytest.mark.parametrize("reason", ["length", "max_tokens", "model_length"])
def test_proposal_refuses_even_parseable_truncated_output(reason):
    from app.modules.proposal.generator import _write, Revisions

    async def stream(*args, **kwargs):
        yield SimpleNamespace(tool_call_chunks=[{
            "args": '{"sections":[{"section_id":"a","markdown":"正文"}]}',
        }], response_metadata={})
        yield SimpleNamespace(tool_call_chunks=[], response_metadata={"finish_reason": reason})

    with pytest.raises(ValueError, match="incomplete"):
        asyncio.run(_write(SimpleNamespace(astream=stream), [], Revisions, None))


def test_team_retrieval_and_generation_share_deadline(monkeypatch):
    from app.core.config import settings
    from app.modules.team import service
    from app.modules.team.schemas import TeamRecommendRequest
    from app.modules.conversation.workflow import PlanningContext

    async def slow(*args):
        await asyncio.sleep(0.2)
        return "附件摘录"

    monkeypatch.setattr(settings.app, "team_timeout_seconds", 0.05)
    monkeypatch.setattr(service.faculty_repo, "get_teachers_by_ids", lambda *_: [])
    obj = service.TeamAgentService.__new__(service.TeamAgentService)
    obj.graph = AsyncMock()
    obj.graph.ainvoke.return_value = {"status": "clarify", "clarification": "补充信息"}
    obj.retriever = None
    obj.project_material = slow
    ctx = PlanningContext(attachments=[("u", "甲.pdf", "key", "资料")])
    with pytest.raises(AppError) as exc:
        asyncio.run(obj.recommend_team(TeamRecommendRequest(requirement="组队"), planning=ctx))
    assert exc.value.code == "TEAM_TIMEOUT"
    obj.graph.ainvoke.assert_not_awaited()
