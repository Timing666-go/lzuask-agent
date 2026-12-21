from __future__ import annotations

import asyncio
import json
import re
from dataclasses import asdict
from hashlib import blake2b
from typing import Annotated, Any

from langchain_core.messages import ToolMessage
from langchain_core.tools import tool
from langgraph.prebuilt import ToolRuntime
from langgraph.types import Command
from pydantic import Field

from app.core.exceptions import AppError
from app.core.config import settings
from app.core.tool_retry import retry_read
from app.modules.conversation.recovery import Step
from app.infra.faculty_db import faculty_repo
from app.modules.team.schemas import (
    Candidate, Role, ShortText, TeacherID, TeamEvidence, TeamRunContext, TeamState,
)
from app.modules.teacher.profiles import read_teacher_markdown
from app.modules.teacher.scope import TeacherScope

_CONTACT_FIELD = re.compile(r"^\s*(?:[-*]\s*)?(?:邮箱|电子邮件|电话|联系方式|办公地点|e-?mail)\s*[:：]", re.I)
_METADATA = ("- 教师编号", "- 名单来源", "- 教师主页", "- 资料采集时间")


def teacher_identity(teacher: dict[str, Any]) -> tuple[str, ...]:
    # 同一教师可能有多条目录记录。邮箱格式有效时用姓名和邮箱去重，否则沿用目录 ID。
    email = (teacher.get("email") or "").strip().casefold()
    if re.fullmatch(r"[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+", email):
        return ("email", teacher["name"].strip().casefold(), email)
    return ("id", teacher["teacher_id"])


def _passages(text: str, query: str, limit: int) -> list[str]:
    # 先剔除常见标题和联系方式，再用有重叠的文本窗口保留原句。
    # 按查询中的词排序片段，后续草稿可以从片段里逐字引用。
    terms = {term.casefold() for term in re.split(r"[\s、，；,;/]+", query) if len(term) > 1}
    passages: list[str] = []
    for line in text.splitlines():
        clean = line.strip()
        if len(clean) < 4 or clean.startswith(("#", *_METADATA)) or _CONTACT_FIELD.match(clean):
            continue
        for offset in range(0, len(clean), 320):
            passages.append(clean[offset:offset + 420].strip())
            if offset + 420 >= len(clean):
                break
    ranked = sorted(dict.fromkeys(passages), key=lambda passage: -sum(
        term in passage.casefold() for term in terms
    ))
    return ranked[:limit]


def _role(state: TeamState, role_id: int) -> Role:
    for role in state["roles"]:
        if role["role_id"] == role_id:
            return role
    raise ValueError("岗位 ID 不在当前组队计划中。")


def _read_profile(teacher: dict[str, Any], query: str) -> dict[str, TeamEvidence]:
    teacher_id = teacher["teacher_id"]
    markdown = read_teacher_markdown(teacher_id) or ""
    text = "\n".join((teacher.get("research_interests") or "", teacher.get("biography") or "", markdown))
    chunks: dict[str, TeamEvidence] = {}
    for passage in _passages(text, query, 5):
        # 同一教师的同段原文使用固定 ID，方便补查结果和已有证据合并。
        digest = blake2b(passage.encode("utf-8"), digest_size=8).hexdigest()
        chunk_id = f"profile:{teacher_id}:{digest}"
        chunks[chunk_id] = TeamEvidence(
            chunk_id, teacher_id, "教师档案", passage,
            teacher.get("profile_url") or teacher.get("source_url") or "",
        )
    return chunks


def _tool_message(runtime: ToolRuntime, payload: dict, candidate_ids: list[str] | None = None) -> list[ToolMessage]:
    return [ToolMessage(
        content=json.dumps(payload, ensure_ascii=False),
        artifact={"role_id": payload["role_id"], "candidate_ids": candidate_ids or []},
        tool_call_id=runtime.tool_call_id,
    )]


