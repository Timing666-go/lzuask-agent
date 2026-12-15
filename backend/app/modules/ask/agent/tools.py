import asyncio
import base64
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
from typing import Any, Sequence

import httpx
from langchain.tools import tool
from langgraph.prebuilt import ToolRuntime
from pypinyin import lazy_pinyin
from sqlalchemy import select

from app.modules.ask.agent.schemas import EvidenceCollector, LzuAgentContext
from app.core.exceptions import AppError
from app.core.tool_retry import retry_read
from app.core.logging import get_logger
from app.core.metrics import measure_dependency
from app.core.model_context import compact_receipt, estimate_text_tokens, select_excerpt
from app.infra.database import AsyncSessionFactory
from app.infra.faculty_db import faculty_repo
from app.infra.openalex import search_lzu_author_and_papers
from app.modules.attachment.models import Attachment
from app.modules.teacher.passages import select_teacher_excerpt
from app.modules.teacher.profiles import read_teacher_markdown

logger = get_logger(__name__)
_TOOL_RECEIPT_CHARS = 2200
_TOOL_RECEIPT_TOKENS = 1200


def _receipt_fits(text: str) -> bool:
    return len(text) <= _TOOL_RECEIPT_CHARS and estimate_text_tokens(text) <= _TOOL_RECEIPT_TOKENS


def _compact_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _bounded_json(payload: dict) -> str:
    return compact_receipt(_compact_json(payload), _TOOL_RECEIPT_TOKENS, chars=_TOOL_RECEIPT_CHARS)


def register_directory_teacher(collector: EvidenceCollector, teacher: dict[str, Any]) -> tuple[str, str]:
    fields = [
        f"姓名：{teacher['name']}", f"学院：{teacher['college']}",
        f"职称：{teacher.get('title') or '未注明'}",
    ]
    if teacher.get("research_interests"):
        fields.append(f"研究方向：{select_teacher_excerpt(teacher['research_interests'], '研究方向', 220, max_chars=220)}")
    if teacher.get("email"):
        fields.append(f"邮箱：{teacher['email']}")
    if teacher.get("office"):
        fields.append(f"办公地点：{teacher['office']}")
    excerpt = "；".join(fields)
    full_fields = [
        f"姓名：{teacher['name']}", f"学院：{teacher['college']}",
        f"职称：{teacher.get('title') or '未注明'}", f"教师ID：{teacher['teacher_id']}",
        f"研究方向：{teacher.get('research_interests') or '未注明'}",
        f"邮箱：{teacher.get('email') or '未注明'}", f"办公地点：{teacher.get('office') or '未注明'}",
        f"简介：{teacher.get('biography') or '未注明'}",
    ]
    cid = collector.register_teacher_citation(
        teacher_id=teacher["teacher_id"], name=teacher["name"], college=teacher["college"],
        source_url=teacher.get("source_url") or "", fetched_at=teacher.get("fetched_at") or "",
        section_label="教师档案", excerpt=excerpt, evidence_text="\n".join(full_fields),
        source_id=f"directory:{teacher['teacher_id']}",
    )
    return cid, excerpt


def _cursor_signature(scope, name, title, keyword, limit, excluded) -> str:
    payload = [scope.college, list(scope.teacher_ids), name, title, keyword, limit, sorted(excluded)]
    return sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:20]


def _encode_cursor(offset: int, signature: str) -> str:
    raw = json.dumps({"offset": offset, "query": signature}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str | None, signature: str) -> int:
    if not cursor:
        return 0
    try:
        payload = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if payload["query"] != signature or type(payload["offset"]) is not int or payload["offset"] < 0:
            raise ValueError
        return payload["offset"]
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("分页游标与当前查询条件或教师范围不匹配，请从第一页重新查询。") from exc


