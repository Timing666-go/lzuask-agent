from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass

from langchain_milvus import BM25BuiltInFunction, Milvus
from langchain_ollama import OllamaEmbeddings

from app.core.config import settings
from app.modules.memory.episodes import EpisodeIndex
from app.rag.pipeline import AttachmentRAGPipeline
from app.rag.retriever import HybridRRFRetriever


@dataclass(frozen=True, slots=True)
class RagServices:
    teacher_store: Milvus
    retriever: HybridRRFRetriever
    attachment_pipeline: AttachmentRAGPipeline
    episode_index: EpisodeIndex
    project_store: Milvus


def _create_embeddings() -> OllamaEmbeddings:
    return OllamaEmbeddings(
        model=settings.rag.embedding_model,
        base_url=settings.rag.ollama_base_url,
        dimensions=settings.rag.embedding_dimensions,
    )


@asynccontextmanager
async def open_vector_store(
    collection_name: str, *, embeddings: OllamaEmbeddings | None = None,
    auto_id: bool = True,
) -> AsyncIterator[Milvus]:
    async with AsyncExitStack() as resources:
        store = Milvus(
            embedding_function=embeddings if embeddings is not None else _create_embeddings(),
            collection_name=collection_name,
            builtin_function=BM25BuiltInFunction(analyzer_params={"type": "chinese"}),
            vector_field=["dense", "sparse"],
            connection_args={"uri": settings.rag.milvus_url},
            auto_id=auto_id,
        )
        resources.callback(store.client.close)
        resources.push_async_callback(store.aclient.close)
        yield store


@asynccontextmanager
async def open_rag() -> AsyncIterator[RagServices]:
    embeddings = _create_embeddings()
    names = (settings.rag.teacher_collection, settings.rag.attachment_collection,
             settings.rag.memory_collection, settings.rag.project_collection)
    if len(set(names)) != len(names):
        raise ValueError("教师、附件、项目和记忆索引需要使用不同的 Milvus 集合。")
    async with (
        open_vector_store(settings.rag.teacher_collection, embeddings=embeddings) as teachers,
        open_vector_store(settings.rag.attachment_collection, embeddings=embeddings) as attachments,
        open_vector_store(settings.rag.memory_collection, embeddings=embeddings, auto_id=False) as episodes,
        open_vector_store(settings.rag.project_collection, embeddings=embeddings, auto_id=False) as projects,
    ):
        yield RagServices(
            teacher_store=teachers,
            retriever=HybridRRFRetriever(teachers, attachments),
            attachment_pipeline=AttachmentRAGPipeline(attachments),
            episode_index=EpisodeIndex(episodes),
            project_store=projects,
        )
