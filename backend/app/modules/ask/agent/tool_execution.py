"""One result per logical tool call. ReAct receives only safe, bounded observations."""
import asyncio
import json

import httpx
from langchain_core.messages import ToolMessage
from langchain_core.tools import ToolException
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.core.agent_runtime import record, tool_key
from app.core.config import settings
from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.core.model_context import compact_receipt, estimate_text_tokens
from app.core.tool_retry import Attempts, retry_read, transient
from app.modules.ask.agent.schemas import LzuAgentContext

logger = get_logger(__name__)
_ACTIONS = {
    "search_teachers_sql": "核对学院、姓名和职称。游标失效请从第一页重查。",
    "read_evidence": "使用本轮查证笔记中列出的证据编号。",
    "get_teacher_detail": "先按姓名查询校内目录，再用已核验的教师编号。",
    "retrieve_teacher_kb": "核对用户限定范围，尝试更精确的查询词或校内教师目录。",
    "search_teacher_papers": "可改查已核验教师档案中的论文成果，注明外部论文查询受限。",
    "search_user_attachments": "仅使用本轮已授权的附件资料。",
}


def _failure(name: str, error: AppError, attempts: Attempts, repair: bool) -> ToolMessage:
    data = {
        "status": "error", "tool_name": name, "error_code": error.code, "message": error.message,
        "retry_count": attempts.retries, "retryable": False, "repairable": repair,
        "suggested_action": (
            "停止对该对象的查询，遵守用户限定范围。" if error.code == "TOOL_SCOPE_DENIED"
            else _ACTIONS.get(name, "依据已有材料回答。") if repair else "停止该工具，使用已有依据。"
        ),
    }
    content = compact_receipt(json.dumps(data, ensure_ascii=False), 200)
    return ToolMessage(content=content, name=name, status="error", tool_call_id="")


async def _execute(ctx: LzuAgentContext, request, handler) -> ToolMessage:
    name = request.tool_call["name"]
    attempts = Attempts()
    try:
        result = await retry_read(
            name, lambda: handler(request), attempts=attempts,
            timeout=settings.rag.query_timeout_seconds + 3, deadline=ctx.research_deadline,
        )
        if result.status == "error":
            # ToolNode may convert schema errors to text containing raw arguments.
            raise ValueError("工具参数与字段定义不匹配，请核对必填项与类型。")
        if result.text.lstrip().startswith("{"):
            try:
                receipt = json.loads(result.text)
            except json.JSONDecodeError:
                receipt = {}
            if isinstance(receipt, dict) and receipt.get("status") == "forbidden":
                # A scope rejection applies to this target, not the entire provider.
                ctx.collector.record_outcome(name, "forbidden", "请求超出本轮教师范围，已拒绝。")
                return _failure(name, AppError("TOOL_SCOPE_DENIED", "仅可使用本轮指定范围内的资料。", 403),
                                attempts, False)
    except (ValueError, ValidationError, ToolException) as exc:
        reason = "工具参数与字段定义不匹配，请核对必填项与类型。"
        if type(exc) is ValueError and str(exc).startswith(("分页游标", "学院名称", "工具查询")):
            reason = str(exc)
        error = AppError("INVALID_TOOL_ARGUMENT", reason, 400)
    except AppError as exc:
        if exc.status_code in (401, 403) or exc.code == "OPENALEX_AUTH_FAILED":
            ctx.disabled_tools.add(name)
            error = AppError(exc.code, "当前数据源未获授权，无法查询。", exc.status_code)
        else:
            error = exc
    except TimeoutError:
        error = AppError("TOOL_TIMEOUT", "查证工具超时。", 504)
    except (httpx.HTTPError, SQLAlchemyError, OSError) as exc:
        logger.warning("tool_dependency_failed", tool=name, error_type=type(exc).__name__)
        error = AppError("TOOL_UNAVAILABLE", "查证数据源暂时不可用。", 503)
    else:
        content = compact_receipt(result.text, 1200, ctx.question, chars=2200)
        short = result.model_copy(update={"name": name, "content": content, "artifact": None})
        ctx.tool_results.append(short)
        ctx.consecutive_failures.pop(name, None)
        record("tool_receipt", tool=name, retries=attempts.retries, tokens=estimate_text_tokens(content))
        return short

    invalid = error.code in {"INVALID_TOOL_ARGUMENT", "TOOL_RESULT_TOO_LARGE"}
    if invalid:
        ctx.invalid_calls[name] = ctx.invalid_calls.get(name, 0) + 1
        if ctx.invalid_calls[name] >= 3 or sum(ctx.invalid_calls.values()) >= 4:
            ctx.disabled_tools.add(name)
    else:
        ctx.tool_errors.append(error)
        failures = ctx.consecutive_failures.get(name, 0) + attempts.retries + 1
        ctx.consecutive_failures[name] = failures
        if failures >= 3 or error.code in {"OPENALEX_AUTH_FAILED", "OPENALEX_RATE_LIMITED", "TEACHER_INDEX_NOT_READY"}:
            ctx.disabled_tools.add(name)
    ctx.collector.record_outcome(name, "invalid" if invalid else "failed", error.message)
    record("tool_failure", tool=name, code=error.code, retries=attempts.retries,
           transient=transient(error), disabled=name in ctx.disabled_tools)
    return _failure(name, error, attempts, invalid and name not in ctx.disabled_tools)


async def execute_tool(request, handler) -> ToolMessage:
    ctx = request.runtime.context
    call = request.tool_call
    name = call["name"]
    key = (name, tool_key(name, call["args"]))
    if key in ctx.inflight:
        result = await asyncio.shield(ctx.inflight[key])
    elif key in ctx.receipts:
        result = ctx.receipts[key]
    elif name in ctx.disabled_tools:
        result = _failure(name, AppError("TOOL_DISABLED", "本轮已暂停该数据源。"), Attempts(), False)
    else:
        ctx.tool_keys.add(key)
        task = asyncio.create_task(_execute(ctx, request, handler))
        ctx.inflight[key] = task
        try:
            result = await task
            ctx.receipts[key] = result
        finally:
            ctx.inflight.pop(key, None)
    return result.model_copy(update={"tool_call_id": call["id"]})


def finish_research(ctx: LzuAgentContext) -> None:
    if ctx.tool_errors:
        if not (ctx.collector.evidence_by_id or ctx.collector.supplemental_by_id):
            raise ctx.tool_errors[0]
        ctx.incomplete_evidence = True
