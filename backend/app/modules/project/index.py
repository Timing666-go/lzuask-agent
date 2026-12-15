import asyncio
import json
from collections import defaultdict

from langchain_core.documents import Document
from langchain_milvus import Milvus
from langchain_text_splitters import RecursiveCharacterTextSplitter

from app.core.logging import get_logger
from app.modules.project.models import ProjectParentChunk

logger = get_logger(__name__)


async def index_chunks(store: Milvus, parents: list[ProjectParentChunk], titles: dict[str, str]) -> int:
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=500, chunk_overlap=60, separators=["\n", "。", "；", "，", ""], keep_separator="end",
    )
    docs = []
    for parent in parents:
        for index, part in enumerate(splitter.split_text(parent.content)):
            docs.append(Document(
                id=f"{parent.parent_id}-{index}",
                page_content=f"{titles[parent.project_id]}\n{part}",
                metadata={"parent_id": parent.parent_id},
            ))
    for start in range(0, len(docs), 24):
        batch = docs[start:start+24]
        ids = [doc.id for doc in batch]
        if await store.aclient.has_collection(store.collection_name):
            await store.aupsert(ids=ids, documents=batch)
        else:
            await store.aadd_documents(batch, ids=ids)
    return len(docs)


async def recall(
    store: Milvus, question: str, allowed: dict[str, str],
) -> tuple[dict[str, float], set[str], bool]:
    """仅检索 SQL 可见的当前版本父块。每一路同一方向只计一次排名。"""
    expression = "parent_id in " + json.dumps(list(allowed))

    async def lane(field: str, metric: str) -> list[str] | None:
        try:
            async with asyncio.timeout(10):
                data = await store.embedding_func.aembed_query(question) if field == "dense" else question
                rows = await store.aclient.search(
                    store.collection_name, data=[data], anns_field=field, filter=expression,
                    search_params={"metric_type": metric, "params": {}}, output_fields=["parent_id"],
                    limit=40, timeout=8, consistency_level="Strong",
                )
                # 本项目使用归一化的 Qwen3 向量。排除距离过大的近邻，避免任意词都返回项目。
                keys = [hit["entity"]["parent_id"] for hit in rows[0]
                        if field != "dense" or hit["distance"] <= 1.12]
                return list(dict.fromkeys(allowed[key] for key in keys if key in allowed))
        except Exception as exc:
            logger.warning("project_recall_failed", field=field, error_type=type(exc).__name__)
            return None

    dense, sparse = await asyncio.gather(lane("dense", "L2"), lane("sparse", "BM25"))
    scores = defaultdict(float)
    for results in (dense, sparse):
        for rank, project_id in enumerate(results or [], 1):
            scores[project_id] += 1 / (60 + rank)
    # BM25 单独召回时由 SQL 核实原词，仍保留其排名。语义扩展只使用通过距离门槛的结果。
    semantic = sorted(dense or [], key=scores.get, reverse=True)[:12]
    return dict(scores), set(semantic), dense is None or sparse is None
