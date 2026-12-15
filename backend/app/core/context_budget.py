"""Per-request input accounting. Child LangGraph tasks share one request ledger."""
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps

from app.core.config import settings
from app.core.exceptions import AppError


@dataclass(frozen=True, slots=True)
class Window:
    normal: int
    maximum: int
    output: int


# Each stage owns its own input allowance. Long documents can use a larger tier.
_WINDOWS = {
    "ask.route": Window(4000, 8000, 512),
    "ask.chat": Window(8000, 16000, 2048),
    "ask.research": Window(16000, 32000, 1024),
    "ask.condense": Window(16000, 32000, 4096),
    "ask.answer": Window(32000, 64000, 4096),
    "ask.recommend": Window(32000, 64000, 4096),
    "history.summary": Window(16000, 32000, 4096),
    "memory.extract": Window(8000, 16000, 4096),
    "memory.review": Window(8000, 16000, 4096),
    "team.plan": Window(16000, 32000, 8192),
    "team.review": Window(32000, 64000, 8192),
    "team.gaps": Window(32000, 64000, 8192),
    "team.draft": Window(64000, 128000, 8192),
    "channel.plan": Window(8000, 16000, 4096),
    "channel.collect": Window(32000, 64000, 4096),
    "teacher.document": Window(64000, 256000, 8192),
    "project.plan": Window(16000, 32000, 512),
    "proposal.WritingPlan": Window(128000, 512000, 8192),
    "proposal.ProposalContent": Window(32000, 128000, 8192),
    "proposal.Review": Window(32000, 128000, 8192),
    "proposal.Revisions": Window(32000, 128000, 8192),
}
_TURN_LIMITS = {
    "history": 32000, "ask": 128000, "team": 384000, "channel": 256000,
    "teacher": 512000, "project": 512000, "proposal": 1_000_000,
}


@dataclass(slots=True)
class TurnBudget:
    module: str
    used: int = 0

    def remaining(self, stage: str) -> int:
        # Keep the final call possible even when a research loop is very expensive.
        reserve = {
            "ask.research": 32000, "ask.condense": 32000,
            "team.review": 64000, "team.gaps": 64000,
        }.get(stage, 0)
        return max(0, _TURN_LIMITS[self.module] - self.used - reserve)


_current: ContextVar[TurnBudget | None] = ContextVar("turn_budget", default=None)


def budgeted(module: str):
    def decorate(fn):
        @wraps(fn)
        async def run(*args, **kwargs):
            token = _current.set(TurnBudget(module))
            try:
                return await fn(*args, **kwargs)
            finally:
                _current.reset(token)
        return run
    return decorate


def node_budget(stage: str, demand: int | None = None) -> int:
    app = settings.app
    window = _WINDOWS.get(stage, Window(app.input_token_budget, app.input_token_budget, 4096))
    # An explicit smaller deployment budget remains binding for large tasks too.
    cap = window.maximum
    if cap <= 64000 or app.input_token_budget < 64000 or stage not in _WINDOWS:
        cap = min(cap, app.input_token_budget)
    if demand is not None and demand <= window.normal * 0.9:
        cap = min(cap, window.normal)
    cap = min(cap, app.context_window - window.output - min(68000, app.context_window // 10))
    turn = _current.get()
    if turn is not None:
        cap = min(cap, turn.remaining(stage))
    return max(0, cap)


def charge_input(stage: str, tokens: int) -> int:
    if tokens > node_budget(stage):
        raise AppError("CONTEXT_LIMIT", "当前步骤的必要材料超出输入预算，请缩短需求或减少材料。", 400)
    turn = _current.get()
    if turn is None:
        return tokens
    turn.used += tokens
    return turn.used
