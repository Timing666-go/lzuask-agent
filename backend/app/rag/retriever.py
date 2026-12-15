import asyncio
from collections import defaultdict
from dataclasses import dataclass
from uuid import UUID

from langchain_milvus import Milvus
from sqlalchemy import select

from app.core.config import settings
from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.core.metrics import measure_dependency
from app.infra.database import AsyncSessionFactory
from app.infra.faculty_db import faculty_repo
from app.rag.models import TeacherParentChunk

logger = get_logger(__name__)


def _escape_expr_str(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


@dataclass
class RetrievedTeacherChunk:
    parent_id: str
    teacher_id: str
    name: str
    college: str
    title: str | None
    source_url: str
    fetched_at: str
    section_path: list[str]
    content: str
    rrf_score: float


@dataclass
class TeacherSearchResult:
    chunks: list[RetrievedTeacherChunk]
    incomplete: bool = False


@dataclass
class RetrievedAttachmentChunk:
    attachment_id: str
    filename: str
    content: str


class HybridRRFRetriever:
    """自研混合检索器：Milvus (Dense + 中文 BM25) 多路并发召回 + RRF 倒数排名融合 + PG 父块回溯"""

    def __init__(
        self,
        teacher_store: Milvus,
        attachment_store: Milvus,
    ) -> None:
        self._teacher_store = teacher_store
        self._attachment_store = attachment_store

    async def retrieve_teachers(
        self,
        queries: list[str],
        college: str | None = None,
        teacher_ids: list[str] | None = None,
        top_k: int = 6,
        rrf_k: int = 10,
    ) -> TeacherSearchResult:
        cleaned_queries = list(
            dict.fromkeys(q.strip()[:240] for q in queries if q and q.strip())
        )[:4]
        if not cleaned_queries:
            return TeacherSearchResult([])

        try:
            available = await asyncio.wait_for(
                self._teacher_store.aclient.has_collection(
                    self._teacher_store.collection_name,
                    timeout=settings.rag.query_timeout_seconds,
                ),
                timeout=settings.rag.query_timeout_seconds,
            )
        except Exception as exc:
            raise AppError("TEACHER_INDEX_UNAVAILABLE", "暂时无法连接教师索引。", 503) from exc
        if not available:
            raise AppError("TEACHER_INDEX_NOT_READY", "教师索引尚未建立。", 503)

        # 构造标量过滤表达式（精准按学院/教师 ID 过滤，不再靠正则硬抠）
        expr_parts: list[str] = []
        if college and college.strip():
            expr_parts.append(f'college == "{_escape_expr_str(college.strip())}"')
        if teacher_ids:
            valid_ids = [tid.strip() for tid in teacher_ids if tid and tid.strip()]
            if valid_ids:
                quoted = ", ".join(f'"{_escape_expr_str(tid)}"' for tid in valid_ids)
                expr_parts.append(f"teacher_id in [{quoted}]")
        expr = " and ".join(expr_parts) if expr_parts else None

        async def _search_one(q: str):
            kwargs = {"query": q, "k": max(top_k, 6), "fetch_k": 15}
            if expr:
                kwargs["expr"] = expr
            with measure_dependency("milvus", "teacher_search"):
                return await asyncio.wait_for(
                    self._teacher_store.asimilarity_search(**kwargs),
                    timeout=settings.rag.query_timeout_seconds,
                )

        results_per_query = await asyncio.gather(
            *(_search_one(q) for q in cleaned_queries),
            return_exceptions=True,
        )

        # RRF 倒数排名融合（解决不同查询分数量纲不可比的问题）
        rrf_scores: dict[str, float] = defaultdict(float)
        failures = 0
        for res in results_per_query:
            if isinstance(res, asyncio.CancelledError):
                raise res
            if isinstance(res, Exception):
                failures += 1
                logger.warning("Milvus 查询失败", error_type=type(res).__name__)
                continue
            seen_in_route: set[str] = set()
            rank = 0
            for doc in res:
                pid = str(doc.metadata.get("parent_id") or "")
                if not pid or pid in seen_in_route:
                    continue
                seen_in_route.add(pid)
                rank += 1
                rrf_scores[pid] += 1.0 / (rrf_k + rank)

        if failures == len(cleaned_queries):
            raise AppError("TEACHER_SEARCH_FAILED", "教师检索服务暂时不可用，请稍后重试。", 503)
        if not rrf_scores:
            return TeacherSearchResult([], incomplete=bool(failures))

        sorted_pids = [
            pid
            for pid, _ in sorted(
                rrf_scores.items(), key=lambda item: item[1], reverse=True
            )
        ][: max(top_k * 2, 10)]

        # 回查 PostgreSQL 获取完整父块内容
        uuid_ids: list[UUID] = []
        for pid in sorted_pids:
            try:
                uuid_ids.append(UUID(pid))
            except ValueError:
                continue

        async with AsyncSessionFactory() as session:
            rows = (
                await session.scalars(
                    select(TeacherParentChunk).where(
                        TeacherParentChunk.id.in_(uuid_ids)
                    )
                )
            ).all()

        parent_map = {str(row.id): row for row in rows}

        # 批量回查 SQLite 教师档案补齐 source_url / fetched_at / title
        involved_tids = list(
            dict.fromkeys(
                parent_map[pid].teacher_id
                for pid in sorted_pids
                if pid in parent_map
            )
        )
        teacher_meta = await asyncio.to_thread(faculty_repo.get_teachers_by_ids, involved_tids)

        # 每位教师最多保留 2 个父块，防止单一教师占满上下文窗口
        per_teacher_count: dict[str, int] = defaultdict(int)
        output: list[RetrievedTeacherChunk] = []
        incomplete = bool(failures) or len(parent_map) < len(sorted_pids)
        for pid in sorted_pids:
            parent = parent_map.get(pid)
            if parent is None:
                continue
            meta = teacher_meta.get(parent.teacher_id)
            if (
                not meta or meta["college"] != parent.college
                or (college and meta["college"] != college)
                or (teacher_ids and parent.teacher_id not in teacher_ids)
            ):
                incomplete = True
                continue
            if per_teacher_count[parent.teacher_id] >= 2:
                continue
            per_teacher_count[parent.teacher_id] += 1
            output.append(
                RetrievedTeacherChunk(
                    parent_id=pid,
                    teacher_id=parent.teacher_id,
                    name=meta.get("name") or parent.name,
                    college=meta.get("college") or parent.college,
                    title=meta.get("title"),
                    source_url=meta.get("source_url") or "",
                    fetched_at=meta.get("fetched_at") or "",
                    section_path=parent.section_path or [],
                    content=parent.content,
                    rrf_score=rrf_scores[pid],
                )
            )
            if len(output) >= top_k:
                break

        if not output and incomplete:
            raise AppError("TEACHER_EVIDENCE_UNAVAILABLE", "教师索引命中，但暂时无法取回可核对的原文。", 503)
        return TeacherSearchResult(output, incomplete=incomplete)

    async def retrieve_attachments(
        self,
        query: str,
        user_id: str,
        attachment_ids: list[str],
        top_k: int = 5,
    ) -> list[RetrievedAttachmentChunk]:
        if not attachment_ids or not query.strip():
            return []
        if not self._attachment_store.client.has_collection(
            self._attachment_store.collection_name
        ):
            return []

        quoted = ", ".join(
            f'"{_escape_expr_str(aid)}"' for aid in attachment_ids if aid
        )
        expr = f'user_id == "{_escape_expr_str(user_id)}" and attachment_id in [{quoted}]'

        with measure_dependency("milvus", "attachment_search"):
            docs = await self._attachment_store.asimilarity_search(
                query=query,
                k=top_k,
                fetch_k=12,
                expr=expr,
            )
        return [
            RetrievedAttachmentChunk(
                attachment_id=str(doc.metadata.get("attachment_id") or ""),
                filename=str(doc.metadata.get("filename") or ""),
                content=doc.page_content,
            )
            for doc in docs
        ]
