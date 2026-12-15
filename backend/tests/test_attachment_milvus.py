import os
from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
from starlette.datastructures import UploadFile

from app.modules.ask.agent import tools
from app.modules.ask.agent.schemas import LzuAgentContext
from app.modules.attachment import service, worker
from app.modules.attachment.models import Attachment
from app.rag.pipeline import AttachmentRAGPipeline
from app.rag.retriever import HybridRRFRetriever
from app.rag.runtime import open_vector_store


@pytest.mark.skipif(os.environ.get("LZU_TEST_MILVUS") != "1", reason="requires local Milvus and Ollama")
def test_attachment_worker_recovers_and_cleans_expired_file(run_postgres, monkeypatch, tmp_path):
    async def check(_engine, factory):
        monkeypatch.setattr(worker, "AsyncSessionFactory", factory)
        monkeypatch.setattr(tools, "AsyncSessionFactory", factory)
        monkeypatch.setattr(worker, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(service, "DATA_ROOT", tmp_path)
        collection = f"test_lzuask_{uuid4().hex}"
        async with open_vector_store(collection) as store:
            pipeline = AttachmentRAGPipeline(store)
            try:
                image_data = "data:image/png;base64," + "a" * 240_000
                body = f"兰州大学科研方向与机器人控制\n\n![实验图]({image_data})\n\n图注：机器人控制实验\n\n" + "学" * 1100
                async with factory() as session:
                    upload = await service.AttachmentService(session).upload(
                        "test-user", UploadFile(BytesIO(body.encode()), filename="note.md"),
                    )
                att_id = upload["attachment_id"]
                assert upload["status"] == "parsing"
                abandoned, _ = await worker._claim_job()
                assert abandoned.job_attempts == 1
                async with factory.begin() as session:
                    row = await session.get(Attachment, att_id)
                    row.job_lease_until = datetime.now(timezone.utc) - timedelta(seconds=1)

                assert await worker.process_attachment_job(pipeline)
                async with factory() as session:
                    ready = await session.get(Attachment, att_id)
                    assert ready.status == "ready" and ready.job_attempts == 2
                    assert ready.full_text == body.replace(image_data, "[内嵌图片]")
                    index_key = ready.index_key
                assert index_key == f"{att_id}:2"
                query_filter = f'attachment_id == "{index_key}"'
                chunks = store.client.query(
                    collection, filter=query_filter, output_fields=["text"], consistency_level="Strong",
                )
                assert len(chunks) >= 3
                assert all("data:image/" not in chunk["text"] and len(chunk["text"].encode()) < 2000 for chunk in chunks)

                runtime = SimpleNamespace(context=LzuAgentContext(
                    "test-user", "conv", retriever=HybridRRFRetriever(store, store), attachment_ids=[att_id],
                ))
                answer = await tools.search_user_attachments.coroutine("机器人控制", runtime)
                assert "机器人控制" in answer
                async with factory.begin() as session:
                    row = await session.get(Attachment, att_id)
                    row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
                answer = await tools.search_user_attachments.coroutine("机器人控制", runtime)
                assert "未找到可用" in answer

                assert await worker.process_attachment_job(pipeline)
                async with factory() as session:
                    expired = await session.get(Attachment, att_id)
                    assert expired.status == "expired" and not expired.full_text and not expired.file_path
                assert not (tmp_path / "uploads" / "attachments" / f"{att_id}.md").exists()
                assert not store.client.query(collection, filter=query_filter, consistency_level="Strong")
                assert not await worker.process_attachment_job(pipeline)
            finally:
                if store.client.has_collection(collection):
                    store.client.drop_collection(collection)

    run_postgres(check)
