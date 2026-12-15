import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from ollama import ResponseError

from app.core.config import DocumentSettings
from app.core.exceptions import AppError
from app.modules.team.service import TeamAgentService
from app.rag.cloud_parser import DocumentParseError, parse_cloud_document, select_profile
from app.rag import pipeline


def test_attachment_embedding_retries_only_interrupted_batch(monkeypatch):
    store = Mock()
    store.client.has_collection.return_value = False
    store.add_documents.side_effect = [None, ResponseError("runner unavailable", 400), None, None]
    monkeypatch.setattr(pipeline.time, "sleep", lambda _: None)
    count = pipeline.AttachmentRAGPipeline(store).index_attachment("u", "doc:1", "a.txt", "文" * 30000)
    batches = [call.args[0] for call in store.add_documents.call_args_list]
    assert [len(batch) for batch in batches] == [32, 32, 32, count - 64]
    assert batches[1] == batches[2]
    assert len({doc.page_content for batch in batches for doc in batch}) == count


def test_attachment_exhausted_batch_discards_partial_index(monkeypatch):
    store = Mock()
    store.add_documents.side_effect = [None] + [ResponseError("busy", 400)] * 3
    monkeypatch.setattr(pipeline.time, "sleep", lambda _: None)
    with pytest.raises(pipeline.AttachmentEmbeddingFailed, match="33 至 64"):
        pipeline.AttachmentRAGPipeline(store).index_attachment("u", "doc:2", "a.txt", "文" * 30000)
    assert store.add_documents.call_count == 4
    assert store.delete.call_count == 2
    assert "doc:2" in store.delete.call_args.kwargs["expr"]


@pytest.fixture
def gateway(monkeypatch):
    monkeypatch.setenv("EXAMPLE_OCR_KEY", "test-credential")
    return DocumentSettings(
        DOCUMENT_CLOUD_PROTOCOL="deepseek_ocr", DOCUMENT_CLOUD_BASE_URL="https://gateway.example",
        DOCUMENT_CLOUD_API_KEY_ENV="EXAMPLE_OCR_KEY", DOCUMENT_PARSE_DEFAULT="cloud",
    )


def test_compatible_gateway_upload_and_page_order(gateway, tmp_path, monkeypatch):
    path = tmp_path / "document.pdf"
    path.write_bytes(b"sample")

    def post(url, *, headers, data, files, timeout):
        assert url == "https://gateway.example/v1/tools/ocr"
        assert headers["Authorization"] == "Bearer test-credential"
        assert data == {"purpose": "text_recognition"}
        assert files["file"][1].read() == b"sample"
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "page_count": 2, "pages": [
                {"index": 1, "text": "第二页", "finish_reason": "stop"},
                {"index": 0, "text": "<｜ref｜>标题<｜/ref｜><｜box｜>[[0,1,2,3]]<｜/box｜>", "finish_reason": "stop"},
            ],
        })

    monkeypatch.setattr(httpx, "post", post)
    profile = select_profile(gateway, ".pdf")
    assert parse_cloud_document(path, profile, gateway) == "## 第 1 页\n\n标题\n\n## 第 2 页\n\n第二页"
    gateway.base_url = "https://other.example"
    with pytest.raises(DocumentParseError, match="服务已变更"):
        parse_cloud_document(path, profile, gateway)


def test_unsupported_cloud_format_and_partial_page(gateway, tmp_path, monkeypatch):
    assert select_profile(gateway, ".xlsx") == "local"
    assert select_profile(gateway, ".txt") == "local"
    gateway.default = "local"
    assert select_profile(gateway, ".pdf") == "local"
    gateway.default = "cloud"
    path = tmp_path / "report.pdf"
    path.touch()
    monkeypatch.setattr(httpx, "post", lambda url, **_: httpx.Response(
        200, request=httpx.Request("POST", url),
        json={"page_count": 1, "pages": [{"index": 0, "finish_reason": "length", "text": "partial"}]},
    ))
    with pytest.raises(DocumentParseError, match="第 1 页"):
        parse_cloud_document(path, select_profile(gateway, ".pdf"), gateway)


def test_missing_cloud_credential_blocks_cloud_documents_only(gateway):
    gateway.key_env = "MISSING_TEST_OCR_CREDENTIAL"
    assert select_profile(gateway, ".txt") == "local"
    assert select_profile(gateway, ".xlsx") == "local"
    with pytest.raises(AppError, match="解析服务暂不可用"):
        select_profile(gateway, ".pdf")


def test_team_planning_material_uses_the_users_index():
    from app.core.context_budget import node_budget

    retriever = AsyncMock()
    retriever.retrieve_attachments.return_value = [SimpleNamespace(content="项目要求遥感反演")]
    service = TeamAgentService.__new__(TeamAgentService)
    service.retriever = retriever
    assert asyncio.run(service.project_material("组队", "user", "att:2", "短项目书")) == "短项目书"
    retriever.retrieve_attachments.assert_not_awaited()
    assert asyncio.run(service.project_material("组队", "user", "att:2", "长" * (node_budget("team.plan") + 1))) == "项目要求遥感反演"
    _, user, keys = retriever.retrieve_attachments.await_args.args
    assert (user, keys) == ("user", ["att:2"])
