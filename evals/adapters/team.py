"""复用已维护的模型与检索桩，实际执行组队图，不调用 pytest 测试函数。"""
from types import SimpleNamespace
from unittest.mock import patch

from app.modules.team import workflow
from app.modules.team.schemas import RolePlan, TeamRecommendRequest, TeamRunContext
from tests import test_team_replan as fixtures

from ..core import GraphTrace


class ClarifyModel(fixtures.FakeModel):
    def with_structured_output(self, schema, **kwargs):
        if schema is RolePlan:
            async def ask(messages):
                return {"roles": [], "clarification": "请补充分工方向和研究对象。"}
            return SimpleNamespace(ainvoke=ask)
        return super().with_structured_output(schema, **kwargs)


def draft(item):
    if isinstance(item, int):
        return fixtures._draft(item)
    if item == "timeout":
        return TimeoutError("模拟推理超时")
    if item == "bad":
        return {"choices": [{"evidence_id": 999, "reason": "不存在的编号"}]}
    if item == "all":
        return fixtures._all_ranked
    raise ValueError("未知回放动作")


async def run(data, trace, env):
    if env.live:
        from app.modules.team.service import TeamAgentService
        graph = TeamAgentService(retriever=env.retriever).graph
        request = TeamRecommendRequest(**data, plan_count=1)
        result = await graph.ainvoke({"request": request}, context=TeamRunContext(retriever=env.retriever),
                                     config={"recursion_limit": 36, "callbacks": [GraphTrace(trace)]})
        return measure(data, trace, result)
    store = fixtures.FakeRetriever(fail_replan=data.get("search_error", False))
    for role, names in data.get("pool", {}).items():
        store.teachers[fixtures.ROLES[int(role)-1]["query"]] = names
    model_cls = ClarifyModel if data.get("clarify") else fixtures.FakeModel
    model = model_cls([draft(i) for i in data["drafts"]],
                      review=fixtures.REPLAN if data.get("retry") else fixtures.KEEP,
                      repeat_search=data.get("supplement", False))
    ctx = TeamRunContext(retriever=store)
    request = TeamRecommendRequest(requirement=data.get("requirement", fixtures.REQUIREMENT),
        college=fixtures.COLLEGE, count=data["count"], plan_count=data.get("plans", 1))
    graph = workflow.build_team_graph(model)

    def directory(ids):
        return {i: {"teacher_id": i, "name": i, "college": fixtures.COLLEGE} for i in ids}

    # 单进程串行执行，目录替换严格限制在本次图调用内。
    with patch.object(workflow.faculty_repo, "get_teachers_by_ids", directory), \
         patch.object(workflow.faculty_repo, "search_teachers", return_value=[]):
        result = await graph.ainvoke({"request": request}, context=ctx, config={
            "recursion_limit": 36, "callbacks": [GraphTrace(trace)]})
    trace.log("model_replay", schemas=[s.__name__ for s, _ in model.calls], queries=store.calls)
    return measure(data, trace, result)


def measure(data, trace, result):
    groups = [d.recommendations for d in result.get("drafts", [])]
    first = groups[0] if groups else []
    snapshot = result.get("pre_replan")
    rosters = [sorted(m.teacher_id for m in group) for group in groups]
    # GraphTrace 用 True 标记工具调用。底层重试日志的 tool 是工具名，不能重复计数。
    calls = [e for e in trace.events if e.get("tool") is True]
    return dict(status=result["status"], count=len(first), roster=[m.teacher_id for m in first],
                assignments=[[(m.role_id, m.teacher_id, m.chunk_id) for m in g] for g in groups],
                plans=len(groups), unique=len({tuple(r) for r in rosters}) == len(rosters)
                and all(len(set(r)) == len(r) for r in rosters),
                evidence=all(result["offered_evidence"].get((m.role_id, m.teacher_id, m.chunk_id)) == m.evidence_quote
                             for g in groups for m in g),
                tool_calls=len(calls), repairs=result.get("repair_count", 0),
                planned_count=len(result.get("roles", [])),
                initial_roles=sorted(e["args"]["role_id"] for e in calls[:len(result.get("roles", []))]
                                     if e["node"] == "search_teacher_evidence"),
                replan=bool(snapshot), initial_count=len(snapshot.drafts[0].recommendations) if snapshot else len(first),
                restored=bool(snapshot and result["roles"] == snapshot.roles and result["drafts"] == snapshot.drafts
                              and result["offered_evidence"] == snapshot.offered_evidence
                              and result["candidates"] == snapshot.candidates))
