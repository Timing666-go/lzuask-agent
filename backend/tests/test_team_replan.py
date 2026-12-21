import asyncio
import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import ValidationError

from app.core.exceptions import AppError
from app.modules.conversation.workflow import PlanningContext
from app.modules.team import workflow
from app.modules.team.schemas import EvidenceRanking, GapReview, RolePlan, TeamRecommendRequest, TeamRunContext


COLLEGE = "信息科学与工程学院"
REQUIREMENT = "完成胸片标注质控和验证"
OLD_QUERY = "指定标注软件"
NEW_QUERY = "胸片标注质量评估"
SUPPLEMENT_QUERY = "影像质控 通用证据"
ROLES = [
    {"name": "数据采集", "task": "准备胸片数据", "query": "数据采集"},
    {"name": "统计分析", "task": "分析质量指标", "query": "统计分析"},
    {"name": "数据治理", "task": "管理数据集", "query": "数据治理"},
    {"name": "实验设计", "task": "设计对照实验", "query": "实验设计"},
    {"name": "专用标注软件专家", "task": "使用指定软件进行标注", "query": OLD_QUERY},
    {"name": "结果验证", "task": "核对验证结果", "query": "结果验证"},
]
REPLACEMENT = {
    "role_id": 5,
    "name": "胸片标注质控",
    "task": "建立胸片标注质控流程",
    "query": NEW_QUERY,
    "requirement_quote": "胸片标注质控",
}
REPLAN = {"decision": "replan", "reason": "原需求未指定标注软件，应保留质控任务。", "replacements": [REPLACEMENT]}
KEEP = {"decision": "keep", "reason": "岗位与需求对应，现有证据不足。"}


def _quote(teacher_id):
    return f"测试教师 {teacher_id} 参与了对应任务的资料整理与质控。"


def _draft(count):
    def select(payload):
        first_by_role = {}
        for candidate in payload["candidates"]:
            first_by_role.setdefault(candidate["role_id"], candidate["evidence_id"])
        return {"choices": [
            {"evidence_id": first_by_role[role_id], "reason": "该教师资料有对应任务的原文。"}
            for role_id in range(1, count + 1)
        ]}

    return select


class FakeModel:
    def __init__(self, drafts, review=KEEP, *, repeat_search=False, role_plan=None):
        self.role_plan = role_plan
        self.drafts = iter(drafts)
        self.review = review
        self.repeat_search = repeat_search
        self.calls = []
        self.planning_inputs = []
        self.research_inputs = []

    def with_structured_output(self, schema, **kwargs):
        if isinstance(schema, dict):
            assert schema["function"]["name"] == EvidenceRanking.__name__
            schema = EvidenceRanking

        async def invoke(messages):
            if schema is RolePlan:
                self.planning_inputs.extend(messages)
            payload = json.loads(messages[-1].text.partition("\n\n【本轮文档摘录】")[0])
            self.calls.append((schema, payload))
            if schema is RolePlan:
                return self.role_plan if self.role_plan is not None else {"roles": ROLES[:payload.get("count", 3)]}
            if schema is GapReview:
                return self.review
            assert schema is EvidenceRanking
            draft = next(self.drafts)
            if isinstance(draft, Exception):
                raise draft
            return draft(payload) if callable(draft) else draft

        return SimpleNamespace(ainvoke=invoke)

    def bind_tools(self, tools):
        async def invoke(messages):
            self.research_inputs.append(json.loads(messages[-1].content))
            round_number = len(self.research_inputs)
            if self.repeat_search and round_number in (1, 3):
                return AIMessage(content="", tool_calls=[{
                    "name": "search_teacher_evidence",
                    "args": {"role_id": 5, "query": SUPPLEMENT_QUERY},
                    "id": f"supplement-{round_number}",
                    "type": "tool_call",
                }])
            return AIMessage(content="")

        return SimpleNamespace(ainvoke=invoke)