@tool
async def search_teachers_sql(
    runtime: ToolRuntime[LzuAgentContext], college: str | None = None,
    name: str | None = None, title: str | None = None, keyword: str | None = None,
    limit: int = 10, cursor: str | None = None,
) -> str:
    """按结构化条件在兰州大学教师档案库中进行 SQL 精确筛选和短名单分页。
    适用场景：查某位老师、查某学院有哪些教授/副教授、按学院+方向关键词列举候选导师。

    Args:
        college: 学院名称（支持模糊匹配，如"信息"、"人工智能"、"化学化工"）。
        name: 指名查询时填写教师全名，按姓名精确匹配。
        title: 职称（如"教授"、"副教授"）。
        keyword: 研究方向或简介中的关键词。
        limit: 本页记录数，默认 10，最大 20；改变它会开始新的分页序列。
        cursor: 上一次同条件查询返回的 next_cursor；不同条件不能复用。
    """
    ctx = runtime.context
    scope = await asyncio.to_thread(ctx.lookup_scope.narrow, college)
    page_size = min(max(1, limit), 20)
    # 只排除上一轮实际展示过的推荐人选；用户本轮点名的人仍然可查。
    excluded = tuple(set(ctx.excluded_recommendation_ids) - set(ctx.named_teacher_ids))
    signature = _cursor_signature(scope, name, title, keyword, page_size, excluded)
    offset = _decode_cursor(cursor, signature)
    rows = await asyncio.to_thread(
        faculty_repo.search_teachers, scope.college, name, title, keyword, page_size + 1,
        teacher_ids=scope.teacher_ids, exclude_teacher_ids=excluded, exact_name=True, offset=offset,
    )
    if not rows:
        status = "empty" if offset == 0 else "end"
        message = (
            f"当前教师目录在指定范围内未查到姓名为“{name.strip()}”的教师。"
            if name and name.strip() and offset == 0 else
            "SQL 结构化检索未找到符合条件的教师。" if offset == 0 else "当前分页序列已经读取完毕。"
        )
        ctx.collector.record_outcome("search_teachers_sql", status, message)
        return _compact_json({"status": status, "items": [], "has_more": False, "next_cursor": None, "message": message})

    # 按完整短记录测算页边界；姓名、ID 和 JSON 结构都不能从中间截断。
    # 探针要连"还有下一页"这类提示一起算，否则加完提示才会超限。
    next_hint = "本页已完整返回；还有未检查记录，可用 next_cursor 继续同条件查询。"
    selected = rows[:page_size]
    while selected:
        probe = [{
            "name": row["name"], "college": row["college"], "title": row.get("title"),
            "teacher_id": row["teacher_id"], "citation_id": "c000",
        } for row in selected]
        probe_payload = {
            "status": "ok", "items": probe, "has_more": len(rows) > len(selected),
            "next_cursor": _encode_cursor(offset + len(selected), signature) if len(rows) > len(selected) else None,
        }
        if len(rows) > len(selected):
            probe_payload["message"] = next_hint
        if _receipt_fits(_compact_json(probe_payload)):
            break
        selected = selected[:-1]
    if not selected:
        raise AppError("TOOL_RESULT_TOO_LARGE", "单条教师目录记录超出回执上限，请缩小查询范围。", 400)

    items, citation_ids = [], []
    for row in selected:
        cid, _ = register_directory_teacher(ctx.collector, row)
        citation_ids.append(cid)
        items.append({
            "name": row["name"], "college": row["college"], "title": row.get("title"),
            "teacher_id": row["teacher_id"], "citation_id": cid,
        })
    has_more = len(rows) > len(selected)
    next_offset = offset + len(selected)  # 来自最后一条实际发送的记录
    payload = {
        "status": "ok", "items": items, "has_more": has_more,
        "next_cursor": _encode_cursor(next_offset, signature) if has_more else None,
    }
    if has_more:
        payload["message"] = "本页已完整返回；还有未检查记录，可用 next_cursor 继续同条件查询。"
    ctx.collector.record_outcome(
        "search_teachers_sql", "ok", f"从偏移 {offset} 起返回 {len(items)} 位："
        + "、".join(f"{row['name']}({row['teacher_id']})" for row in selected),
        citation_ids=citation_ids, has_more=has_more,
    )
    return _bounded_json(payload)


