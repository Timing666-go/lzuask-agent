"""仓库根目录执行 backend\\.venv\\Scripts\\python -m evals.run。"""
import argparse
import asyncio
import hashlib
import importlib
import json
import os
import subprocess
import sys
import traceback
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4


from .core import MODULES, ROOT, Trace, load_cases, model_trace
from .metrics import score
from .reports import report

sys.path.insert(0, str(ROOT.parent / "backend"))


@asynccontextmanager
async def resources(modules, live, lexical):
    from app.core.config import settings
    env = SimpleNamespace(live=live, model=settings.llm.chat_model if live else None, corpus=None)
    async with AsyncExitStack() as stack:
        if {"memory", "project", "proposal"} & modules:
            from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
            from app.infra.schema import ensure_schema
            from test_project import isolated_database
            # 只向本次 docker run 返回的随机端口写入，不读取开发库连接配置。
            db = stack.enter_context(isolated_database())
            engine = create_async_engine(db["LZU_TEST_DATABASE_URL"])
            stack.push_async_callback(engine.dispose)
            await ensure_schema(engine)
            env.sessions = async_sessionmaker(engine, expire_on_commit=False)
        if "ask" in modules or (live and "team" in modules):
            from app.modules.team.tools import teacher_identity
            from app.infra.faculty_db import faculty_repo
            env.identities = {t["teacher_id"]: teacher_identity(t) for t in faculty_repo.list_all_teachers()}
            if live:
                from app.modules.ask.agent.orchestrator import init_lzu_orchestrator
                from app.rag.retriever import HybridRRFRetriever
                from app.rag.runtime import open_vector_store
                from app.infra.database import engine as read_engine
                stack.push_async_callback(read_engine.dispose)
                teachers = await stack.enter_async_context(open_vector_store(settings.rag.teacher_collection))
                env.graph = init_lzu_orchestrator(None)
                env.retriever = HybridRRFRetriever(teachers, None)
                env.corpus = settings.rag.teacher_collection
            else:
                from .adapters.ask import LexicalIndex
                env.index = LexicalIndex(lexical)
                stack.callback(env.index.db.close)
                env.corpus = env.index.version
        yield env


async def accounts(env):
    from app.modules.auth.models import User
    async with env.sessions.begin() as session:
        for uid in (env.user, env.other):
            session.add(User(user_id=uid, username=uid, display_name="评测账号", password_hash="unused"))


def usage_counts(callback):
    return {key: sum(detail.get(key, 0) for detail in callback.usage_metadata.values())
            for key in ("input_tokens", "output_tokens")} if callback.usage_metadata else {}


async def evaluate(case, env, args, trial):
    env.user, env.other = uuid4().hex, uuid4().hex
    result = dict(id=case.id, module=case.module, track=case.track, trial=trial, scores={}, checks={})
    trace = Trace()
    usage = judge_usage = None
    try:
        adapter = importlib.import_module(f".adapters.{case.module}", package=__package__)
        if case.module in ("memory", "project", "proposal"):
            await accounts(env)
        trace = Trace()
        from app.core.agent_runtime import observe
        with model_trace(trace) as usage, observe(trace.log):
            async with asyncio.timeout(args.timeout):
                out = await adapter.run(case.input, trace, env)
        result.update(duration_ms=trace.elapsed(), first_text_ms=trace.first_text_ms)
        checks, scores = score(case, out, args.mode, getattr(env, "identities", None))
        result.update(checks=checks, scores=scores, output={k:v for k,v in out.items() if k not in {"context", "judge_context"}})
        if "context" in out:
            trace.log("evidence", ids=[key for key, _ in out["context"]])
        process = ("pass" if all(checks.values()) else "fail") if checks else "unscored"
        result.update(status=process, process_status=process, quality_status="not_applicable")
        if env.live and case.module in {"ask", "proposal"} and out.get("answer"):
            # 失败的流程不能被 Judge 翻成通过。模型评审故障也不能覆盖已完成的业务轨迹。
            quality = "unjudged"
            if args.judge:
                from .judge import assess
                try:
                    with model_trace(trace, "judge_llm") as judge_usage, trace.span("judge"):
                        async with asyncio.timeout(args.timeout):
                            judge_scores, result["review"] = await assess(case, out)
                    scores.update(judge_scores)
                    quality = "pass" if judge_scores["judge_meets_rubric"] and (
                        judge_scores.get("judge_faithfulness", 1) == 1) else "fail"
                    if (quality == "pass" and case.module == "ask" and out.get("answer_ids")
                            and case.track != "negative_rag" and "judge_faithfulness" not in judge_scores):
                        quality = "unjudged"
                except Exception as exc:
                    result["judge_error"] = type(exc).__name__
                    quality = "judge_error"
                    if args.debug:
                        traceback.print_exc()
            result["quality_status"] = quality
            if process == "pass":
                result["status"] = "review" if quality in ("unjudged", "judge_error") else quality
    except Exception as exc:
        # 不把模型错误正文、认证信息或 SQL 参数写进报告。错误样本保留在分母中。
        frames = traceback.extract_tb(exc.__traceback__)
        result.update(status="error", error=type(exc).__name__, code=getattr(exc, "code", None),
                      frames=[f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in frames[-6:]])
        if args.debug:
            traceback.print_exc()
    result.setdefault("duration_ms", trace.elapsed())
    budgets = [e for e in trace.events if e["node"] == "input_budget"]
    if budgets:
        result["scores"]["total_estimated_input"] = sum(e["estimated_tokens"] for e in budgets)
        result["scores"]["peak_estimated_input"] = max(e["estimated_tokens"] for e in budgets)
        result["scores"]["over_budget_steps"] = sum(e["estimated_tokens"] > e["limit"] for e in budgets)
    research = [e for e in trace.events if e["node"] == "research_budget"]
    if research:
        result["scores"]["research_steps"] = len(research)
        result["scores"]["research_input"] = research[-1]["used"]
    if env.live:
        measured = [e["tokens"]["input_tokens"] for e in trace.events
                    if e["node"] == "llm" and "input_tokens" in e["tokens"]]
        if measured:
            result["scores"]["peak_input"] = max(measured)
        result["scores"]["tool_skips"] = sum(e["node"] == "tool_skip" for e in trace.events)
        result["scores"]["model_calls"] = sum(e["node"] == "llm" for e in trace.events)
        for key, callback in (("usage", usage), ("judge_usage", judge_usage)):
            if callback is None:
                continue
            result[key] = usage_counts(callback)
            if result[key] and args.price:
                result[key]["estimated_cny"] = sum(result[key][k] * p for k,p in
                    zip(("input_tokens", "output_tokens"), args.price)) / 1_000_000
    result["trace"] = trace.events
    return result


