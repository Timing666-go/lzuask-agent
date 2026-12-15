import asyncio
from types import SimpleNamespace

import pytest

from app.rag import runtime


@pytest.mark.parametrize("fail_opening_attachment", [False, True])
def test_rag_lifespan_releases_open_connections(monkeypatch, fail_opening_attachment):
    teacher_collection = runtime.settings.rag.teacher_collection
    attachment_collection = runtime.settings.rag.attachment_collection
    memory_collection = runtime.settings.rag.memory_collection
    project_collection = runtime.settings.rag.project_collection
    embeddings = object()
    stores = {}
    closed = []

    def open_store(*, collection_name, embedding_function, **_):
        assert embedding_function is embeddings
        if fail_opening_attachment and collection_name == attachment_collection:
            raise RuntimeError("attachment collection unavailable")

        async def close_async():
            closed.append((collection_name, "async"))

        def close_sync():
            closed.append((collection_name, "sync"))

        store = SimpleNamespace(
            client=SimpleNamespace(close=close_sync),
            aclient=SimpleNamespace(close=close_async),
        )
        stores[collection_name] = store
        return store

    monkeypatch.setattr(runtime, "_create_embeddings", lambda: embeddings)
    monkeypatch.setattr(runtime, "Milvus", open_store)

    async def exercise_lifespan():
        async with runtime.open_rag() as rag:
            assert rag.teacher_store is stores[teacher_collection]
            assert rag.retriever._teacher_store is stores[teacher_collection]
            assert rag.retriever._attachment_store is stores[attachment_collection]
            assert rag.attachment_pipeline._vector_store is stores[attachment_collection]
            assert rag.episode_index.store is stores[memory_collection]
            assert rag.project_store is stores[project_collection]
            assert closed == []

    if fail_opening_attachment:
        with pytest.raises(RuntimeError, match="attachment collection unavailable"):
            asyncio.run(exercise_lifespan())
        assert closed == [(teacher_collection, "async"), (teacher_collection, "sync")]
    else:
        asyncio.run(exercise_lifespan())
        assert closed == [
            (project_collection, "async"), (project_collection, "sync"),
            (memory_collection, "async"), (memory_collection, "sync"),
            (attachment_collection, "async"), (attachment_collection, "sync"),
            (teacher_collection, "async"), (teacher_collection, "sync"),
        ]
