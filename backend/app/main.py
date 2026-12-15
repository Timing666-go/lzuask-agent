import asyncio
import re
import sys
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import uvicorn
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from structlog.contextvars import bound_contextvars

from app.core.config import settings
from app.core.exceptions import AppError
from app.core.logging import configure_logging, get_logger
from app.core.metrics import HTTPMetrics, router as metrics_router, run_attachment_metrics
from app.core.security import SlidingWindowRateLimiter
from app.infra.checkpointer import close_checkpointer, init_checkpointer
from app.infra.database import (
    AsyncSessionFactory,
    check_database,
    close_database,
    engine,
    ensure_database_exists,
)

from app.infra.schema import ensure_schema
from app.modules.admin.purge import run_account_purge
from app.modules.admin.router import require_admin, router as admin_router
from app.modules.ask.agent.orchestrator import init_lzu_orchestrator
from app.modules.ask.router import router as ask_router
from app.modules.attachment.router import router as attachment_router
from app.modules.attachment.worker import run_attachment_worker
from app.modules.auth.router import router as auth_router
from app.modules.auth.service import AuthService
from app.modules.channel.router import router as channel_router
from app.modules.channel.service import ChannelService
from app.modules.conversation.router import router as conversation_router
from app.modules.image.router import router as image_router
from app.modules.memory.episodes import run_episode_worker
from app.modules.memory.worker import run_memory_worker
from app.modules.conversation.history import stop_summaries
from app.modules.project.router import router as project_router
from app.modules.proposal.generator import ProposalGenerator
from app.modules.proposal.router import router as proposal_router
from app.modules.teacher.router import router as teacher_router
from app.modules.team.router import router as team_router
from app.modules.team.service import TeamAgentService
from app.rag.runtime import open_rag

configure_logging(settings.logging.level)
logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(f"【{settings.app.name}】应用启动中...")

    try:
        # 1. 确保数据库与业务表存在
        await ensure_database_exists()
        await check_database()
        await ensure_schema(engine)

        # 2. 初始化默认管理员账号
        async with AsyncSessionFactory() as session:
            await AuthService(session).ensure_default_admin()

        # 3. 在应用生命周期内装配两条业务链共用的检索资源。
        checkpointer = await init_checkpointer()
        async with open_rag() as rag, httpx.AsyncClient(timeout=9.0) as channel_http:
            app.state.rag = rag
            app.state.agent = init_lzu_orchestrator(checkpointer)
            app.state.stateless_agent = init_lzu_orchestrator(None)
            app.state.team_service = TeamAgentService(retriever=rag.retriever)
            app.state.channel_service = ChannelService(channel_http)
            app.state.proposal_generator = ProposalGenerator(rag.retriever)
            app.state.channel_limiter = SlidingWindowRateLimiter(
                limit=settings.channel.rate_limit, window_seconds=60,
            )
            app.state.ask_limiter = SlidingWindowRateLimiter(
                limit=settings.app.ask_rate_limit,
                window_seconds=settings.app.ask_rate_window_seconds,
            )
            stop = asyncio.Event()
            async with asyncio.TaskGroup() as workers:
                for cloud in (False, True):
                    workers.create_task(run_attachment_worker(stop, rag.attachment_pipeline, cloud=cloud))
                workers.create_task(run_memory_worker(stop))
                workers.create_task(run_episode_worker(stop, rag.episode_index))
                workers.create_task(run_account_purge(stop, checkpointer))
                workers.create_task(run_attachment_metrics(stop))
                try:
                    yield
                finally:
                    stop.set()
                    await stop_summaries()
    finally:
        logger.info("应用关闭中...")
        try:
            await close_database()
        finally:
            await close_checkpointer()


app = FastAPI(
    title=settings.app.name,
    debug=settings.app.debug,
    lifespan=lifespan,
)
app.add_middleware(HTTPMetrics)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.app.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def attach_request_id(request: Request, call_next):
    incoming = request.headers.get("X-Request-ID", "")
    req_id = incoming if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", incoming) else f"req_{uuid4().hex[:16]}"
    request.state.request_id = req_id
    with bound_contextvars(request_id=req_id):
        response = await call_next(request)
    response.headers["X-Request-ID"] = req_id
    return response


@app.exception_handler(AppError)
async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
    headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
    return JSONResponse(
        status_code=exc.status_code,
        headers=headers,
        content={
            "request_id": getattr(request.state, "request_id", ""),
            "error": {"code": exc.code, "message": exc.message},
        },
    )


@app.exception_handler(RequestValidationError)
async def handle_validation_error(
    request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={
            "request_id": getattr(request.state, "request_id", ""),
            "error": {
                "code": "INVALID_ARGUMENT",
                "message": "请求参数格式不正确，请检查后重试。",
            },
        },
    )


@app.exception_handler(Exception)
async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    logger.error("unhandled_request_error", error_type=type(exc).__name__, request_id=getattr(request.state, "request_id", ""))
    return JSONResponse(
        status_code=500,
        content={
            "request_id": getattr(request.state, "request_id", ""),
            "error": {
                "code": "INTERNAL_ERROR",
                "message": "服务器内部错误，请稍后重试。",
            },
        },
    )


@app.get("/healthz", summary="存活探针")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz", summary="就绪探针")
@app.get("/api/v1/admin/readiness", dependencies=[Depends(require_admin)], summary="管理台就绪检测")
async def readyz(request: Request) -> JSONResponse:
    checks: dict[str, str] = {}
    ok = True

    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        checks["postgres"] = "ok"
    except Exception as exc:
        checks["postgres"] = f"error: {exc}"
        ok = False

    try:
        client = request.app.state.rag.teacher_store.aclient
        collection = settings.rag.teacher_collection
        if not await client.has_collection(collection, timeout=2):
            checks["milvus"] = "teacher collection missing"
            ok = False
        elif int((await client.get_collection_stats(collection, timeout=2)).get("row_count", 0)) <= 0:
            checks["milvus"] = "teacher collection empty"
            ok = False
        else:
            checks["milvus"] = "ok"
    except Exception as exc:
        checks["milvus"] = f"error: {exc}"
        ok = False

    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            resp = await client.get(f"{settings.rag.ollama_base_url}/api/tags")
            resp.raise_for_status()
        checks["ollama"] = "ok"
    except Exception as exc:
        checks["ollama"] = f"error: {exc}"
        ok = False

    return JSONResponse(
        status_code=200 if ok else 503,
        content={"status": "ready" if ok else "degraded", "checks": checks},
        headers={"Cache-Control": "no-store"},
    )


app.include_router(auth_router)
app.include_router(teacher_router)
app.include_router(conversation_router)
app.include_router(attachment_router)
app.include_router(image_router)
app.include_router(ask_router)
app.include_router(team_router)
app.include_router(channel_router)
app.include_router(project_router)
app.include_router(proposal_router)
app.include_router(admin_router)
app.include_router(metrics_router)


if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host=settings.app.host,
        port=settings.app.port,
        reload=False,
        loop="asyncio:SelectorEventLoop" if sys.platform == "win32" else "auto",
    )
