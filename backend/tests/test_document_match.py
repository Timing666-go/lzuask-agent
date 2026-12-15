import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.exceptions import AppError
from app.modules.attachment.router import teacher_notes
from app.modules.teacher import document_match as dm


def test_pages_keep_all_original_text():
    text = ("水文建模。\n" * 860) + "A" * 4000
    pages = dm.pages(text)
    assert "".join(pages) == text
    assert all(0 < len(p) <= 3600 for p in pages)
    assert pages[0].endswith("\n")


def test_only_unique_nonoverlapping_verbatim_tasks_are_marked():
    tasks = [dm.Task(quote=q, query="遥感") for q in
             ("虚构内容", "卫星遥感", "修复系统", "开展卫星遥感监测", "植被分析")]
    assert dm.locate("修复系统，开展卫星遥感监测，植被分析，修复系统", tasks) == tasks[3:]


def test_rejects_wrong_teacher_wrong_task_fabricated_and_duplicate_evidence():
    tasks = [dm.Task(quote=q, query="环境") for q in ("开展污染修复", "植被监测")]
    sources = [(0, "a", "污染土壤修复技术"), (1, "b", "高原植被监测")]
    records = {"a": {"teacher_id": "a", "name": "甲", "college": "环境学院"}}
    picks = [dm.Pick(task=t, evidence=i, quote=q) for t, i, q in [
        (0, 0, "从事编造研究"), (1, 0, "污染土壤修复"), (0, 99, "无效证据"),
        (0, 0, "污染土壤修复"), (0, 0, "土壤修复"), (1, 1, "高原植被监测")]]
    first, second = dm.recommendations(tasks, sources, records, picks)
    assert [t["evidence"] for t in first["teachers"]] == ["污染土壤修复"]
    assert second["teachers"] == []


def test_unowned_attachment_never_reaches_model(monkeypatch):
    from app.modules.attachment import router
    resolve = AsyncMock(side_effect=AppError("ATTACHMENT_NOT_FOUND", "不存在", 404))
    analyze = AsyncMock()
    monkeypatch.setattr(router.AttachmentService, "resolve_attachments", resolve)
    monkeypatch.setattr(router, "match_page", analyze)
    app = SimpleNamespace(state=SimpleNamespace(ask_limiter=SimpleNamespace(check=lambda uid: (True, 0))))
    with pytest.raises(AppError):
        asyncio.run(teacher_notes(SimpleNamespace(app=app), "foreign", 1, SimpleNamespace(user_id="me"), AsyncMock()))
    resolve.assert_awaited_once_with("me", ["foreign"])
    analyze.assert_not_called()