class FakeRetriever:
    def __init__(self, *, fail_replan=False):
        self.calls = []
        self.fail_replan = fail_replan
        self.teachers = {role["query"]: [f"teacher-{i}"] for i, role in enumerate(ROLES, 1)}
        self.teachers.update({OLD_QUERY: ["old-5"], NEW_QUERY: ["teacher-5"]})

    async def retrieve_teachers(self, *, queries, college, **kwargs):
        assert college == COLLEGE
        query = queries[0]
        self.calls.append(query)
        if self.fail_replan and query == NEW_QUERY:
            raise AppError("TEACHER_SEARCH_FAILED", "模拟教师检索失败", 503)
        chunks = [
            SimpleNamespace(
                teacher_id=teacher_id, parent_id=f"chunk-{teacher_id}", content=_quote(teacher_id),
                section_path=["科研资料"], source_url=f"https://example.test/{teacher_id}",
            )
            for teacher_id in self.teachers.get(query, [])
        ]
        return SimpleNamespace(chunks=chunks, incomplete=False)


@pytest.fixture
def run_team(monkeypatch):
    def get_teachers(ids):
        return {teacher_id: {"teacher_id": teacher_id, "name": teacher_id, "college": COLLEGE} for teacher_id in ids}

    monkeypatch.setattr(workflow.faculty_repo, "get_teachers_by_ids", get_teachers)
    monkeypatch.setattr(workflow.faculty_repo, "search_teachers", lambda **kwargs: [])

    def run(model, retriever=None, *, count=6, plan_count=None, requirement=REQUIREMENT, planning=None):
        events = []

        async def progress(event):
            events.append(event)

        context = TeamRunContext(
            retriever=retriever or FakeRetriever(), on_progress=progress, planning=planning or PlanningContext(),
        )
        limits = {}
        if count is not None:
            limits["count"] = count
        if plan_count is not None:
            limits["plan_count"] = plan_count
        request = TeamRecommendRequest(
            requirement=requirement, college=COLLEGE, existing_teacher_ids=["existing"],
            existing_capabilities="已有成员负责伦理合规", **limits,
        )
        graph = workflow.build_team_graph(model)
        result = asyncio.run(graph.ainvoke(
            {"request": request}, context=context, config={"recursion_limit": 36},
        ))
        return result, context, events

    return run


def test_team_uses_materials_and_history_in_role_planning(run_team):
    model = FakeModel([_draft(1)])
    planning = PlanningContext(
        history=[HumanMessage(content="先为胸片数据项目组队"), AIMessage(content="已规划统计分析岗位")],
        document="附件内容要求补充跨医院数据采集", images=["data:image/png;base64,cGlj"],
    )
    result, _, _ = run_team(model, count=1, planning=planning)
    assert result["status"] == "ok"
    assert "先为胸片数据项目组队" in model.planning_inputs[1].text
    current = model.planning_inputs[-1]
    assert "附件内容要求补充跨医院数据采集" in current.text
    assert current.content[-1]["image_url"]["url"] == planning.images[0]
    assert "附件内容" not in json.dumps(model.research_inputs, ensure_ascii=False)


def test_complete_first_draft_finishes_without_gap_review(run_team):
    model = FakeModel([_draft(6)])
    result, context, _ = run_team(model)

    assert result["status"] == "ok"
    assert len(result["drafts"][0].recommendations) == 6
    assert [schema for schema, _ in model.calls] == [RolePlan, EvidenceRanking]
    assert context.fallback_plan is None


def test_invalid_draft_is_repaired_before_reviewing_gaps(run_team):
    invalid = {"choices": [{"evidence_id": 999, "reason": "错误编号"}]}
    model = FakeModel([invalid, _draft(4)])
    result, _, events = run_team(model)

    assert [schema for schema, _ in model.calls] == [RolePlan, EvidenceRanking, EvidenceRanking, GapReview]
    assert "证据编号 999 不在本轮候选中" in model.calls[2][1]["validation_errors"][0]
    assert result["repair_count"] == 1
    assert [event["kind"] for event in events].count("repairing") == 1
    assert result["status"] == "insufficient"
    assert len(result["drafts"][0].recommendations) == 4


