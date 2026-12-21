"""评测器自身的反例测试，不启动 Docker 或调用模型。"""
import asyncio
import json
from collections import Counter
from math import log2
from types import SimpleNamespace

import pytest

from .compare import compare
from .core import Case, load_cases
from .metrics import ranking, score, sets
from .reports import report
from .run import evaluate


def test_contract():
    cases = load_cases()
    assert Counter(c.module for c in cases) == dict(ask=30, memory=30, team=20, channel=10, project=5, proposal=5)
    assert all("expected_behavior" not in c.input and "gold" not in c.input for c in cases)
    assert sum(c.track == "retrieval_core" for c in cases) == 21


def test_ranking_duplicate_short_and_unjudged():
    assert ranking(["x"], {}, 3) == {}
    assert ranking(["a","a","b"], {"a":1,"b":1}, 2)["anchor_coverage@2"] == 1
    metrics = ranking(["x","a"], {"a":3,"b":1}, 3, complete=True)
    assert metrics["precision@3"] == pytest.approx(1/3)
    assert metrics["recall@3"] == metrics["mrr@3"] == 0.5
    assert metrics["ndcg@3"] == pytest.approx((7/log2(3))/(7+1/log2(3)))
    assert "precision@10" not in ranking(["a"], {"a":3})
    assert not sets([], [], "x")
    assert sets(["bad"], [], "x")["x_f1"] == 0


def test_teacher_alias_does_not_cross_explicit_filter():
    out = dict(ids=["b"], retrieved=True)
    aliases = {"a":"person", "b":"person"}
    for query, hit in [({}, True), ({"filters":{"college":"理学院"}}, False)]:
        case = Case("ask","a",query,{"relevant_teachers":[{"teacher_id":"a","relevance_grade":3}],"evidence":[]},"retrieval_core")
        checks,_ = score(case, out, "offline", aliases)
        assert checks["anchor_hit@10"] is hit


def test_negative_requires_no_substitution_and_no_outage():
    case = next(c for c in load_cases() if c.id == "RAG-28")
    assert score(case, {}, "offline") == ({},{})
    out = dict(status="insufficient_evidence", citations=[], answer_ids=[], incomplete=False, tool_errors=[])
    assert all(score(case, out, "live")[0].values())
    for change in (dict(answer_ids=["other"]), dict(incomplete=True), dict(tool_errors=["timeout"])):
        assert not all(score(case, out | change, "live")[0].values())


def test_forgotten_value_detected_even_when_write_missing():
    case = next(c for c in load_cases() if c.id == "MEMORY-03")
    values = [*case.gold["profile"], "research_topic=医学影像"]
    checks,scores = score(case, dict(profile=values, injected=values, accepted=[]), "live")
    assert not checks["forbidden"] and not checks["accepted"]
    assert scores["stale_injected"] == 1


def test_late_candidate_can_pass_extraction_but_must_not_survive():
    case = next(c for c in load_cases() if c.id == "MEMORY-08")
    out = dict(profile=[], injected=[], accepted=["1:add:research_topic=医学影像", "3:forget:research_topic=医学影像"])
    assert all(score(case, out, "offline")[0].values())
    out["profile"] = ["research_topic=医学影像"]
    assert not score(case, out, "offline")[0]["forbidden"]


def test_proposal_optional_revision_requires_reflection():
    case = next(c for c in load_cases() if c.id == "PROPOSAL-01")
    for stages, valid in [(["generate","reflection","revise","finalize"],True),
                          (["generate","regenerate","reflection","finalize"],True),
                          (["generate","revise","finalize"],False),
                          (["generate","reflection","revise","revise","finalize"],False)]:
        output = case.gold | dict(stages=stages)
        assert score(case, output, "live")[0]["stages"] is valid
        assert not score(case, output, "offline")[0]["stages"]