@tool
async def read_evidence(evidence_id: str, query: str, runtime: ToolRuntime[LzuAgentContext]) -> str:
    """按本轮 citation_id 或 evidence_id 从已查到的原文中选取与 query 有关的片段，不发起外部查询。"""
    ctx = runtime.context
    store = ctx.collector
    key = evidence_id.strip().removeprefix("[").removesuffix("]")
    source = store.citations_by_id.get(key)
    item = store.supplemental_by_id.get(key)
    allowed = ctx.lookup_scope.teacher_ids
    if source and (not allowed or source["teacher_id"] in allowed):
        text = store.evidence_by_id[key]
        section = store.evidence_meta_by_id[key]["section_label"]
        payload = {
            "citation_id": key, "teacher_id": source["teacher_id"], "title": source["title"],
            "excerpt": select_teacher_excerpt(text, query, 750, section=section, max_passages=3, max_chars=1300),
        }
    elif item and not ctx.directory_only and (item["source_type"] != "attachment" or ctx.attachment_ids):
        payload = {
            "evidence_id": key, "title": item["title"], "source_type": item["source_type"],
            "excerpt": select_excerpt(item["text"], query, 750),
        }
    else:
        raise ValueError("工具查询仅支持本轮已登记且有权使用的证据编号。")
    store.record_outcome("read_evidence", "ok", "已按编号回查原文", citation_ids=[key])
    return _bounded_json({"status": "ok", **payload})


@tool
async def get_teacher_detail(teacher_id: str, runtime: ToolRuntime[LzuAgentContext]) -> str:
    """查询指定教师的档案概览、实际章节和证据编号。
    需要具体科研项目或论文段落时，再用 retrieve_teacher_kb 按 teacher_id 定向检索。

    Args:
        teacher_id: 教师唯一编号，必须先由校内目录或检索工具核实。
    """
    ctx = runtime.context
    teacher = await asyncio.to_thread(faculty_repo.get_teacher, teacher_id.strip())
    if teacher is None:
        return _compact_json({"status": "empty", "message": f"未找到 teacher_id={teacher_id} 的教师档案。"})
    if not ctx.lookup_scope.allows(teacher):
        return _compact_json({"status": "forbidden", "message": "该教师超出用户指定的学院或教师范围。"})

    markdown = await asyncio.to_thread(read_teacher_markdown, teacher["teacher_id"])
    archive_available = markdown is not None
    markdown = markdown if markdown is not None else (teacher.get("biography") or "")
    profile = {
        "name": teacher["name"], "college": teacher["college"], "title": teacher.get("title"),
        "teacher_id": teacher["teacher_id"], "email": teacher.get("email"), "office": teacher.get("office"),
        "research_interests": teacher.get("research_interests"),
    }
    overview = {
        **profile,
        "research_interests": select_teacher_excerpt(
            profile["research_interests"] or "", ctx.question, 240, section="研究方向",
        ) or None,
    }
    labels = {
        "name": "姓名", "college": "学院", "title": "职称", "teacher_id": "教师ID",
        "email": "邮箱", "office": "办公地点", "research_interests": "研究方向",
    }
    full_md = "\n".join(f"{labels[key]}：{value}" for key, value in profile.items() if value) + "\n\n" + markdown
    sections = [item.strip()[:100] for item in re.findall(r"(?m)^#{1,6}\s+(.+?)\s*$", markdown)][:16]
    excerpt = select_teacher_excerpt(full_md, ctx.question or "研究方向", 220, max_chars=280)
    if not excerpt:
        excerpt = f"{teacher['name']}（{teacher['college']}）"
    cid = ctx.collector.register_teacher_citation(
        teacher_id=teacher["teacher_id"], name=teacher["name"], college=teacher["college"],
        source_url=teacher.get("source_url") or "", fetched_at=teacher.get("fetched_at") or "",
        section_label="档案概览", excerpt=excerpt, evidence_text=full_md,
        source_id=f"profile:{teacher['teacher_id']}",
    )
    payload = {
        "status": "ok", "kind": "档案概览", "teacher": overview, "citation_id": cid,
        "archive_available": archive_available, "sections": sections,
        "next": "需要具体章节时，用 retrieve_teacher_kb(queries=[...], teacher_ids=[teacher_id]) 定向查证。",
    }
    if _receipt_fits(_compact_json({**payload, "excerpt": excerpt})):
        payload["excerpt"] = excerpt
    ctx.collector.record_outcome(
        "get_teacher_detail", "ok", f"已核验 {teacher['name']}（{teacher['teacher_id']}）档案概览", citation_ids=[cid],
    )
    return _bounded_json(payload)