def test_reasonable_vacancies_keep_the_original_plan(run_team):
    model = FakeModel([_draft(4)])
    result, context, _ = run_team(model)

    schema, review_input = model.calls[-1]
    assert schema is GapReview
    assert [gap["role_id"] for gap in review_input["roles"]] == [5, 6]
    assert len(review_input["current_roles"]) == 6
    assert len(review_input["validated_recommendations"]) == 4
    assert review_input["request"]["existing_capabilities"] == "已有成员负责伦理合规"
    assert review_input["request"]["existing_teacher_ids"] == ["existing"]
    assert review_input["roles"][0]["candidates"][0]["teacher_id"] == "old-5"
    assert result["status"] == "insufficient"
    assert result["roles"][4]["query"] == OLD_QUERY
    assert NEW_QUERY not in context.retriever.calls


def test_bad_evidence_choice_still_delivers_four_verified_members(run_team):
    def mixed_choices(payload):
        choices = _draft(4)(payload)["choices"]
        choices[0].update(teacher_id="错误 id", evidence_quote="短")
        choices.insert(1, {"evidence_id": 999, "reason": "不存在的证据"})
        choices.insert(2, {"evidence_id": "无效编号", "reason": "错误字段类型"})
        return {"choices": choices}

    result, _, _ = run_team(FakeModel([mixed_choices]))

    assert result["status"] == "insufficient"
    assert result["repair_count"] == 0
    assert result["errors"] == []
    assert [member.role_id for member in result["drafts"][0].recommendations] == [1, 2, 3, 4]
    assert result["drafts"][0].recommendations[0].teacher_id == "teacher-1"
    assert result["drafts"][0].recommendations[0].evidence_quote == _quote("teacher-1")


def test_assignment_reserves_shared_teacher_for_the_role_with_no_alternate(run_team):
    retriever = FakeRetriever()
    retriever.teachers[ROLES[0]["query"]] = ["teacher-1", "teacher-alt"]
    retriever.teachers[ROLES[1]["query"]] = ["teacher-1"]

    def ranked_choices(payload):
        return {"choices": [
            {"evidence_id": row["evidence_id"], "reason": "该教师承担过相应任务。"}
            for row in payload["candidates"]
        ]}

    result, _, _ = run_team(FakeModel([ranked_choices]), retriever)

    assert result["status"] == "ok"
    assert [member.teacher_id for member in result["drafts"][0].recommendations[:2]] == ["teacher-alt", "teacher-1"]
    assert len({member.teacher_id for member in result["drafts"][0].recommendations}) == 6


def test_replan_uses_new_candidates_and_adopts_the_larger_draft(run_team):
    model = FakeModel([_draft(4), _draft(5)], review=REPLAN, repeat_search=True)
    result, context, events = run_team(model)

    assert result["status"] == "insufficient"
    assert len(result["drafts"][0].recommendations) == 5
    assert [role["role_id"] for role in result["roles"]] == list(range(1, 7))
    assert result["roles"][4]["name"] == REPLACEMENT["name"]
    assert set(result["candidates"][5]) == {"teacher-5"}
    assert set(result["pre_replan"].candidates[5]) == {"old-5"}
    assert result["offered_evidence"][(5, "teacher-5", "chunk-teacher-5")] == _quote("teacher-5")
    assert context.retriever.calls[6:] == [SUPPLEMENT_QUERY, NEW_QUERY, SUPPLEMENT_QUERY]
    assert len(context.tool_keys) == 9
    assert model.research_inputs[2]["attempted"] == []
    assert [schema for schema, _ in model.calls].count(GapReview) == 1
    assert [
        event["roles"][4]["name"] for event in events if event["kind"] == "planned"
    ] == [ROLES[4]["name"], REPLACEMENT["name"]]


