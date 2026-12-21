import asyncio
from itertools import combinations_with_replacement
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

from langchain_core.messages import AIMessage, HumanMessage

from app.modules.ask.agent import orchestrator
from app.modules.ask.agent.intent_router import direct_recommendation_limit
from app.modules.ask.agent.output import TeacherIdRedactor
from app.modules.ask.agent.recommendations import EvidenceSelection, RecommendationDraft, pack_evidence, render_recommendations
from app.modules.ask.agent.schemas import LzuAgentContext, RouteResult, TeacherLookup
from app.modules.ask.agent.verifier import verifier_node
from app.modules.teacher.scope import TeacherScope
from app.rag.retriever import HybridRRFRetriever


def new_context(**kwargs: Any) -> LzuAgentContext:
    return LzuAgentContext(
        user_id="test",
        conversation_id="",
        retriever=Mock(spec=HybridRRFRetriever),
        **kwargs,
    )


def test_teacher_ids_are_cleaned_across_stream_boundaries():
    teacher_ids = ("T046UU36", "da85391ee626e660fc42fd83")
    examples = (
        ("老师是兰剑。教师编号：T046UU36。见[c1]。", "老师是兰剑。。见[c1]。"),
        ("教师编号：da85391ee626e660fc42fd83", ""),
        ('内部 teacher_id="T046UU36"；其他正常。', "内部 ；其他正常。"),
        ("见 `T046UU36`，论文原文。", "见 ，论文原文。"),
        ("DOI 10.1000/test、项目 123456789、期刊代码 XT046UU36X。", "DOI 10.1000/test、项目 123456789、期刊代码 XT046UU36X。"),
    )
    for source, expected in examples:
        assert TeacherIdRedactor(teacher_ids).clean(source) == expected
        for split_a, split_b in combinations_with_replacement(range(len(source) + 1), 2):
            redactor = TeacherIdRedactor(teacher_ids)
            streamed = (
                redactor.feed(source[:split_a])
                + redactor.feed(source[split_a:split_b])
                + redactor.feed(source[split_b:])
                + redactor.feed("", final=True)
            )
            assert streamed == expected


def test_mentioning_unrelated_teachers_does_not_create_citations():
    context = new_context()
    context.collector.register_teacher_citation("candidate1", "教师甲", "学院", "", "", "研究方向", "片段")
    result = asyncio.run(verifier_node(
        {"messages": [AIMessage(content="未查到指定老师。教师甲与所查姓名不符。")]},
        SimpleNamespace(context=context),
    ))
    assert result["verified_citations"] == []
    assert result["verified_teacher_ids"] == []


def test_named_lookup_accepts_only_explicit_citations_for_the_resolved_teacher():
    context = new_context(resolved_teacher_ids=("candidate1",))
    register = context.collector.register_teacher_citation
    first = register("candidate1", "教师甲", "学院", "", "", "研究方向", "证据原文一")
    second = register("candidate2", "教师乙", "学院", "", "", "研究方向", "证据原文二")
    result = asyncio.run(verifier_node(
        {"messages": [AIMessage(content=f"教师甲的研究信息[{first}]。[{second}]")]},
        SimpleNamespace(context=context),
    ))
    assert [citation["citation_id"] for citation in result["verified_citations"]] == [first]
    assert result["verified_teacher_ids"] == ["candidate1"]
    assert f"[{second}]" not in result["verified_answer"]


def test_same_name_followup_preserves_the_previously_cited_record(monkeypatch):
    earlier = {"teacher_id": "teacher_a", "name": "教师甲", "college": "学院一"}
    other = {"teacher_id": "teacher_b", "name": "教师甲", "college": "学院二"}

    def lookup(**query):
        assert query["exact_name"] is True
        return [row for row in (earlier, other) if row["name"] == query["name"]]

    monkeypatch.setattr(orchestrator.faculty_repo, "search_teachers", lookup)
    monkeypatch.setattr(orchestrator.faculty_repo, "get_teacher", lambda _: earlier)
    context = new_context(previous_teacher_ids=("teacher_a",))
    route = RouteResult(
        intent="academic_advisor", reason="同名教师追问",
        teacher_lookups=[TeacherLookup(name="教师甲")], reuse_previous_teacher=True,
    )
    assert not orchestrator._resolve_teacher_lookups(route, context, "刚才的教师甲具体做什么？", "")
    assert context.lookup_scope == TeacherScope(teacher_ids=("teacher_a",))


def test_missing_named_teacher_short_circuits_only_a_standalone_query(monkeypatch):
    monkeypatch.setattr(orchestrator.faculty_repo, "search_teachers", lambda **_: [])
    context = new_context()
    route = RouteResult(
        intent="academic_advisor", reason="指名查询", teacher_lookups=[TeacherLookup(name="示例教师")],
    )
    assert orchestrator._resolve_teacher_lookups(route, context, "示例教师有公开档案吗？", "")
    route.additional_request = True
    assert not orchestrator._resolve_teacher_lookups(route, context, "示例教师有档案吗？另推荐一位。", "")
    assert context.missing_teacher_names == ("示例教师",)


