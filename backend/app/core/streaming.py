import asyncio
import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import suppress
from time import perf_counter
from typing import Any

from anyio import CancelScope

from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.core.metrics import ASK_ACTIVE, ASK_DURATION, ASK_FIRST_TEXT, ASK_OUTCOMES

logger = get_logger(__name__)

SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

EventPayload = dict[str, Any]
EmitEvent = Callable[[str, EventPayload], Awaitable[None]]


async def stream_events(
    run: Callable[[EmitEvent], Awaitable[EventPayload]], request_id: str,
    *, track_ask: bool = False, replay: bool = False,
) -> AsyncGenerator[str, None]:
    """Send progress and text with backpressure, then exactly one terminal event."""
    queue: asyncio.Queue[tuple[str, EventPayload]] = asyncio.Queue(maxsize=64)

    async def emit(event: str, payload: EventPayload) -> None:
        await queue.put((event, payload))

    async def run_request() -> None:
        try:
            result = await run(emit)
        except AppError as exc:
            await emit("error", {
                "code": exc.code, "message": exc.message,
                "status": exc.status_code, "request_id": request_id,
            })
        except Exception:
            logger.exception("SSE request failed", request_id=request_id)
            await emit("error", {
                "code": "INTERNAL_ERROR", "message": "服务暂时不可用，请稍后重试。",
                "status": 500, "request_id": request_id,
            })
        else:
            await emit("done", result)

    worker = asyncio.create_task(run_request())
    started = perf_counter()
    first_text = False
    outcome = "disconnect"
    if track_ask:
        ASK_ACTIVE.inc()
    try:
        while True:
            try:
                event, payload = await asyncio.wait_for(queue.get(), timeout=12)
            except TimeoutError:
                yield ": ping\n\n"
                continue
            if track_ask and not replay and not first_text:
                text = payload.get("text") if event == "delta" else payload.get("answer") if event == "done" else None
                if isinstance(text, str) and text.strip():
                    ASK_FIRST_TEXT.observe(perf_counter() - started)
                    first_text = True
            if event == "done":
                outcome = "replay" if replay else "done"
            elif event == "error":
                outcome = "timeout" if payload.get("code") == "ASK_TIMEOUT" else "error"
            yield f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
            if event in {"done", "error"}:
                break
    finally:
        if track_ask:
            ASK_ACTIVE.dec()
            ASK_DURATION.labels(outcome).observe(perf_counter() - started)
            ASK_OUTCOMES.labels(outcome).inc()
        if not worker.done():
            worker.cancel()
        with CancelScope(shield=True), suppress(asyncio.CancelledError):
            await worker