def test_upload_and_analyze_only_own_ready_document(run_postgres, monkeypatch, tmp_path):
    from app.core.security import SlidingWindowRateLimiter
    from app.infra.database import get_session
    from app.main import app
    from app.modules.attachment import service, worker
    from app.modules.attachment.models import Attachment
    from tests.test_ask_retry import client

    async def check(_engine, factory):
        async def sessions():
            async with factory() as session:
                yield session

        monkeypatch.setitem(app.dependency_overrides, get_session, sessions)
        monkeypatch.setattr(app.state, "ask_limiter", SlidingWindowRateLimiter(30, 60), raising=False)
        retriever = SimpleNamespace(retrieve_teachers=AsyncMock(return_value=SimpleNamespace(
            chunks=[SimpleNamespace(teacher_id="t1", content="黄河流域生态监测与污染治理")], incomplete=False)))
        monkeypatch.setattr(app.state, "rag", SimpleNamespace(retriever=retriever), raising=False)
        monkeypatch.setattr(service, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(worker, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(dm.faculty_repo, "get_teachers_by_ids", lambda ids: {
            "t1": dict(teacher_id="t1", name="甲", college="环境学院")})
        monkeypatch.setattr(dm, "_ask", AsyncMock(side_effect=[
            dm.Extraction(tasks=[dm.Task(quote="开展生态监测", query="生态监测")]),
            dm.Selection(picks=[dm.Pick(task=0, evidence=0, quote="黄河流域生态监测")]),
        ]))
        async with client() as http:
            history = "/api/v1/attachments/teacher-history"
            await http.post("/api/v1/attachments", files={"file": ("chat.txt", b"chat", "text/plain")})
            assert (await http.get(history)).json()["data"]["items"] == []
            upload = await http.post("/api/v1/attachments", data={"teacher_document": "true"}, files={
                "file": ("demo.txt", "开展生态监测。".encode(), "text/plain"),
            })
            aid = upload.json()["data"]["attachment_id"]
            url = f"/api/v1/attachments/{aid}/teacher-notes"
            source = f"/api/v1/attachments/{aid}/teacher-source"
            assert (await http.get(source)).status_code == 409
            assert (await http.post(url)).status_code == 409
            async with factory.begin() as session:
                attachment = await session.get(Attachment, aid)
                attachment.full_text = worker._parse(attachment)
                attachment.status = "ready"
            assert (await http.get(source)).json()["data"]["sections"] == ["开展生态监测。"]
            dm._ask.assert_not_called()
            data = (await http.post(url)).json()["data"]
            assert data["text"] == "开展生态监测。"
            assert data["notes"][0]["teachers"][0]["evidence"] == "黄河流域生态监测"
            assert (await http.post(url)).json()["data"] == data
            assert dm._ask.await_count == 2
            item, = (await http.get(history)).json()["data"]["items"]
            assert item["attachment_id"] == aid and item["last_page"] == 1
            assert (await http.post(url + "?page=2")).status_code == 400
            assert (await http.post("/api/v1/attachments/unknown/teacher-notes")).status_code == 404
            from datetime import datetime, timezone
            async with factory.begin() as session:
                attachment = await session.get(Attachment, aid)
                attachment.expires_at = datetime.now(timezone.utc)
                attachment.full_text = None
                attachment.status = "expired"
            entry = f"{history}/{aid}"
            assert (await http.get(source)).status_code == 404
            assert (await http.get(history)).json()["data"]["items"][0]["expired"]
            assert (await http.get(entry)).json()["data"]["1"] == data
            from app.modules.auth.deps import require_current_user
            monkeypatch.setitem(app.dependency_overrides, require_current_user, lambda: SimpleNamespace(user_id="other"))
            assert (await http.get(history)).json()["data"]["items"] == []
            assert (await http.get(entry)).status_code == 404
            assert (await http.delete(entry)).status_code == 204
            monkeypatch.delitem(app.dependency_overrides, require_current_user)
            assert (await http.get(entry)).status_code == 200
            assert (await http.delete(entry)).status_code == 204
            assert (await http.get(entry)).status_code == 404
            http.cookies.clear()
            assert (await http.post(url)).status_code == 401

    run_postgres(check)


def test_document_reader_keeps_text_after_50000_characters(run_postgres, monkeypatch, tmp_path):
    from io import BytesIO
    from starlette.datastructures import UploadFile
    from app.modules.attachment import service, worker
    from app.modules.attachment.models import Attachment

    async def check(_engine, factory):
        monkeypatch.setattr(worker, "AsyncSessionFactory", factory)
        monkeypatch.setattr(service, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(worker, "DATA_ROOT", tmp_path)
        body = "开展监测。\n" * 10000 + "最后的项目要求"
        for document in (True, False):
            async with factory() as session:
                data = await service.AttachmentService(session).upload(
                    "test-user", UploadFile(BytesIO(body.encode()), filename="long.txt"),
                    teacher_document=document,
                )
            assert await worker.process_attachment_job(SimpleNamespace(index_attachment=lambda *args: 1))
            async with factory() as session:
                row = await session.get(Attachment, data["attachment_id"])
                assert row.status == "ready"
                assert "".join(dm.pages(row.full_text)) == body

    run_postgres(check)