def test_recommendation_limit_caps_teacher_rows_and_citations_after_validation():
    context = new_context(named_teacher_ids=("named_id",))
    register = context.collector.register_teacher_citation
    named = register("named_id", "点名教师", "学院", "", "", "研究方向", "研究信息融合技术")
    first = register("first_id", "候选教师甲", "学院", "", "", "研究方向", "多源信息融合和目标跟踪")
    duplicate = register("first_id", "候选教师甲", "学院", "", "", "项目", "传感器融合项目")
    second = register("second_id", "候选教师乙", "学院", "", "", "研究方向", "数据融合与目标定位")
    third = register("third_id", "候选教师丙", "学院", "", "", "研究方向", "信息处理与导航")
    _, offered = pack_evidence(context, TeacherIdRedactor(context.answer_teacher_ids), 10000)
    draft = RecommendationDraft(
        named_evidence=[EvidenceSelection(citation_id=named)],
        recommendations=[EvidenceSelection(citation_id=cid) for cid in (named, "c999", first, duplicate, second, third)],
    )
    limit = direct_recommendation_limit("先查点名教师，再推荐两位方向相近的老师")
    assert limit == 2
    answer = render_recommendations(draft, offered, limit, ())
    result = asyncio.run(verifier_node(
        {"messages": [AIMessage(content=answer)]}, SimpleNamespace(context=context),
    ))
    assert result["verified_teacher_ids"] == ["named_id", "first_id", "second_id"]
    assert [c["citation_id"] for c in result["verified_citations"]] == [named, first, second]
    assert "候选教师丙" not in answer
    unnumbered = render_recommendations(draft, offered, None, ())
    assert "候选教师丙" in unnumbered and "本轮只找到" not in unnumbered
    assert "本轮只找到 3 位" in render_recommendations(draft, offered, 4, ())


def test_cross_check_combines_citations_only_for_one_selected_teacher():
    query = "在学院找一位既研究多机器人一致性又研究机械臂控制的老师"
    assert direct_recommendation_limit(query) == 1
    assert direct_recommendation_limit("不要找一位老师") is None
    assert direct_recommendation_limit("找一位同学") is None
    ctx = new_context(question=query, cross_check=True, recommendation_limit=1)
    add = ctx.collector.register_teacher_citation
    a = add("teacher1", "甲老师", "学院", "", "", "研究方向", "多机器人一致性。" * 50)
    b = add("teacher2", "乙老师", "学院", "", "", "项目", "多人协同控制。")
    c = add("teacher1", "甲老师", "学院", "", "", "项目", "机械臂控制。")
    _, offered = pack_evidence(ctx, TeacherIdRedactor(ctx.answer_teacher_ids), 6000)
    draft = RecommendationDraft(recommendations=[EvidenceSelection(citation_id=k) for k in (a, b, c, a)])
    answer = render_recommendations(draft, offered, 1, (), cross_check=True)
    assert answer.count("甲老师") == 1 and "乙老师" not in answer
    assert answer.count(f"[{a}]") == answer.count(f"[{c}]") == 1
    assert f"[{b}]" not in answer
    d = add("teacher1", "甲老师", "学院", "", "", "资料", "研究方向：机械臂控制。")
    _, offered = pack_evidence(ctx, TeacherIdRedactor(ctx.answer_teacher_ids), 6000)
    draft = RecommendationDraft(recommendations=[EvidenceSelection(citation_id=k) for k in (d, c)])
    answer = render_recommendations(draft, offered, 1, (), cross_check=True)
    assert answer.count("机械臂控制") == 1 and f"[{d}]" in answer and f"[{c}]" in answer


def test_empty_recommendation_reviews_high_rank_once(monkeypatch):
    from langchain_core.messages import HumanMessage
    from app.modules.ask.agent import academic_advisor as advisor
    from unittest.mock import AsyncMock

    ctx = new_context(question="推荐一位做智能存储的老师", recommendation_limit=1)
    cid = ctx.collector.register_teacher_citation("test1", "甲老师", "学院", "", "", "方向", "智能存储系统", rank=1)
    model = Mock()
    send = AsyncMock(side_effect=[RecommendationDraft(), RecommendationDraft(
        recommendations=[EvidenceSelection(citation_id=cid)])])
    model.with_structured_output.return_value.ainvoke = send
    monkeypatch.setattr(advisor, "init_chat_model", lambda **kwargs: model)
    monkeypatch.setattr(advisor, "create_agent", Mock())
    monkeypatch.setattr(advisor, "get_stream_writer", lambda: lambda event: None)
    _, answer = advisor.init_academic_advisor()
    result = asyncio.run(answer({"messages": [HumanMessage(content=ctx.question)]}, SimpleNamespace(context=ctx)))
    assert send.await_count == 2 and ctx.recommended_teacher_ids == ["test1"]
    assert f"[{cid}]" in result["messages"][0].text


def test_recommendation_count_follows_route_including_no_new_candidates(monkeypatch):
    for query, fields in [
        ("帮我推荐几位做图像分割的老师", {"recommend_list": True}),
        ("原来说推荐四位老师，现在改成两位", {"recommendation_limit": 2}),
        ("你当时说推荐四位老师，现在比较一下他们", {"recommendation_limit": None}),
        ("举个例子，推荐四位老师是怎么匹配的？", {}),
    ]:
        route = AsyncMock(return_value=RouteResult(intent="academic_advisor", reason="测试", **fields))
        monkeypatch.setattr(orchestrator.intent_router, "route", route)
        ctx = new_context(question=query)
        asyncio.run(orchestrator.route_node({"messages": [HumanMessage(content=query)]}, SimpleNamespace(context=ctx)))
        assert ctx.recommendation_limit == fields.get("recommendation_limit")
        assert ctx.wants_recommendations == bool(fields.get("recommend_list") or fields.get("recommendation_limit"))
        route.assert_awaited_once()