def revision():
    git = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT.parent, capture_output=True, text=True)
    return git.stdout.strip() or "unknown"


async def run(args, cases):
    modules = {case.module for case in cases}
    args.out.mkdir(parents=True, exist_ok=False)
    rows = []
    async with resources(modules, args.mode == "live", args.lexical) as env:
        dataset = json.dumps([vars(c) for c in cases], ensure_ascii=False, sort_keys=True).encode()
        source_hash = hashlib.sha256()
        for root in (ROOT, ROOT.parent / "backend" / "app", ROOT.parent / "backend" / "tests"):
            for file in sorted([*root.rglob("*.py"), *root.rglob("SKILL.md")]):
                source_hash.update(file.relative_to(ROOT.parent).as_posix().encode() + file.read_bytes())
        meta = dict(mode=args.mode, code=source_hash.hexdigest(), lexical=args.lexical if not env.live else None, repeat=args.repeat, price=args.price, judge=args.judge, model=env.model, revision=revision(),
                    corpus=env.corpus, dataset=hashlib.sha256(dataset).hexdigest(), timeout=args.timeout,
                    started=datetime.now(timezone.utc).isoformat(), cases=len(cases))
        (args.out / "config.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        with (args.out / "results.jsonl").open("w", encoding="utf-8") as stream:
            for case in cases:
                for trial in range(1, args.repeat+1):
                    row = await evaluate(case, env, args, trial)
                    stream.write(json.dumps(row, ensure_ascii=False) + "\n")
                    stream.flush()
                    rows.append(row)
                    if row["status"] in {"fail", "error"}:
                        print(case.id, row["status"], row.get("error") or
                              [k for k,v in row["checks"].items() if not v] or row.get("quality_status"), flush=True)
    report(args.out, meta, rows)
    print("评测结果", args.out / "report.md")
    return 2 if any(r["status"] == "error" or r.get("judge_error") for r in rows) else int(
        args.strict and any(r["status"] != "pass" for r in rows))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lexical", choices=("full", "profile"), default="full",
                        help="离线 BM25 可选择完整教师档案或仅姓名、学院与研究方向")
    parser.add_argument("--module", nargs="+", choices=MODULES, default=MODULES)
    parser.add_argument("--ids", nargs="+")
    parser.add_argument("--mode", choices=("offline", "live"), default="offline")
    parser.add_argument("--judge", action="store_true", help="live 问答或文稿追加独立模型判分")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--price", nargs=2, type=float, metavar=("INPUT", "OUTPUT"), help="每百万 Token 的人民币单价")
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument("--strict", action="store_true", help="失败或未判分时退出码 1")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--out", type=Path, default=ROOT.parent / ".scratch" / "evals" /
                        datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    args = parser.parse_args()
    if args.price and any(p < 0 for p in args.price):
        parser.error("单价不可为负")
    if args.repeat < 1 or args.timeout <= 0 or args.out.exists():
        parser.error("请使用正数重复次数、正超时和未使用的输出目录")
    cases = load_cases(args.module, live=args.mode == "live")
    if args.ids:
        cases = [c for c in cases if c.id in args.ids]
        if len(cases) != len(set(args.ids)):
            parser.error("样本编号不存在或不属于选中的模块")
    if args.mode == "live":
        if args.lexical != "full":
            parser.error("--lexical 仅支持 offline")
        unsupported = [c for c in cases if c.module == "proposal" and c.track not in (
            "confirmed", "human_edit", "stale_token")]
        if args.ids and unsupported:
            parser.error("拟方案故障注入仅支持 offline，可选 PROPOSAL-01/02/04")
        cases = [c for c in cases if c not in unsupported]
    else:
        if args.judge:
            parser.error("模型评审需要 --mode live")
        os.environ.update(DEEPSEEK_API_KEY="offline", BOCHA_API_KEY="", QCC_API_KEY="", OPENALEX_API_KEY="")
    os.environ.update(LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false", LANGCHAIN_TRACING="false")
    return asyncio.run(run(args, cases))


if __name__ == "__main__":
    sys.exit(main())