@tool
async def retrieve_teacher_kb(
    queries: list[str], runtime: ToolRuntime[LzuAgentContext], college: str | None = None,
    teacher_ids: list[str] | None = None, top_k: int = 6,
) -> str:
    """在 Milvus 教师知识库中执行混合检索，返回短摘录及可回查的父块证据。
    按研究方向、论文主题、实验方向或项目经历寻找相关教师及具体依据。

    Args:
        queries: 1~4 个精准检索词或短句，多路查询自动做 RRF 融合。
        college: 可选，限定学院完整名称。
        teacher_ids: 可选，只在指定教师中检索。
        top_k: 返回父块数量，默认 6，最多 10。
    """
    ctx = runtime.context
    scope = await asyncio.to_thread(ctx.lookup_scope.narrow, college, teacher_ids)
    excluded = set(ctx.excluded_recommendation_ids) - set(ctx.named_teacher_ids)
    result = await ctx.retriever.retrieve_teachers(
        queries=queries, college=scope.college, teacher_ids=list(scope.teacher_ids) or None,
        top_k=min(max(1, top_k), 10),
    )
    if result.incomplete:
        ctx.incomplete_evidence = True
    query_text = " ".join([ctx.question, *queries])
    items = []
    registered = set()
    for rank, ch in enumerate(result.chunks, start=1):
        if ch.teacher_id in excluded or (scope.teacher_ids and ch.teacher_id not in scope.teacher_ids):
            continue
        if scope.college and scope.college != ch.college:
            continue
        section = " > ".join(ch.section_path) if ch.section_path else "档案正文"
        excerpt = select_teacher_excerpt(ch.content, query_text, 220, section=section, max_chars=280)
        cid = ctx.collector.register_teacher_citation(
            teacher_id=ch.teacher_id, name=ch.name, college=ch.college,
            source_url=ch.source_url, fetched_at=ch.fetched_at,
            section_label=section, excerpt=excerpt, evidence_text=ch.content,
            source_id=ch.parent_id, rank=rank,
        )
        if cid not in registered:
            registered.add(cid)
            items.append({
                "citation_id": cid, "teacher_id": ch.teacher_id, "name": ch.name,
                "college": ch.college, "title": ch.title, "section": section, "excerpt": excerpt,
            })
    if not items:
        status = "incomplete" if result.incomplete else "empty"
        message = "部分查询未完成，已完成的查询未找到可用教师资料。" if result.incomplete else "知识库语义检索未命中相关教师资料。"
        ctx.collector.record_outcome("retrieve_teacher_kb", status, message)
        return _compact_json({"status": status, "items": [], "message": message})

    # Every scoped parent is already in the evidence store. Only shorten the observation.
    payload = {"status": "partial" if result.incomplete else "ok", "items": items, "registered": len(items)}
    if not _receipt_fits(_compact_json(payload)):
        payload["omitted"] = True
        # Cover different teachers before sending a second passage from the same profile.
        seen = set()
        first, extra = [], []
        for item in items:
            (extra if item["teacher_id"] in seen else first).append(item)
            seen.add(item["teacher_id"])
        visible = []
        payload["items"] = visible
        for item in first + extra:
            visible.append(item)
            if not _receipt_fits(_compact_json(payload)):
                visible.pop()
        if not visible:
            visible.append({key: items[0][key] for key in ("citation_id", "teacher_id", "name")})
    ctx.collector.record_outcome(
        "retrieve_teacher_kb", payload["status"],
        f"检索 {list(queries)} 登记 {len(items)} 个父块，展示 {len(payload['items'])} 个",
        citation_ids=[item["citation_id"] for item in items],
    )
    return _bounded_json(payload)


async def _complete_attachment_text(ctx: LzuAgentContext, row: Attachment) -> tuple[str, bool]:
    """新附件直接读完整正文；旧的 5 万字截断附件在原件可用时有界重解析一次。"""
    text = row.full_text or ""
    if len(text) != 50000 or not row.file_path:
        return text, len(text) == 50000
    if row.attachment_id in ctx.attachment_text_cache:
        return ctx.attachment_text_cache[row.attachment_id], False
    try:
        from app.modules.attachment.worker import _parse
        parsed = await asyncio.to_thread(_parse, row)
    except Exception:
        logger.warning("legacy_attachment_reparse_failed", attachment_id=row.attachment_id)
        return text, True
    ctx.attachment_text_cache[row.attachment_id] = parsed
    return parsed, False


