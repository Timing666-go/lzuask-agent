"""样本和执行轨迹。适配器只接收 input，判分时才允许使用 gold。"""
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from time import perf_counter

from langchain_core.callbacks import BaseCallbackHandler, UsageMetadataCallbackHandler
from langchain_core.tracers.context import register_configure_hook

ROOT = Path(__file__).resolve().parent
MODULES = ("ask", "memory", "team", "channel", "project", "proposal")


@dataclass(frozen=True)
class Case:
    module: str
    id: str
    input: dict
    gold: dict
    track: str


def read_rows(path):
    rows = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        row = json.loads(line)
        if not row["id"] or row["id"] in rows:
            raise ValueError(f"重复或缺失 ID {path} {row['id']}")
        rows[row["id"]] = row
    return rows


def load_cases(modules=MODULES, *, live=False):
    cases = []
    for module in modules:
        path = ROOT / "datasets" / module
        if module == "ask":
            questions = read_rows(path / "questions.jsonl")
            gold = read_rows(path / "gold.jsonl")
            if questions.keys() != gold.keys():
                raise ValueError("教师请求与标注 ID 未对齐")
            cases.extend(Case(module, key, q["request"], gold[key], q["evaluation_track"])
                         for key, q in questions.items())
        else:
            filename = "live.jsonl" if live and module in ("team", "channel") else "cases.jsonl"
            for key, row in read_rows(path / filename).items():
                if not row["gold"]:
                    raise ValueError(f"{key} 没有判分依据")
                cases.append(Case(module, key, row["input"], row["gold"], row["track"]))
    if len({c.id for c in cases}) != len(cases):
        raise ValueError("跨板块 ID 重复")
    return cases


@dataclass
class Trace:
    # 真实输入证据仅供判分使用，报告不持久化完整的模型输入。
    blocks: list = field(default_factory=list)
    start: float = field(default_factory=perf_counter)
    events: list = field(default_factory=list)
    first_text_ms: float | None = None

    def elapsed(self):
        return round((perf_counter() - self.start) * 1000, 2)

    def log(self, node, **details):
        self.events.append(dict(node=node, ms=self.elapsed(), **details))

    def text(self):
        if self.first_text_ms is None:
            self.first_text_ms = self.elapsed()

    @contextmanager
    def span(self, node, **details):
        start = self.elapsed()
        try:
            yield
        finally:
            self.log(node, duration_ms=round(self.elapsed() - start, 2), **details)


class ModelTrace(UsageMetadataCallbackHandler):
    run_inline = True

    def __init__(self, trace, label):
        super().__init__()
        self.trace, self.label, self.active = trace, label, {}

    def on_chat_model_start(self, serialized, messages, *, run_id, metadata=None, **kwargs):
        node = (metadata or {}).get("langgraph_node")
        self.active[run_id] = (self.trace.elapsed(), node)
        if node == "write_answer" and messages and messages[0]:
            # 引用卡片会截断正文。仅从最终写作调用提取实际送达的证据，避免遗漏全文或引入未注入资料。
            _, marker, tail = messages[0][-1].text.partition("\n\n本轮工具证据（JSON 数组）\n")
            if marker:
                try:
                    self.trace.blocks = json.JSONDecoder().raw_decode(tail)[0]
                except ValueError:
                    self.trace.log("evidence_decode_failed")

    def on_llm_end(self, response, *, run_id, **kwargs):
        super().on_llm_end(response, run_id=run_id, **kwargs)
        message = getattr(response.generations[0][0], "message", None) if response.generations and response.generations[0] else None
        if getattr(message, "tool_calls", None):
            self.trace.log("requested_tools", names=[t["name"] for t in message.tool_calls])
            for call in message.tool_calls:
                if call["name"] == "update_user_profile":
                    fields = ("field", "operation", "scope", "values")
                    edits = call.get("args", {}).get("edits") or []
                    self.trace.log("proposed_edits", edits=[{k: e.get(k) for k in fields}
                                                           for e in edits if isinstance(e, dict)])
        self.finish(run_id, False, getattr(message, "usage_metadata", None) or {})

    def on_llm_error(self, error, *, run_id, **kwargs):
        self.finish(run_id, True, {})

    def finish(self, run_id, failed, usage):
        if run_id in self.active:
            start, parent = self.active.pop(run_id)
            self.trace.log(self.label, parent=parent, duration_ms=round(self.trace.elapsed()-start, 2),
                           failed=failed, tokens={k:usage[k] for k in ("input_tokens","output_tokens") if k in usage})


# 只注册一次；各题以及 Judge 调用通过 ContextVar 隔离，子任务继承当前回调。
_callback = ContextVar("eval_model_trace", default=None)
register_configure_hook(_callback, inheritable=True)


@contextmanager
def model_trace(trace, label="llm"):
    callback = ModelTrace(trace, label)
    token = _callback.set(callback)
    try:
        yield callback
    finally:
        _callback.reset(token)


class GraphTrace(BaseCallbackHandler):
    """记录图节点与实际执行的工具。并发调用按 run_id 计时，不假定完成顺序。"""
    run_inline = True

    def __init__(self, trace):
        self.trace = trace
        self.active = {}

    def on_chain_start(self, serialized, inputs, *, run_id, name=None, metadata=None, **kwargs):
        if name and (metadata or {}).get("langgraph_node") == name:
            self.active[run_id] = (name, self.trace.elapsed(), {})

    def on_tool_start(self, serialized, input_str, *, run_id, inputs=None, **kwargs):
        self.active[run_id] = (serialized["name"], self.trace.elapsed(), {"tool": True, "args": {
                key: value for key, value in (inputs or {}).items() if key != "runtime"
            }})

    def _end(self, result, *, run_id, **kwargs):
        if run_id in self.active:
            name, start, details = self.active.pop(run_id)
            self.trace.log(name, duration_ms=round(self.trace.elapsed() - start, 2),
                           failed=isinstance(result, BaseException), **details)

    on_chain_end = on_chain_error = on_tool_end = on_tool_error = _end