@pytest.mark.parametrize(("replanned_teachers", "accepted"), [
    pytest.param(("A", "B", "C", "E", "F"), False, id="replaces-filled-role"),
    pytest.param(("A", "B", "C", "D", "E"), True, id="fills-vacant-role"),
])
def test_replan_preserves_validated_role_assignments(run_team, monkeypatch, replanned_teachers, accepted):
    original_teachers = ("A", "B", "C", "D")
    retriever = FakeRetriever()
    for role, teacher in zip(ROLES[:4], original_teachers, strict=True):
        retriever.teachers[role["query"]] = [teacher]
    retriever.teachers[ROLES[3]["query"]].append("E")
    retriever.teachers[NEW_QUERY] = ["E", "F"]

    def revised_draft(payload):
        evidence_by_assignment = {
            (row["role_id"], row["name"]): row["evidence_id"] for row in payload["candidates"]
        }
        return {"choices": [
            {"evidence_id": evidence_by_assignment[role_id, teacher], "reason": "有对应岗位的原文证据。"}
            for role_id, teacher in enumerate(replanned_teachers, 1)
        ]}

    replan_validations = []
    validate_drafts = workflow._validate_drafts

    def record_validation(state):
        outcome = validate_drafts(state)
        if state.get("pre_replan"):
            replan_validations.append(outcome)
        return outcome

    monkeypatch.setattr(workflow, "_validate_drafts", record_validation)
    model = FakeModel([_draft(4), revised_draft], review=REPLAN)
    result, _, _ = run_team(model, retriever, plan_count=1)

    [(validated_drafts, validation_errors)] = replan_validations
    assert validation_errors == []
    assert [(member.role_id, member.teacher_id) for member in validated_drafts[0].recommendations] == list(
        enumerate(replanned_teachers, 1),
    )
    snapshot = result["pre_replan"]
    assert tuple(member.teacher_id for member in snapshot.drafts[0].recommendations) == original_teachers
    assert result["status"] == "insufficient"
    if accepted:
        assert result["drafts"] == validated_drafts
        assert result["roles"][4]["name"] == REPLACEMENT["name"]
        assert result["offered_evidence"][(5, "E", "chunk-E")] == _quote("E")
    else:
        assert result["drafts"] == snapshot.drafts
        assert result["roles"] == snapshot.roles
        assert result["offered_evidence"] == snapshot.offered_evidence


@pytest.mark.parametrize("failure", ["no_improvement", "invalid_drafts", "search", "model_timeout"])
def test_unsuccessful_replan_restores_roles_draft_and_evidence(run_team, failure):
    drafts = [_draft(4)]
    if failure == "no_improvement":
        drafts.append(_draft(4))
    elif failure == "invalid_drafts":
        drafts.extend([{"choices": None}] * 3)
    elif failure == "model_timeout":
        drafts.append(TimeoutError("模拟模型超时"))
    model = FakeModel(drafts, review=REPLAN)
    result, context, events = run_team(model, FakeRetriever(fail_replan=failure == "search"))

    snapshot = result["pre_replan"]
    assert result["status"] == "insufficient"
    assert result["roles"] == snapshot.roles
    assert result["drafts"] == snapshot.drafts
    assert result["offered_evidence"] == snapshot.offered_evidence
    assert result["candidates"] == snapshot.candidates
    assert result["errors"] == []
    assert context.incomplete == snapshot.incomplete
    assert [schema for schema, _ in model.calls].count(GapReview) == 1
    assert [
        event["roles"][4]["name"] for event in events if event["kind"] == "planned"
    ] == [ROLES[4]["name"], REPLACEMENT["name"], ROLES[4]["name"]]


@pytest.mark.parametrize("review", [
    {"decision": "replan", "reason": "缺失替换列表"},
    {**REPLAN, "replacements": [{**REPLACEMENT, "role_id": 1}]},
    {**REPLAN, "replacements": [{**REPLACEMENT, "requirement_quote": "未出现在需求中"}]},
])
def test_invalid_gap_review_preserves_the_validated_draft(run_team, review):
    result, context, _ = run_team(FakeModel([_draft(4)], review=review))

    assert result["status"] == "insufficient"
    assert len(result["drafts"][0].recommendations) == 4
    assert "pre_replan" not in result
    assert NEW_QUERY not in context.retriever.calls