def _usable_attachment_query(user_id: str, attachment_ids: Sequence[str], now: datetime):
    """只允许回查「本人 + 已就绪 + 未过期」的附件；权限与时效在 SQL 层收口。"""
    return select(Attachment).where(
        Attachment.user_id == user_id, Attachment.attachment_id.in_(list(attachment_ids)),
        Attachment.status == "ready", Attachment.expires_at > now,
    )


@tool
async def search_user_attachments(
    query: str, runtime: ToolRuntime[LzuAgentContext], top_k: int = 5,
) -> str:
    """检索当前用户本轮上传或绑定的附件，返回与查询相关的短摘录。
    附件属于用户资料，不分配校内 [cN] 引用编号。

    Args:
        query: 想从附件中查找的问题或关键词。
        top_k: 返回片段数量，默认 5，最多 8。
    """
    ctx = runtime.context
    if not ctx.attachment_ids:
        return _compact_json({"status": "empty", "message": "当前对话未绑定任何用户附件。"})
    async with AsyncSessionFactory() as session:
        rows = (await session.scalars(
            _usable_attachment_query(ctx.user_id, ctx.attachment_ids, datetime.now(timezone.utc)),
        )).all()
    if not rows:
        return _compact_json({"status": "empty", "message": "未找到可用的用户附件内容。"})

    degraded = False
    try:
        chunks = await retry_read(
            "attachment.search",
            lambda: ctx.retriever.retrieve_attachments(
                query=query, user_id=ctx.user_id,
                attachment_ids=[row.index_key or row.attachment_id for row in rows],
                top_k=min(max(1, top_k), 8),
            ),
            timeout=4, deadline=getattr(ctx, "research_deadline", None),
        )
    except Exception as exc:
        logger.warning("attachment_search_fallback", error_type=type(exc).__name__)
        chunks = []
        degraded = True
        ctx.incomplete_evidence = True

    items = []
    by_id = {row.index_key or row.attachment_id: row for row in rows}
    covered = set()
    extra = []
    for chunk in chunks:
        row = by_id.get(chunk.attachment_id)
        if row is None or not chunk.content.strip():
            continue
        key = ctx.collector.register_supplemental(
            "attachment", f"{chunk.attachment_id}:{sha256(chunk.content.encode()).hexdigest()[:16]}",
            row.filename, chunk.content,
        )
        target = extra if row.attachment_id in covered else items
        target.append({"evidence_id": key, "filename": row.filename, "excerpt": select_excerpt(chunk.content, query, 260)})
        covered.add(row.attachment_id)
    # Top-k is shared across all files. A hit for A says nothing about B.
    for row in rows:
        if row.attachment_id in covered:
            continue
        full_text, incomplete = await _complete_attachment_text(ctx, row)
        degraded = degraded or incomplete or not full_text.strip()
        if not full_text.strip():
            continue
        key = ctx.collector.register_supplemental("attachment", row.attachment_id, row.filename, full_text)
        items.append({
            "evidence_id": key, "filename": row.filename, "excerpt": select_excerpt(full_text, query, 320),
            "source": "full_text_fallback", **({"incomplete_source": True} if incomplete else {}),
        })
    items.extend(extra)
    if degraded:
        ctx.incomplete_evidence = True
    ctx.collector.record_outcome(
        "search_user_attachments", "partial" if degraded else "ok" if items else "empty",
        f"查询 {query!r}，返回 {len(items)} 个附件摘录" + ("；索引或旧附件原文不完整，已使用安全回退" if degraded else ""),
    )
    return _bounded_json({
        "status": "partial" if degraded else "ok" if items else "empty", "items": items,
        "message": "附件仅供理解用户资料，不得使用校内 [cN] 编号。",
    })