def test_trace_extracts_only_visible_blocks(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline")
    from .adapters.ask import visible_evidence
    sources = {"c1":{"teacher_id":"a"}, "c2":{"teacher_id":"b"}}
    blocks = ["[c1] 全文信息 [c9] 不可见", {"citation_id":"c2", "text":"推荐证据"}]
    assert visible_evidence(blocks, sources) == [("a","[c1]  全文信息 "),("b","[c2] 推荐证据")]


def test_missing_tool_and_duplicate_roles_fail():
    case = next(c for c in load_cases() if c.id == "TEAM-02")
    checks, _ = score(case, case.gold | dict(initial_roles=[1,1], tool_calls=17), "offline")
    assert not checks["initial_roles"] and not checks["within_budget"]


def test_runner_timeout_no_gold_or_credentials(monkeypatch):
    from .adapters import ask
    seen = []
    async def stall(data, trace, env):
        seen.append(data)
        await asyncio.sleep(1)

    monkeypatch.setattr(ask, "run", stall)
    case = load_cases(["ask"])[0]
    args = SimpleNamespace(timeout=0.01, debug=False, mode="offline", judge=False)
    result = asyncio.run(evaluate(case, SimpleNamespace(live=False), args, 1))
    assert result["status"] == "error" and result["error"] == "TimeoutError"
    assert seen == [case.input]
    assert "reference_answer" not in json.dumps(result)


def test_repeats_and_comparison(tmp_path):
    meta = dict(mode="offline", judge=False, model=None, revision="v1", cases=1, repeat=2, dataset="v1", corpus="v1")
    def write(name, outcomes):
        folder = tmp_path / name
        folder.mkdir()
        rows = [dict(module="ask",track="core",id="a",trial=i,status=s,scores={},checks={},duration_ms=10)
                for i,s in enumerate(outcomes,1)]
        report(folder, meta, rows)
        (folder / "config.json").write_text(json.dumps(meta))
        (folder / "results.jsonl").write_text("\n".join(map(json.dumps,rows)))
        return folder
    a = write("a",["pass","error"])
    b = write("b",["pass","pass"])
    assert json.loads((a/"summary.json").read_text())["ask"]["all_pass"] == 0
    assert "error → pass" in compare(a,b)
    (b / "config.json").write_text(json.dumps(meta | {"mode":"live"}))
    with pytest.raises(ValueError, match="mode"):
        compare(a,b)



def test_directory_hit_can_recover_first_miss_and_comparisons_require_both():
    cases = {c.id:c for c in load_cases(["ask"])}
    for key in ("RAG-03", "RAG-19", "RAG-24"):
        case = cases[key]
        ids = [t["teacher_id"] for t in case.gold["relevant_teachers"]]
        output = dict(retrieved=True, ids=["other"], citations=["c1"], answer_ids=ids[:1],
                      incomplete=False, tool_errors=[], context=[])
        checks, scores = score(case, output, "live")
        assert "anchor_hit@10" not in checks and scores["anchor_hit@10"] == 0
        assert scores["recovered_after_miss"] == 1
        if key == "RAG-03":
            assert all(checks.values())
        else:
            assert not all(checks.values())
            assert all(score(case, output | dict(answer_ids=ids), "live")[0].values())


def test_live_samples_are_runnable_and_separated_from_replay():
    live = load_cases(["team","channel"], live=True)
    assert len(live) == 6
    assert all("drafts" not in c.input for c in live)
    assert not set(c.id for c in live).intersection(c.id for c in load_cases())


@pytest.mark.parametrize("verdict,final,quality", [
    ("timeout","review","judge_error"),
    ("unsupported","fail","fail"),
    ("incorrect","fail","fail"),
    ("no_judge","review","unjudged"),
    ("clarify","pass","pass"),
])
def test_judge_cannot_hide_failures_or_erase_results(monkeypatch, verdict, final, quality):
    from . import judge
    from .adapters import ask

    async def answer(data, trace, env):
        return dict(status="answered", citations=[], answer="请问是哪一个学院的张海军老师？",
                    context=[], judge_context=["内部原始材料"], answer_ids=[], incomplete=False, tool_errors=[])

    async def grade(case, out):
        if verdict == "timeout":
            raise TimeoutError("模拟评审超时")
        scores = dict(judge_meets_rubric=int(verdict != "incorrect"))
        if verdict == "unsupported":
            scores["judge_faithfulness"] = 0
        return scores, {}

    monkeypatch.setattr(ask, "run", answer)
    monkeypatch.setattr(judge, "assess", grade)
    case = next(c for c in load_cases(["ask"]) if c.id == "RAG-25")
    args = SimpleNamespace(timeout=1, debug=False, mode="live", judge=verdict != "no_judge", price=None)
    row = asyncio.run(evaluate(case, SimpleNamespace(live=True), args, 1))
    assert (row["status"], row["quality_status"]) == (final, quality)
    assert row["process_status"] == "pass" and row["checks"]["clarification_candidate"]
    assert "内部原始材料" not in json.dumps(row, ensure_ascii=False)


def test_forbidden_external_source_detected_even_with_matching_teacher():
    case = next(c for c in load_cases(["ask"]) if c.id == "RAG-29")
    teacher = case.gold["relevant_teachers"][0]["teacher_id"]
    out = dict(citations=["c1"], answer_ids=[teacher], tools=["search_teacher_papers"],
               incomplete=False, tool_errors=[], status="answered")
    assert not score(case, out, "live")[0]["directory_only"]


def test_synthetic_context_stress():
    from .context_bench import benchmark
    rows = benchmark()
    assert len(rows) == 18 and all(r["peak"] <= r["limit"] for r in rows)
    for key in ("facts", "documents", "paired"):
        assert sum(r[key] for r in rows if r["policy"] == "current") > sum(
            r[key] for r in rows if r["policy"] == "legacy")



def test_gate_detects_one_regression_despite_net_improvement():
    from .compare import regressions
    before = {("A", 1): dict(status="pass"), ("B", 1): dict(status="fail")}
    after = {("A", 1): dict(status="review"), ("B", 1): dict(status="pass")}
    assert regressions(before, after) == ["A #1 status"]
    assert not regressions(before, before)
