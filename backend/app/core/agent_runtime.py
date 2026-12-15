"""请求内观测、模型输入预算和幂等工具参数。线上默认不保存提示词或用户原文。"""
import json
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from langchain_core.messages import BaseMessage
from langchain_core.utils.function_calling import convert_to_openai_tool

from app.core.context_budget import charge_input, node_budget
from app.core.model_context import estimate_text_tokens, message_tokens


_observer: ContextVar[Callable | None] = ContextVar("agent_observer", default=None)


@contextmanager
def observe(callback: Callable) -> Iterator[None]:
    token = _observer.set(callback)
    try:
        yield
    finally:
        _observer.reset(token)


def record(event: str, **fields) -> None:
    if callback := _observer.get():
        callback(event, **fields)


_SKILLS = {
    "teacher-evidence": "ask",
    "team-roles": "team",
    "industry-query": "channel",
    "project-filters": "project",
    "proposal-writing": "proposal",
    "proposal-review": "proposal",
}


@lru_cache(maxsize=len(_SKILLS))
def _instructions(name: str) -> str:
    if name not in _SKILLS:
        raise ValueError("未知科研技能")
    path = Path(__file__).resolve().parents[1] / "skills" / name / "SKILL.md"
    header, sep, body = path.read_text(encoding="utf-8").partition("\n---\n")
    if not sep or f"name: {name}" not in header.splitlines() or not body.strip():
        raise ValueError(f"无效的技能文件 {name}")
    return "\n" + body.strip()


def skill(name: str) -> str:
    # 只允许业务代码指定仓库内的技能。用户输入、上传文件和工具结果都不能决定文件路径。
    body = _instructions(name)
    record("skill", skill=name, module=_SKILLS[name], estimated_tokens=estimate_text_tokens(body))
    return body


@lru_cache(maxsize=48)
def schema_cost(schema) -> int:
    return estimate_text_tokens(json.dumps(convert_to_openai_tool(schema), ensure_ascii=False))


def check_input(stage: str, messages: Sequence[BaseMessage], *, overhead: int = 0):
    used = sum(map(message_tokens, messages)) + overhead
    limit = node_budget(stage, used)
    total = charge_input(stage, used)
    record("input_budget", stage=stage, estimated_tokens=used, limit=limit, overhead=overhead,
           turn_tokens=total, utilization=round(used / max(limit, 1), 3))
    return messages


@dataclass(slots=True)
class ResearchBudget:
    """只限制可选的查证循环。为最终回答、分配及校验保留独立调用额度。"""

    used: int = 0

    def allow(self, module: str, messages: Sequence[BaseMessage], overhead: int) -> bool:
        limit = 88000 if module == "ask" else 128000
        stage = "ask.research" if module == "ask" else "team.review"
        cost = sum(map(message_tokens, messages)) + overhead
        if self.used + cost > limit or cost > node_budget(stage):
            record("loop_stop", module=module, reason="research_budget", used=self.used, next_cost=cost, limit=limit)
            return False
        self.used += cost
        record("research_budget", module=module, used=self.used, limit=limit)
        return True


def tool_key(name: str, args: dict) -> str:
    """只合并业务等价参数，保留 ID 大小写、年份、排序和候选数等有实质影响的差异。"""
    normalized = dict(args)
    for field in ("query", "college", "keyword", "name", "title", "teacher_id"):
        value = normalized.get(field)
        if isinstance(value, str):
            normalized[field] = value.strip()
    if name == "retrieve_teacher_kb" and isinstance(normalized.get("queries"), list) and all(
        isinstance(query, str) for query in normalized["queries"]
    ):
        values = args.get("queries")
        if isinstance(values, list) and all(isinstance(v, str) for v in values):
            normalized["queries"] = list(dict.fromkeys(q.strip()[:240] for q in values if q.strip()))[:4]
        if normalized.get("teacher_ids") is None:
            normalized.pop("teacher_ids", None)
    for tool, field, maximum in (("retrieve_teacher_kb", "top_k", 10), ("search_teachers_sql", "limit", 20)):
        if name == tool and type(normalized.get(field)) is int:
            normalized[field] = min(maximum, max(1, normalized[field]))
    defaults = {
        "retrieve_teacher_kb": {"top_k": 6, "teacher_ids": [], "college": None},
        "search_teachers_sql": {"limit": 10, "college": None, "name": None, "title": None, "keyword": None, "cursor": None},
        "search_teacher_evidence": {"limit": 6, "query": None, "teacher_id": None},
        "search_user_attachments": {"top_k": 5},
        "search_teacher_papers": {"sort_by": "latest", "limit": 8, "year_from": None},
    }
    for field, default in defaults.get(name, {}).items():
        if normalized.get(field) == default:
            normalized.pop(field, None)
    return json.dumps(normalized, sort_keys=True, ensure_ascii=False)