@tool
async def search_teacher_papers(
    teacher_id: str, runtime: ToolRuntime[LzuAgentContext],
    research_keywords_en: list[str] | None = None, sort_by: str = "latest",
    year_from: int | None = None, limit: int = 8,
) -> str:
    """通过 OpenAlex 按校内已核实身份查询公开论文。外部论文不使用校内 [cN] 编号。

    Args:
        teacher_id: 从校内教师工具取得的教师 ID。
        research_keywords_en: 可选，1~3 个英文方向关键词，用于同校重名消歧。
        sort_by: "latest" 或 "cited"。
        year_from: 可选，起始年份；省略时可继承本轮明确的时间条件。
        limit: 返回论文篇数，默认 8，最多 15。
    """
    ctx = runtime.context
    teacher = await asyncio.to_thread(faculty_repo.get_teacher, teacher_id.strip())
    if teacher is None or not ctx.lookup_scope.allows(teacher):
        return _compact_json({"status": "forbidden", "message": "未找到符合本轮范围的教师，请先核对姓名、学院和教师 ID。"})
    name = teacher["name"]
    syllables = lazy_pinyin(name)
    compound_surnames = ("欧阳", "司马", "上官", "诸葛", "东方", "皇甫", "慕容", "令狐")
    split = 2 if name.startswith(compound_surnames) else 1
    teacher_name_en = f"{''.join(syllables[split:])} {''.join(syllables[:split])}" if len(syllables) > split else name
    ctx.collector.used_teacher_tools = True
    if ctx.paper_year_from is not None:
        year_from = max(ctx.paper_year_from, year_from or ctx.paper_year_from)
    try:
        with measure_dependency("openalex", "paper_search"):
            result = await search_lzu_author_and_papers(
                author_name_en=teacher_name_en, official_name=name,
                research_hints=research_keywords_en, sort_by=sort_by,
                year_from=year_from, limit=min(max(1, limit), 15),
            )
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        logger.warning("openalex_request_failed", status=status)
        if status == 429:
            wait = exc.response.headers.get("Retry-After", "")
            raise AppError("OPENALEX_RATE_LIMITED", "OpenAlex 当前限流，暂时无法查证其论文。",
                           503, int(wait) if wait.isdecimal() else 60) from exc
        if status in (401, 403):
            raise AppError("OPENALEX_AUTH_FAILED", "OpenAlex 鉴权失败，暂时无法查证其论文。", 503) from exc
        code = "PAPER_SEARCH_FAILED" if status in (408, 500, 502, 503, 504) else "PAPER_REQUEST_INVALID"
        raise AppError(code, "OpenAlex 论文检索暂时不可用。", 503) from exc
    except ValueError as exc:
        raise AppError("PAPER_RESPONSE_INVALID", "论文服务返回格式异常。", 502) from exc
    except httpx.RequestError as exc:
        raise AppError("PAPER_SEARCH_FAILED", "OpenAlex 论文检索暂时不可用。", 503) from exc

    if not result.get("found"):
        message = result.get("message") or f"未在 OpenAlex 检索到 {teacher_name_en} 的论文记录。"
        ctx.collector.record_outcome("search_teacher_papers", "empty", message)
        return _compact_json({"status": "empty", "message": message})
    author = result["author"]
    papers = result["papers"]
    lines = [
        f"【OpenAlex 学者档案】校内核对对象：{name}（{teacher['college']}）",
        f"作者：{author['display_name']}；OpenAlex ID：{author['openalex_id']}；ORCID：{author.get('orcid') or '未注明'}",
        f"收录 {author['works_count']} 篇；总被引 {author['cited_by_count']} 次；H-index：{author.get('h_index')}",
    ]
    if author.get("top_topics"):
        lines.append("主要研究主题：" + ", ".join(author["top_topics"]))
    for idx, paper in enumerate(papers, start=1):
        lines.append(
            f"{idx}. {paper['title']} ({paper['year'] or '年份未知'})\n"
            f"期刊/会议：{paper['venue']}；被引：{paper['cited_by_count']}；作者：{', '.join(paper['authors'])}\n"
            f"链接：{paper['doi_url'] or paper['oa_url']}"
        )
    full_text = "\n".join(lines)
    evidence_id = ctx.collector.register_supplemental(
        "paper", f"{teacher['teacher_id']}:{sort_by}:{year_from}:{limit}", f"{name}的 OpenAlex 论文", full_text,
    )
    compact_papers = [{
        "title": p["title"], "year": p["year"], "venue": p["venue"],
        "cited_by_count": p["cited_by_count"], "link": p["doi_url"] or p["oa_url"],
    } for p in papers]
    payload = {
        "status": "ok", "evidence_id": evidence_id, "teacher_id": teacher["teacher_id"],
        "openalex_id": author["openalex_id"], "year_from": year_from, "items": compact_papers,
        "message": "外部论文不使用校内 [cN] 编号。",
    }
    ctx.collector.record_outcome(
        "search_teacher_papers", "ok", f"已查 {name} 的 OpenAlex 论文 {len(papers)} 篇，起始年份 {year_from or '不限'}",
    )
    return _bounded_json(payload)
