import time
from pathlib import Path
from uuid import uuid4

import httpx
from langchain_core.documents import Document
from langchain_milvus import Milvus
from langchain_text_splitters import (
    MarkdownHeaderTextSplitter,
    RecursiveCharacterTextSplitter,
)
from ollama import ResponseError
from sqlalchemy import delete

from app.core.logging import get_logger
from app.infra.database import AsyncSessionFactory
from app.rag.models import TeacherParentChunk

logger = get_logger(__name__)


def _escape_expr_str(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


class TeacherRAGPipeline:
    """教师档案 Markdown -> 父子块 -> PostgreSQL + Milvus 混合索引管线"""

    def __init__(self, vector_store: Milvus) -> None:
        self._vector_store = vector_store
        self._header_splitter = MarkdownHeaderTextSplitter(
            headers_to_split_on=[
                ("#", "h1"),
                ("##", "h2"),
                ("###", "h3"),
            ],
            strip_headers=True,
        )
        self._child_splitter = RecursiveCharacterTextSplitter(
            chunk_size=500,
            chunk_overlap=60,
            separators=["\n\n", "\n", "。", "；", ";", "，", ","],
            keep_separator="end",
        )

    def build_chunks_for_teacher(
        self,
        teacher: dict,
        markdown_text: str,
    ) -> tuple[list[TeacherParentChunk], list[Document]]:
        teacher_id = teacher["teacher_id"]
        name = teacher["name"]
        college = teacher["college"]

        sections = self._header_splitter.split_text(markdown_text)
        if not sections:
            sections = [Document(page_content=markdown_text, metadata={"h1": f"教师：{name}"})]

        parent_chunks: list[TeacherParentChunk] = []
        child_chunks: list[Document] = []

        for section in sections:
            body = section.page_content.strip()
            if not body:
                continue
            section_path = [str(v) for v in section.metadata.values() if v]
            parent = TeacherParentChunk(
                id=uuid4(),
                teacher_id=teacher_id,
                name=name,
                college=college,
                section_path=section_path,
                content=body,
            )
            parent_chunks.append(parent)

            doc = Document(
                page_content=body,
                metadata={
                    "teacher_id": teacher_id,
                    "name": name,
                    "college": college,
                    "parent_id": str(parent.id),
                },
            )
            children = self._child_splitter.split_documents([doc])
            prefix = f"{name} | {college} | {' > '.join(section_path)}\n"
            for child in children:
                child.page_content = (prefix + child.page_content)[:1200]
            child_chunks.extend(children)

        return parent_chunks, child_chunks

    def _add_documents_safe(
        self,
        docs: list[Document],
        sub_batch_size: int = 64,
    ) -> None:
        """按小批次写入 Milvus（防止单次 Ollama /api/embed 批次过大导致 OOM/runner 重启）"""
        for i in range(0, len(docs), sub_batch_size):
            sub = docs[i : i + sub_batch_size]
            for attempt in range(3):
                try:
                    self._vector_store.add_documents(sub)
                    break
                except Exception as exc:
                    if attempt == 2:
                        raise
                    logger.warning(
                        f"Milvus/Ollama 批次写入重试 ({attempt + 1}/3): {exc}"
                    )
                    time.sleep(2.0 * (attempt + 1))

    async def ingest_batch(
        self,
        teachers_with_md: list[tuple[dict, Path | None]],
        reset_collection: bool = False,
        batch_size: int = 40,
    ) -> tuple[int, int]:
        """批量导入全部教师档案，返回 (父块总数, 子块总数)"""
        if reset_collection:
            if self._vector_store.client.has_collection(
                self._vector_store.collection_name
            ):
                self._vector_store.client.drop_collection(
                    self._vector_store.collection_name
                )
            async with AsyncSessionFactory() as session:
                async with session.begin():
                    await session.execute(delete(TeacherParentChunk))

        total_parents = 0
        total_children = 0

        for start in range(0, len(teachers_with_md), batch_size):
            batch = teachers_with_md[start : start + batch_size]
            batch_parents: list[TeacherParentChunk] = []
            batch_children: list[Document] = []

            for teacher, md_path in batch:
                if md_path and md_path.is_file():
                    md_text = md_path.read_text(encoding="utf-8").strip()
                else:
                    # 兜底：从结构化字段构造档案文本
                    md_text = (
                        f"# 教师：{teacher['name']}\n\n"
                        f"## 基本信息\n\n"
                        f"- 教师编号：{teacher['teacher_id']}\n"
                        f"- 姓名：{teacher['name']}\n"
                        f"- 学院：{teacher['college']}\n"
                        f"- 职称：{teacher.get('title') or '未知'}\n"
                        f"- 研究方向：{teacher.get('research_interests') or ''}\n\n"
                        f"## 个人简介\n\n{teacher.get('biography') or ''}"
                    )
                p_chunks, c_chunks = self.build_chunks_for_teacher(teacher, md_text)
                batch_parents.extend(p_chunks)
                batch_children.extend(c_chunks)

            if batch_children:
                # 分小批写入 Milvus（Dense + 中文 BM25 Sparse）
                self._add_documents_safe(batch_children, sub_batch_size=64)
            if batch_parents:
                async with AsyncSessionFactory() as session:
                    async with session.begin():
                        session.add_all(batch_parents)

            total_parents += len(batch_parents)
            total_children += len(batch_children)
            done = min(start + batch_size, len(teachers_with_md))
            logger.info(
                f"教师知识库入库进度: {done}/{len(teachers_with_md)} 位教师 "
                f"(累计父块 {total_parents}, 子块 {total_children})"
            )

        return total_parents, total_children


_MILVUS_MAX_TEXT_BYTES = 65_535
_ATTACHMENT_BATCH_SIZE = 32


class AttachmentEmbeddingFailed(RuntimeError):
    """当前批次向量化重试耗尽，避免 worker 从头解析和重放整个文档。"""


class AttachmentIndexTextTooLong(ValueError):
    """文本片段超过 Milvus VARCHAR 字段的字节上限。"""


class AttachmentRAGPipeline:
    """用户上传附件 -> 切块 -> Milvus 标量隔离索引（按 user_id + attachment_id）"""

    def __init__(self, vector_store: Milvus) -> None:
        self._vector_store = vector_store
        self._splitter = RecursiveCharacterTextSplitter(
            chunk_size=500,
            chunk_overlap=60,
            separators=["\n\n", "\n", "。", "；", ";", "，", ",", ""],
            keep_separator="end",
        )

    def index_attachment(
        self,
        user_id: str,
        attachment_id: str,
        filename: str,
        markdown_text: str,
    ) -> int:
        doc = Document(
            page_content=markdown_text,
            metadata={
                "user_id": user_id,
                "attachment_id": attachment_id,
                "filename": filename,
            },
        )
        chunks = self._splitter.split_documents([doc])
        if not chunks:
            return 0
        for idx, chunk in enumerate(chunks, start=1):
            chunk.page_content = f"附件：{filename}（片段 {idx}）\n{chunk.page_content}"
            text_bytes = len(chunk.page_content.encode("utf-8"))
            if text_bytes > _MILVUS_MAX_TEXT_BYTES:
                raise AttachmentIndexTextTooLong(
                    f"第 {idx} 个文本片段为 {text_bytes:,} 字节，超过索引上限 {_MILVUS_MAX_TEXT_BYTES:,} 字节。"
                )
        if self._vector_store.client.has_collection(self._vector_store.collection_name):
            self._vector_store.delete(
                expr=f'attachment_id == "{_escape_expr_str(attachment_id)}"'
            )
        try:
            for offset in range(0, len(chunks), _ATTACHMENT_BATCH_SIZE):
                batch = chunks[offset:offset + _ATTACHMENT_BATCH_SIZE]
                for attempt in range(1, 4):
                    try:
                        self._vector_store.add_documents(batch)
                        break
                    # Ollama 在 Milvus 插入前完成整批向量化。只对确认未写入的异常原地重试，
                    # 避免 Milvus 自动主键在写入结果未知时产生重复记录。
                    except (ResponseError, httpx.TransportError, ConnectionError) as exc:
                        logger.warning("attachment_embedding_failed", index_key=attachment_id,
                                       first=offset + 1, size=len(batch), attempt=attempt,
                                       error_type=type(exc).__name__)
                        if attempt == 3:
                            raise AttachmentEmbeddingFailed(
                                f"第 {offset + 1} 至 {offset + len(batch)} 个片段向量化失败，请稍后重试。"
                            ) from exc
                        time.sleep(2 ** attempt)
        except Exception:
            try:
                self.delete_attachment_indexes([attachment_id])
            except Exception:
                logger.warning("attachment_batch_cleanup_failed", index_key=attachment_id)
            raise
        return len(chunks)

    def delete_attachment_indexes(self, keys: list[str]) -> None:
        if keys and self._vector_store.client.has_collection(self._vector_store.collection_name):
            values = ", ".join(f'"{_escape_expr_str(key)}"' for key in keys)
            self._vector_store.delete(
                expr=f"attachment_id in [{values}]"
            )