@pytest.mark.parametrize(("requirement", "count"), [
    ("比较 4 种存储技术，生成 5 套研究方案", 3),
    ("研究智能存储，推荐 4 位老师", 4),
    ("我要五位老师分工", 5),
    ("找四位擅长分布式存储的老师", 4),
    ("智能存储，4 人", 4),
    ("需要五名教师参与分工", 5),
    ("组 6 人团队，已有 4 位，再补两位老师", 2),
    ("已有五位老师，负责系统架构", 3),
    ("已有团队，不用再补四位老师", 3),
    ("不需要 4 位老师，找两位即可", 2),
    ("每套方案人数为 4", 4),
    ("已有两人，还差一位老师", 1),
    ("已有两人，还缺一位老师", 1),
    ("凑齐十人，已经有九人了", 1),
    ("总共五人，已有三人", 2),
])
def test_team_uses_structured_count_in_the_same_planning_call(run_team, requirement, count):
    plan = {"roles": ROLES[:count]}
    if count != 3:
        plan.update(requested_count=count, count_quote=requirement)
    model = FakeModel([_draft(count)], role_plan=plan)
    result, ctx, _ = run_team(model, count=None, requirement=requirement)
    assert "count" not in model.calls[0][1]
    assert result["request"].count == len(ctx.retriever.calls) == count
    assert result["request"].plan_count == 3
    assert [schema for schema, _ in model.calls] == [RolePlan, EvidenceRanking]


def test_explicit_count_overrides_model(run_team):
    model = FakeModel([_draft(2)], role_plan={"roles": ROLES[:2], "requested_count": 4, "count_quote": "四位"})
    result, _, _ = run_team(model, count=2, requirement="推荐四位老师")
    assert model.calls[0][1]["count"] == result["request"].count == 2


@pytest.mark.parametrize("count,quote", [(1, "附件提到一位"), (2, "还差一位"), (True, "还差一位")])
def test_invalid_planned_count_cannot_start_search(run_team, count, quote):
    model = FakeModel([], role_plan={"roles": ROLES[:1], "requested_count": count, "count_quote": quote})
    retriever = FakeRetriever()
    with pytest.raises(AppError) as exc:
        run_team(model, retriever, count=None, requirement="已有两人，还差一位老师")
    assert exc.value.code == "INVALID_TEAM_PLAN"
    assert not retriever.calls


def test_out_of_range_inferred_count_clarifies_before_search(run_team):
    model = FakeModel([], role_plan={"roles": [], "requested_count": 8, "count_quote": "推荐八位老师"})
    result, ctx, _ = run_team(model, count=None, requirement="推荐八位老师")
    assert result["status"] == "clarify" and not ctx.retriever.calls


def test_explicit_request_count_and_plan_limit():
    assert TeamRecommendRequest(requirement="推荐四位老师", count=2, plan_count=1).count == 2
    with pytest.raises(ValidationError):
        TeamRecommendRequest(requirement="智能存储", plan_count=6)
    with pytest.raises(ValidationError):
        TeamRecommendRequest(requirement="智能存储", count=8)


def _all_ranked(payload):
    return {"choices": [
        {"evidence_id": candidate["evidence_id"], "reason": "有相应岗位证据。"}
        for candidate in payload["candidates"]
    ]}


def test_single_role_can_return_five_distinct_plans_from_one_search(run_team):
    retriever = FakeRetriever()
    retriever.teachers[ROLES[0]["query"]] = [f"teacher-{i}" for i in range(1, 7)]
    model = FakeModel([_all_ranked], role_plan={
        "requested_count": 1, "count_quote": "推荐一位老师", "roles": ROLES[:1],
    })
    result, context, _ = run_team(
        model, retriever, count=None, plan_count=5, requirement="研究智能存储，请推荐一位老师",
    )

    assert result["request"].count == 1
    assert result["status"] == "ok"
    assert [draft.recommendations[0].teacher_id for draft in result["drafts"]] == [
        f"teacher-{i}" for i in range(1, 6)
    ]
    assert context.retriever.calls == [ROLES[0]["query"]]
    assert [schema for schema, _ in model.calls] == [RolePlan, EvidenceRanking]


