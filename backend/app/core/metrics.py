import asyncio
import ipaddress
import shutil
from contextlib import contextmanager
from time import perf_counter

from fastapi import APIRouter, Request, Response
from langchain_core.callbacks import AsyncCallbackHandler
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from sqlalchemy import func, select

from app.core.config import DATA_ROOT
from app.core.agent_runtime import record
from app.core.model_context import message_tokens
from app.core.logging import get_logger
from app.infra.database import AsyncSessionFactory, engine
from app.modules.attachment.models import Attachment

MODEL_TOKENS = Counter("lzuask_model_tokens_total", "Estimated and provider-reported tokens", ["kind"])
MODEL_ESTIMATE_RATIO = Histogram(
    "lzuask_model_estimate_ratio", "Estimated input divided by provider input",
    buckets=(0.5, 0.75, 0.9, 1, 1.25, 1.5, 2, 3, 5),
)
HTTP_REQUESTS = Counter("lzuask_http_requests_total", "HTTP responses", ["method", "route", "status"])
HTTP_DURATION = Histogram("lzuask_http_duration_seconds", "HTTP response duration", ["method", "route"])
ASK_OUTCOMES = Counter("lzuask_ask_outcomes_total", "Terminated ask streams", ["outcome"])
ASK_DURATION = Histogram("lzuask_ask_duration_seconds", "Ask stream duration", ["outcome"],
                         buckets=(0.5, 1, 2, 5, 10, 20, 40, 90, 300, 600))
ASK_FIRST_TEXT = Histogram("lzuask_ask_first_text_seconds", "Time before first visible ask text",
                           buckets=(0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 40, 90, 300))
ASK_ACTIVE = Gauge("lzuask_ask_active", "Open ask streams")
DB_ACQUIRE = Histogram("lzuask_db_acquire_seconds", "Time to acquire the ask database connection", ["stage"])
DB_CHECKED_OUT = Gauge("lzuask_db_connections_checked_out", "Checked-out SQLAlchemy connections")
DB_CAPACITY = Gauge("lzuask_db_connections_capacity", "Configured max SQLAlchemy pool connections")
ATTACHMENT_JOBS = Gauge("lzuask_attachment_jobs", "Attachment jobs by current phase", ["phase"])
ATTACHMENT_STAGES = Histogram("lzuask_attachment_stage_seconds", "Attachment phase duration", ["phase"],
                              buckets=(0.25, 1, 2, 5, 10, 30, 60, 120, 300, 900))
DEPENDENCY_DURATION = Histogram("lzuask_dependency_duration_seconds", "External dependency call duration",
                                ["dependency", "operation"], buckets=(0.1, 0.5, 1, 2, 5, 10, 30, 60, 300))
DEPENDENCY_ERRORS = Counter("lzuask_dependency_errors_total", "External dependency failures", ["dependency", "operation"])
UPLOAD_DISK_FREE = Gauge("lzuask_upload_disk_free_bytes", "Free space on the upload filesystem")
ATTACHMENT_SAMPLE_OK = Gauge("lzuask_attachment_metrics_sample_ok", "Whether the last attachment gauge refresh succeeded")

_ATTACHMENT_PHASES = ("queued", "parsing", "indexing", "retry_wait", "ready", "failed", "cleaning", "expired", "archived")
logger = get_logger(__name__)


@contextmanager
def measure_dependency(dependency: str, operation: str):
    with DEPENDENCY_DURATION.labels(dependency, operation).time():
        try:
            yield
        except Exception:
            DEPENDENCY_ERRORS.labels(dependency, operation).inc()
            raise


class ModelMetrics(AsyncCallbackHandler):
    def __init__(self):
        self.started = {}

    async def on_chat_model_start(self, serialized, messages, *, run_id, **kwargs):
        estimate = sum(message_tokens(message) for batch in messages for message in batch)
        self.started[run_id] = (perf_counter(), estimate)
        MODEL_TOKENS.labels("estimated_messages").inc(estimate)

    async def on_llm_end(self, response, *, run_id, **kwargs):
        started = self.started.pop(run_id, None)
        if started is None:
            return
        begin, estimate = started
        DEPENDENCY_DURATION.labels("model", "generate").observe(perf_counter() - begin)
        if response is None:
            return
        raw = (response.llm_output or {}).get("token_usage") or {}
        groups = response.generations
        msg = getattr(groups[0][0], "message", None) if groups and groups[0] else None
        usage = getattr(msg, "usage_metadata", None) or {}
        actual = usage.get("input_tokens") or raw.get("prompt_tokens", 0)
        output = usage.get("output_tokens") or raw.get("completion_tokens", 0)
        cached = (usage.get("input_token_details") or {}).get("cache_read", raw.get("prompt_cache_hit_tokens"))
        if actual:
            MODEL_TOKENS.labels("input").inc(actual)
            MODEL_ESTIMATE_RATIO.observe(estimate / actual)
        if output:
            MODEL_TOKENS.labels("output").inc(output)
        if cached is not None:
            MODEL_TOKENS.labels("cached_input").inc(cached)
        record("model_usage", estimated_messages=estimate, input_tokens=actual,
               output_tokens=output, cache_read=cached)

    async def on_llm_error(self, error, *, run_id, **kwargs):
        await self.on_llm_end(None, run_id=run_id)
        DEPENDENCY_ERRORS.labels("model", "generate").inc()


class HTTPMetrics:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] == "/metrics":
            await self.app(scope, receive, send)
            return
        started = perf_counter()
        status = 500

        async def record_response(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, record_response)
        finally:
            route = getattr(scope.get("route"), "path", "unmatched")
            method = scope["method"] if scope["method"] in ("GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS", "HEAD") else "OTHER"
            HTTP_REQUESTS.labels(method, route, str(status)).inc()
            duration = perf_counter() - started
            HTTP_DURATION.labels(method, route).observe(duration)
            logger.info("http_request", method=method, route=route, status=status,
                        request_id=scope.get("state", {}).get("request_id"), duration_ms=round(duration * 1000))


router = APIRouter()


@router.get("/metrics", include_in_schema=False)
async def metrics(request: Request):
    try:
        local = request.client and ipaddress.ip_address(request.client.host).is_loopback
    except ValueError:
        local = False
    if not local:
        return Response(status_code=403)
    from app.core.config import settings

    DB_CHECKED_OUT.set(engine.pool.checkedout())
    DB_CAPACITY.set(settings.db.pool_size + settings.db.max_overflow)
    return Response(await asyncio.to_thread(generate_latest), headers={"Content-Type": CONTENT_TYPE_LATEST})


async def run_attachment_metrics(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            async with asyncio.timeout(2):
                async with AsyncSessionFactory() as session:
                    phase = func.coalesce(Attachment.phase, Attachment.status)
                    rows = (await session.execute(select(phase, func.count()).group_by(phase))).all()
                counts = dict(rows)
                for label in _ATTACHMENT_PHASES:
                    ATTACHMENT_JOBS.labels(label).set(counts.get(label, 0))
                free = await asyncio.to_thread(shutil.disk_usage, DATA_ROOT)
                UPLOAD_DISK_FREE.set(free.free)
                ATTACHMENT_SAMPLE_OK.set(1)
        except Exception:
            ATTACHMENT_SAMPLE_OK.set(0)
        try:
            await asyncio.wait_for(stop.wait(), timeout=15)
        except asyncio.TimeoutError:
            pass
