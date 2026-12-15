"""Bounded retries for idempotent lookups. The caller's timeout always wins."""
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar

import httpx

from app.core.agent_runtime import record
from app.core.exceptions import AppError

T = TypeVar("T")


@dataclass(slots=True)
class Attempts:
    retries: int = 0


def transient(error: Exception) -> bool:
    if isinstance(error, (TimeoutError, httpx.TransportError)):
        return True
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code in {408, 429, 500, 502, 503, 504}
    if isinstance(error, AppError):
        return error.code in {
            "TEACHER_INDEX_UNAVAILABLE", "TEACHER_SEARCH_FAILED", "TEACHER_EVIDENCE_UNAVAILABLE",
            "PAPER_SEARCH_FAILED", "OPENALEX_RATE_LIMITED", "TOOL_TIMEOUT",
        }
    return False


async def retry_read(
    name: str, operation: Callable[[], Awaitable[T]], *, timeout: float,
    attempts: Attempts | None = None, deadline: float | None = None,
) -> T:
    attempts = attempts or Attempts()
    clock = asyncio.get_running_loop().time
    while True:
        remaining = deadline - clock() if deadline is not None else timeout
        if remaining <= 0:
            raise TimeoutError
        try:
            async with asyncio.timeout(min(timeout, remaining)):
                return await operation()
        except (AppError, TimeoutError, httpx.HTTPError) as exc:
            if not transient(exc) or attempts.retries >= 2:
                raise
            delay = 0.5 * 2 ** attempts.retries
            retry_after = getattr(exc, "retry_after", None)
            if isinstance(exc, httpx.HTTPStatusError):
                retry_after = exc.response.headers.get("Retry-After")
            if retry_after is not None:
                try:
                    delay = max(delay, float(retry_after))
                except ValueError:
                    raise exc
            if delay > timeout or (deadline is not None and clock() + delay + 0.25 >= deadline):
                raise
            attempts.retries += 1
            record("tool_retry", tool=name, retry=attempts.retries, delay=delay)
            await asyncio.sleep(delay)