def test_default_returns_three_lists_that_may_share_teachers(run_team):
    retriever = FakeRetriever()
    retriever.teachers[ROLES[0]["query"]] = ["teacher-1", "teacher-2"]
    retriever.teachers[ROLES[1]["query"]] = ["teacher-1", "teacher-2", "teacher-4", "teacher-5"]
    result, _, _ = run_team(FakeModel([_all_ranked]), retriever, count=None)

    rosters = [frozenset(m.teacher_id for m in draft.recommendations) for draft in result["drafts"]]
    assert result["request"].count == 3
    assert len(rosters) == len(set(rosters)) == 3
    assert all(len(roster) == 3 and "teacher-3" in roster for roster in rosters)


def test_swapped_roles_with_same_roster_count_as_one_plan(run_team):
    retriever = FakeRetriever()
    retriever.teachers[ROLES[0]["query"]] = ["teacher-1", "teacher-2"]
    retriever.teachers[ROLES[1]["query"]] = ["teacher-1", "teacher-2"]
    result, _, _ = run_team(FakeModel([_all_ranked]), retriever, count=2, plan_count=5)

    assert result["status"] == "ok"
    assert len(result["drafts"]) == 1
    assert {m.teacher_id for m in result["drafts"][0].recommendations} == {"teacher-1", "teacher-2"}


def test_vague_request_stops_before_search(run_team):
    class VagueModel(FakeModel):
        def with_structured_output(self, schema, **kwargs):
            if schema is RolePlan:
                async def ask(messages):
                    return {"roles": [], "clarification": "想研究什么对象，具体缺哪些分工？"}
                return SimpleNamespace(ainvoke=ask)
            return super().with_structured_output(schema, **kwargs)

    retriever = FakeRetriever()
    result, _, _ = run_team(VagueModel([]), retriever, requirement="帮我组个团队")
    assert result["status"] == "clarify" and result["clarification"] and not retriever.calls



@pytest.mark.parametrize("enough", [True, False])
def test_stop_supplement_loop_and_still_validate(run_team, enough):
    from app.core.agent_runtime import observe

    class PersistentModel(FakeModel):
        def bind_tools(self, tools):
            async def invoke(messages):
                self.research_inputs.append(messages)
                n = len(self.research_inputs)
                return AIMessage("", tool_calls=[dict(
                    name="search_teacher_evidence", id=f"extra-{n}",
                    args={"role_id": 1, "query": f"新检索词{n}"},
                )])
            return SimpleNamespace(ainvoke=invoke)

    store = FakeRetriever()
    if enough:
        store.teachers[ROLES[1]["query"]].append("backup")
        store.teachers.update({"新检索词1": ["p1"], "新检索词2": ["p2"]})
    model = PersistentModel([_draft(2)])
    stops = []
    with observe(lambda node, **data: stops.append(data["reason"]) if node == "loop_stop" else None):
        result, ctx, _ = run_team(model, store, count=2, plan_count=1)
    assert result["status"] == "ok" and len(result["drafts"][0].recommendations) == 2
    assert stops == ["candidate_pool" if enough else "no_new_evidence"]
    assert len(model.research_inputs) == 2 and len(ctx.tool_keys) == 4


def test_optional_research_budget_is_read_after_planning(run_team, monkeypatch):
    model = FakeModel([_draft(6)])
    real_budget = workflow.node_budget

    def remaining(stage):
        if stage == "team.review" and model.planning_inputs:
            return 0
        return real_budget(stage)

    monkeypatch.setattr(workflow, "node_budget", remaining)
    result, _, _ = run_team(model)
    assert result["status"] == "ok" and not model.research_inputs