@tool
async def search_teacher_evidence(
    role_id: Annotated[int, Field(strict=True, ge=1, le=6)],
    runtime: ToolRuntime[TeamRunContext, TeamState],
    query: ShortText | None = None,
    teacher_id: TeacherID | None = None,
    limit: Annotated[int, Field(strict=True, ge=1, le=8)] = 6,
) -> Command:
    """按岗位查找教师证据，可补充查询词或限定该岗位已有候选教师。"""
    state, ctx = runtime.state, runtime.context
    role = _role(state, role_id)
    question = query or role["query"]
    previous = state.get("candidates", {}).get(role_id, {})
    if teacher_id is not None and teacher_id not in previous:
        raise ValueError("定向检索的教师须先进入该岗位的候选名单。")

    activity = {"role_id": role_id, "call_id": runtime.tool_call_id, "action": "search", "query": question}
    await ctx.emit("lookup_started", **activity)
    request = state["request"]
    scope = TeacherScope(request.college)
    # 调用 ID 在重试时可能变化，用岗位与实际检索参数标识同一份工作。
    key = blake2b(json.dumps([role, question, teacher_id, limit], sort_keys=True).encode(), digest_size=16)
    checkpoint = Step(f"team.search.{role_id}.{key.hexdigest()}")
    saved = checkpoint.load()
    try:
        result = None if saved is not None else await retry_read(
            "team.search_teacher_evidence",
            lambda: ctx.retriever.retrieve_teachers(
                queries=[question], college=scope.college,
                teacher_ids=[teacher_id] if teacher_id else None, top_k=10,
            ),
            timeout=settings.rag.query_timeout_seconds,
        )
    except (AppError, TimeoutError) as exc:
        if isinstance(exc, TimeoutError):
            exc = AppError("TOOL_TIMEOUT", "岗位查证超时。", 504)
        ctx.search_errors.append(exc)
        ctx.incomplete = True
        await ctx.emit("lookup_finished", **activity, candidates=0, with_evidence=0, incomplete=True)
        return Command(update={"messages": _tool_message(runtime, {
            "role_id": role_id, "status": "error", "error_code": exc.code, "error": exc.message,
            "retryable": False, "suggested_action": "优先使用已有候选，证据不足时保留空缺。",
        })})
    incomplete = bool(result and result.incomplete)
    if incomplete:
        ctx.incomplete = True
    ctx.searches_completed += 1

    # 只缓存候选 ID 和证据，恢复时按当前目录、学院和已有成员重新核对。
    chunks = result.chunks if result else []
    candidate_ids = [entry["id"] for entry in saved["items"]] if saved else [c.teacher_id for c in chunks]
    ids = list(dict.fromkeys([*request.existing_teacher_ids, *candidate_ids]))
    records = await asyncio.to_thread(faculty_repo.get_teachers_by_ids, ids)
    excluded = {teacher_identity(records[tid]) for tid in request.existing_teacher_ids if tid in records}
    candidates: dict[str, Candidate] = {}
    if saved:
        for entry in saved["items"]:
            teacher = records.get(entry["id"])
            if teacher and scope.allows(teacher) and teacher_identity(teacher) not in excluded:
                candidates[entry["id"]] = {
                    "teacher": teacher,
                    "chunks": {item["chunk_id"]: TeamEvidence(**item) for item in entry["chunks"]},
                }
    for row in chunks:
        teacher = records.get(row.teacher_id)
        if teacher is None or not scope.allows(teacher) or teacher_identity(teacher) in excluded:
            continue
        if row.teacher_id not in candidates and len(candidates) >= limit:
            continue
        excerpts = _passages(row.content, question, 1)
        if not excerpts:
            continue
        candidate = candidates.setdefault(row.teacher_id, {"teacher": teacher, "chunks": {}})
        candidate["chunks"].setdefault(row.parent_id, TeamEvidence(
            row.parent_id, row.teacher_id, " > ".join(row.section_path) or "教师资料", excerpts[0], row.source_url,
        ))

    if not saved and not teacher_id and len(candidates) < limit:
        fallback = await asyncio.to_thread(
            faculty_repo.search_teachers, college=scope.college, keyword=question,
            limit=limit + len(excluded),
        )
        # 教师目录可以补足候选，但原文仍需另读资料，才能参与最终推荐。
        for teacher in fallback:
            if scope.allows(teacher) and teacher_identity(teacher) not in excluded:
                candidates.setdefault(teacher["teacher_id"], {"teacher": teacher, "chunks": {}})
            if len(candidates) >= limit:
                break

    if not incomplete and saved is None:
        await checkpoint.save({"items": [
            {"id": tid, "chunks": [asdict(chunk) for chunk in candidate["chunks"].values()]}
            for tid, candidate in candidates.items()
        ]})
    with_evidence = sum(bool(item["chunks"]) for item in candidates.values())
    await ctx.emit(
        "lookup_finished", **activity, candidates=len(candidates),
        with_evidence=with_evidence, incomplete=incomplete,
    )
    return Command(update={
        "candidates": {role_id: candidates},
        "messages": _tool_message(runtime, {
            "role_id": role_id, "candidates": len(candidates), "with_evidence": with_evidence,
        }, list(candidates)),
    })


@tool
async def read_teacher_profile(
    role_id: Annotated[int, Field(strict=True, ge=1, le=6)],
    teacher_id: TeacherID,
    runtime: ToolRuntime[TeamRunContext, TeamState],
) -> Command:
    """为一个岗位补读该岗位已有候选教师的档案原文。"""
    state, ctx = runtime.state, runtime.context
    role = _role(state, role_id)
    candidate = state.get("candidates", {}).get(role_id, {}).get(teacher_id)
    if candidate is None:
        raise ValueError("请先为该岗位搜索该教师，再读取原文。")

    activity = {"role_id": role_id, "call_id": runtime.tool_call_id, "action": "profile"}
    await ctx.emit("lookup_started", **activity)
    chunks = await asyncio.to_thread(_read_profile, candidate["teacher"], role["query"])
    await ctx.emit("lookup_finished", **activity, candidates=1, with_evidence=int(bool(chunks)))
    if not chunks:
        raise ValueError("教师资料中没有可引用的正文。")
    supplement: Candidate = {"teacher": candidate["teacher"], "chunks": chunks}
    return Command(update={
        "candidates": {role_id: {teacher_id: supplement}},
        "messages": _tool_message(runtime, {"role_id": role_id, "evidence_count": len(chunks)}, [teacher_id]),
    })
