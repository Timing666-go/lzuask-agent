"""上下文和循环控制的回归测试。不需要连接模型或向量库。"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.core.agent_runtime import ResearchBudget, check_input, observe, record, skill, tool_key
from app.core.config import settings
from app.core.exceptions import AppError
from app.core.model_context import estimate_text_tokens, fit_messages, message_tokens, with_images
from app.modules.ask.agent.academic_advisor import _filter_calls
from app.modules.ask.agent.evidence import pack_tool_results
from app.modules.conversation.workflow import PlanningContext
from app.modules.memory.context import MemorySelection, fit_memory_messages
from app.modules.memory.episodes import EpisodeIndex
from app.modules.memory.schemas import MemoryItem


def test_tool_exchange_all_or_none_and_keeps_short_reply():
    calls = AIMessage("", tool_calls=[dict(name="read", args={}, id=str(i)) for i in range(3)])
    current = HumanMessage("对比三位老师")
    replies = [ToolMessage("短结果" if i == 1 else "正文"*5000, tool_call_id=str(i)) for i in range(3)]
    for budget in (280, 1024, 8000):
        packed = fit_messages([current, calls, *replies], budget)
        assert sum(map(message_tokens, packed)) <= budget
        assert [x.tool_call_id for x in packed[2:]] == ["0", "1", "2"]
        assert packed[3].text == "短结果" and packed[2].text.endswith("…")
    for invalid in (replies[:2], replies + replies[:1]):
        assert fit_messages([current, calls, *invalid], 16000) == [current]
    assert fit_messages([current, calls, *replies], 60) == [current]


def test_memory_before_stale_history_and_image_accounting():
    profile = MemorySelection(profile=(MemoryItem(memory_id="1", revision=1, field="research_topic", value="光纤传感"),))
    question = with_images(HumanMessage("结合我的方向推荐"), ["data:fake"])
    history = [HumanMessage("旧问题"), AIMessage("旧"*42)]
    budget = message_tokens(question) + sum(map(message_tokens, history))
    packed = fit_memory_messages([*history, question], budget, profile)
    assert len(packed) == 1 and "光纤传感" in packed[0].text
    assert sum(map(message_tokens, packed)) <= budget and "光纤传感" not in question.text
    with pytest.raises(AppError, match="输入过长"):
        fit_memory_messages([question], message_tokens(question)-1, profile)


def test_large_documents_preserve_late_constraints_and_other_files():
    text = "甲"*5000 + "光纤传感泄漏预警" + "乙"*5500 + "验收单位待定"
    ctx = PlanningContext(documents=(("需求", text), ("补充", "不得使用原始数据")))
    messages = ctx.messages("规划岗位", "光纤传感泄漏预警")
    assert all(t in messages[-1].text for t in ("光纤传感泄漏预警", "验收单位待定", "不得使用原始数据"))
    assert sum(map(message_tokens, messages)) + 800 <= settings.app.input_token_budget


def test_evidence_rotation_json_cost_and_false_references():
    sources = [
        ToolMessage('[c1] "长段"\n' + '甲\\"'*1800 + '\n[c2] 第二位', name="retrieve_teacher_kb", tool_call_id="1"),
        ToolMessage("[c3] 另一来源", name="search_teachers_sql", tool_call_id="2"),
        ToolMessage("[c999] 附件", name="search_user_attachments", tool_call_id="3"),
    ]
    for budget in (500, 650, 6000):
        packed = pack_tool_results(sources, lambda x:x, budget)
        assert estimate_text_tokens(json.dumps(packed, ensure_ascii=False)) <= budget
        assert "[c1]" in packed[0] and "[c3]" in packed[1] and "[c999]" not in "".join(packed)
        assert budget < 650 or "[c2]" in packed[-1]


def test_duplicate_default_and_unavailable_call_removed_before_toolnode():
    name = "search_teachers_sql"
    ctx = SimpleNamespace(tool_keys=set())
    original = AIMessage("", additional_kwargs={"tool_calls": ["raw"]}, tool_calls=[
        dict(id="a", name=name, args={"keyword":" 光纤 "}),
        dict(id="b", name=name, args={"keyword":"光纤", "limit":10, "name": None}),
        dict(id="c", name="search_user_attachments", args={}),
    ])
    response = ModelResponse(result=[original])
    filtered = _filter_calls(response, ctx, {name}).result[0]
    assert [c["id"] for c in filtered.tool_calls] == ["a"] and "tool_calls" not in filtered.additional_kwargs
    assert len(original.tool_calls) == 3
    ctx.tool_keys.add((name, tool_key(name, {"keyword":"光纤"})))
    assert not _filter_calls(response, ctx, {name}).result[0].tool_calls
    assert tool_key(name, {"limit":4}) != tool_key(name, {"limit":8})
    assert tool_key("retrieve_teacher_kb", {"queries":["x"," x "]}) == tool_key(
        "retrieve_teacher_kb", {"queries":["x"], "teacher_ids":None, "top_k":6})


def test_research_limit_does_not_charge_final_or_other_run():
    budget = ResearchBudget()
    message = [HumanMessage("查证")]
    overhead = settings.app.input_token_budget - message_tokens(message[0])
    assert budget.allow("team", message, overhead) and budget.allow("team", message, overhead)
    assert not budget.allow("team", message, 0)
    assert ResearchBudget().allow("team", message, 0)
    assert check_input("final", message, overhead=overhead) == message
    with pytest.raises(AppError):
        check_input("final", message, overhead=overhead+1)


def test_observers_task_local_skills_allowlisted():
    async def task(name):
        events = []
        with observe(lambda node, **data: events.append((node, data.get("skill")))):
            await asyncio.sleep(0)
            assert "description:" not in skill(name)
        record("outside")
        assert events == [("skill", name)]

    async def run():
        await asyncio.gather(*(task(name) for name in (
            "team-roles", "teacher-evidence", "proposal-writing", "proposal-review", "project-filters", "industry-query")))
    asyncio.run(run())
    with pytest.raises(ValueError):
        skill("../unknown")


@pytest.mark.parametrize("failed", [None, "dense", "sparse"])
def test_episode_real_rrf_and_degraded_lookup(failed):
    filters = []
    async def search(collection, *, anns_field, filter, **kwargs):
        filters.append(filter)
        if anns_field == failed:
            raise TimeoutError
        return [[{"id":v} for v in [anns_field, anns_field, "shared"]]]

    client = SimpleNamespace(has_collection=AsyncMock(return_value=True), search=search)
    store = SimpleNamespace(aclient=client, collection_name="fixture",
                            embedding_func=SimpleNamespace(aembed_query=AsyncMock(return_value=[0.5])))
    ids = asyncio.run(EpisodeIndex(store).search("account_A", "上次查的老师"))
    assert filters == ['user_id == "account_A"']*2
    assert len(ids) == len(set(ids))
    if failed:
        assert ids == ["dense" if failed == "sparse" else "sparse", "shared"]
    else:
        assert ids[0] == "shared"



def test_constrained_source_tools_are_actually_unbound():
    from app.modules.ask.agent.academic_advisor import _available_tools, _TOOLS
    ctx = SimpleNamespace(attachment_ids=["m1"], directory_only=True)
    allowed = {t.name for t in _available_tools(_TOOLS, ctx)}
    assert {"search_teachers_sql", "get_teacher_detail"} <= allowed
    assert not {"search_user_attachments", "search_teacher_papers"} & allowed
    ctx.directory_only = False
    assert {t.name for t in _available_tools(_TOOLS, ctx)} == {t.name for t in _TOOLS} - {"read_evidence"}
    ctx.collector = SimpleNamespace(evidence_by_id={"c1": "原文"})
    assert len(_available_tools(_TOOLS, ctx)) == len(_TOOLS)


def test_proposal_review_drops_only_uncited_material(monkeypatch):
    from app.modules.proposal.generator import _messages, Review
    from app.modules.proposal.schemas import ProposalEvidence
    monkeypatch.setattr(settings.app, "input_token_budget", 8000)
    sources = [ProposalEvidence(evidence_id="P1", title="指南", excerpt="窗口待核实"),
               ProposalEvidence(evidence_id="M1", title="附件甲", excerpt="甲"*9000, attachment_id="a"),
               ProposalEvidence(evidence_id="M2", title="附件乙", excerpt="验收要求", attachment_id="b")]
    prompt = _messages("审查", "确认正文", Review, sources=sources, cited={"M2"})[-1].text
    assert all(s in prompt for s in ("窗口待核实", "验收要求", "确认正文")) and "附件甲" not in prompt
    with pytest.raises(AppError):
        _messages("审查", "确认正文", Review, sources=sources, cited={"M1"})



def test_proposal_writing_reserves_skill_and_outline_before_attachment_search(monkeypatch):
    from app.modules.proposal.generator import ProposalGenerator
    from app.modules.proposal.schemas import ProposalContent, ProposalEvidence, ProposalInput
    monkeypatch.setattr(settings.app, "input_token_budget", 8000)
    generator = ProposalGenerator.__new__(ProposalGenerator)
    generator._attachment_evidence = AsyncMock(return_value=[
        ProposalEvidence(evidence_id="M1", title="中试记录", excerpt="待复核", attachment_id="a"),
    ])

    async def available(instruction, outline):
        await generator._prepare("user", ProposalInput(brief="储能验证"), None, [object()],
                                 instruction=instruction, schema=ProposalContent, outline_text=outline)
        return generator._attachment_evidence.await_args.args[-1]

    plain = asyncio.run(available("写作", ""))
    guidance = skill("proposal-writing")
    outline = "待确认的具体交付内容" * 16
    with_skill = asyncio.run(available("写作" + guidance, outline))
    assert 0 < with_skill < plain
    assert plain - with_skill == estimate_text_tokens(guidance) + estimate_text_tokens(outline)
    with pytest.raises(AppError) as err:
        asyncio.run(available("写作" + guidance, outline * 90))
    assert err.value.code == "CONTEXT_LIMIT"
    assert generator._attachment_evidence.await_count == 2



def test_proposal_review_requires_complete_schema_even_without_tool_call():
    from app.modules.proposal.generator import _validated_review
    args = {"issues": [{"section_id": "s2", "correction": "不要虚构金额"}]}
    tool = dict(name="Review", id="r1", args=args)
    normal = _validated_review(AIMessage("", tool_calls=[tool]))
    assert normal == _validated_review(AIMessage(json.dumps(args)))
    assert normal.issues[0].section_id == "s2"
    assert not _validated_review(AIMessage('{"issues": []}')).issues
    for invalid in (
        AIMessage("通过"), AIMessage(""), AIMessage('{}'), AIMessage('{"issues": [], "error": true}'),
        AIMessage('{"issues": []}', invalid_tool_calls=[dict(id="bad", name="Review", args="{")]),
        AIMessage('{"issues": []}', response_metadata={"finish_reason": "length"}),
        AIMessage("", tool_calls=[tool, tool]), AIMessage("", tool_calls=[dict(tool, name="Wrong")]),
    ):
        with pytest.raises(ValueError):
            _validated_review(invalid)
