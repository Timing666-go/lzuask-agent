import asyncio
from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
from fastapi import UploadFile
from sqlalchemy import select, text, update

from app.core.config import settings
from app.infra.checkpointer import ask_thread_id
from app.infra.database import get_session
from app.infra.schema import ensure_schema
from app.main import app
from app.modules.admin import purge
from app.modules.ask.agent import tools as ask_tools
from app.modules.ask.agent.schemas import LzuAgentContext
from app.modules.admin.models import AdminAuditEvent
from app.modules.attachment import service as attachment_service
from app.modules.attachment import worker
from app.modules.attachment.models import Attachment, AttachmentEvent
from app.modules.auth.models import User
from app.modules.auth.service import AuthService
from app.modules.conversation.service import ConversationService
from app.modules.image.models import UploadedImage
from app.rag import pipeline

ADMIN_HEADERS = {"X-Admin-Action": "1", "Origin": "http://test.local"}
ADMIN = "/api/v1/admin"


async def _admin_fixture(factory, monkeypatch):
    monkeypatch.setattr(worker, "AsyncSessionFactory", factory)
    monkeypatch.setattr(ask_tools, "AsyncSessionFactory", factory)
    monkeypatch.setattr(settings.app, "admin_ui_origin", ADMIN_HEADERS["Origin"])
    async def session_dependency():
        async with factory() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_session, session_dependency)
    async with factory.begin() as session:
        await session.execute(update(User).where(User.user_id == "test-user").values(role="admin", must_change_password=True))


def _http(token=None, peer=("127.0.0.1", 123)):
    cookies = {"lzuask_session": token} if token else None
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=peer), base_url="http://test.local", cookies=cookies,
    )


def _data(response, status=200):
    assert response.status_code == status, response.text
    return response.json()["data"]


def test_admin_user_lifecycle_and_audit(run_postgres, monkeypatch):
    async def check(_engine, factory):
        await _admin_fixture(factory, monkeypatch)
        password = "member-initial-password"
        new_password = "member-updated-password"
        account = {"username": "Student", "display_name": "学生", "password": password}
        async with _http("test-session") as admin, _http() as member:
            assert (await member.get(f"{ADMIN}/overview")).status_code == 401
            assert (await member.get(f"{ADMIN}/readiness")).status_code == 401
            assert (await admin.post(f"{ADMIN}/users", json=account)).status_code == 403
            wrong_origin = {**ADMIN_HEADERS, "Origin": "http://different.local"}
            assert (await admin.post(f"{ADMIN}/users", headers=wrong_origin, json=account)).status_code == 403
            assert (await admin.post(f"{ADMIN}/users", headers=ADMIN_HEADERS,
                                     json={"username": "Student", "display_name": "学生"})).status_code == 400
            assert (await admin.post(f"{ADMIN}/users", headers=ADMIN_HEADERS,
                                     json={**account, "role": "admin", "password": "123456"})).status_code == 400

            result = await admin.post(f"{ADMIN}/users", headers=ADMIN_HEADERS, json=account)
            created = _data(result, 201)
            assert result.headers["cache-control"] == "no-store"
            assert password not in result.text
            user_id = created["user_id"]
            async with factory.begin() as session:
                user = await session.get(User, user_id)
                assert user.password_hash.startswith("$argon2") and not user.must_change_password
                user.must_change_password = True  # 模拟旧系统创建的账号。
            login = await member.post("/api/v1/auth/login", json={"username": "STUDENT", "password": password})
            assert _data(login)["role"] == "user" and _data(login)["must_change_password"]
            assert (await member.get("/api/v1/conversations")).status_code == 200
            assert (await member.get(f"{ADMIN}/users")).json()["error"]["code"] == "ADMIN_REQUIRED"
            assert (await member.get(f"{ADMIN}/readiness")).status_code == 403

            duplicate = await admin.post(f"{ADMIN}/users", headers=ADMIN_HEADERS,
                                         json={**account, "username": "student"})
            assert duplicate.status_code == 409
            assert _data(await admin.patch(f"{ADMIN}/users/{user_id}", headers=ADMIN_HEADERS,
                                          json={"display_name": "改名后的学生"}))["display_name"] == "改名后的学生"
            assert _data(await admin.get(f"{ADMIN}/users", params={"q": "Student"}))["total"] == 1
            last = await admin.delete(f"{ADMIN}/users/test-user", headers=ADMIN_HEADERS)
            assert last.json()["error"]["code"] == "LAST_ADMIN"

            reset_url = f"{ADMIN}/users/{user_id}/reset-password"
            assert (await member.post(reset_url, headers=ADMIN_HEADERS, json={"new_password": new_password})).status_code == 403
            assert (await admin.post(reset_url, headers=ADMIN_HEADERS)).status_code == 400
            assert (await admin.post(reset_url, headers=ADMIN_HEADERS, json={"new_password": "short"})).status_code == 400
            assert (await member.get("/api/v1/auth/me")).status_code == 200
            reset = await admin.post(reset_url, headers=ADMIN_HEADERS, json={"new_password": new_password})
            assert _data(reset)["user_id"] == user_id and new_password not in reset.text
            assert (await member.get("/api/v1/auth/me")).status_code == 401
            assert (await member.post("/api/v1/auth/login", json={"username": "Student", "password": password})).status_code == 401
            assert _data(await member.post("/api/v1/auth/login", json={
                "username": "Student", "password": new_password,
            }))["user_id"] == user_id
            assert (await member.get("/api/v1/conversations")).status_code == 200
            assert _data(await admin.delete(f"{ADMIN}/users/{user_id}", headers=ADMIN_HEADERS))["status"] == "deleted"
            assert (await member.post("/api/v1/auth/login", json={
                "username": "Student", "password": new_password,
            })).status_code == 401
            assert _data(await admin.post(f"{ADMIN}/users/{user_id}/restore", headers=ADMIN_HEADERS))["status"] == "disabled"
            audit_response = await admin.get(f"{ADMIN}/audit", params={"target_id": user_id})
            actions = {event["action"] for event in _data(audit_response)["items"]}
            assert actions == {"user.create", "user.update", "user.reset_password", "user.delete", "user.restore"}
            assert password not in audit_response.text and new_password not in audit_response.text

    run_postgres(check)


def test_admin_attachment_timeline_retry_and_purge(run_postgres, monkeypatch, tmp_path):
    async def check(_engine, factory):
        await _admin_fixture(factory, monkeypatch)
        monkeypatch.setattr(worker, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(attachment_service, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(purge, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(purge, "AsyncSessionFactory", factory)
        indexed = set()
        deleted_threads = []

        def index_attachment(_uid, key, _name, _text):
            indexed.add(key)
            return 1

        def delete_indexes(keys):
            indexed.difference_update(keys)

        async def delete_thread(thread_id):
            deleted_threads.append(thread_id)

        attachment_pipeline = SimpleNamespace(
            index_attachment=index_attachment, delete_attachment_indexes=delete_indexes,
        )
        async with _http("test-session") as admin:
            created = _data(await admin.post(f"{ADMIN}/users", headers=ADMIN_HEADERS,
                                            json={"username": "owner", "display_name": "附件所有人", "password": "owner-test-password"}), 201)
            owner = created["user_id"]
            async with factory() as session:
                conv = (await ConversationService(session).create_conversation(owner))["conversation_id"]
                upload = await attachment_service.AttachmentService(session).upload(
                    owner, UploadFile(BytesIO(b"Test document for the worker"), filename="note.txt"), conv, "upload-local",
                )
            att_id = upload["attachment_id"]
            async with factory.begin() as session:
                await session.execute(update(Attachment).where(Attachment.attachment_id == att_id).values(
                    status="failed", phase="failed", job_attempts=3, error_message="前次解析失败",
                ))
            retry_url = f"{ADMIN}/attachments/{att_id}/retry"
            retried = _data(await admin.post(retry_url, headers=ADMIN_HEADERS), 202)
            assert retried["attempts"] == 3 and retried["phase"] == "queued"
            grouped = _data(await admin.get(f"{ADMIN}/attachments", params={"phase": "in_progress"}))
            assert [item["attachment_id"] for item in grouped["items"]] == [att_id]
            assert (await admin.post(retry_url, headers=ADMIN_HEADERS)).status_code == 409
            assert await worker.process_attachment_job(attachment_pipeline)
            detail = _data(await admin.get(f"{ADMIN}/attachments/{att_id}"))
            assert detail["attachment"]["phase"] == "ready"
            assert [event["phase"] for event in detail["events"]] == ["ready", "indexing", "parsing", "queued", "queued"]
            assert detail["events"][0]["duration_ms"] >= 0
            assert detail["logs_url"].startswith("/ops/d/lzuask-logs/")
            assert "var-attempt=4" in detail["events"][0]["logs_url"]
            assert indexed == {f"{att_id}:4"}
            assert _data(await admin.get(f"{ADMIN}/attachments", params={"phase": "ready", "q": "note"}))["total"] == 1
            assert _data(await admin.get(f"{ADMIN}/attachments", params={"phase": "in_progress"}))["total"] == 0
            assert _data(await admin.get(f"{ADMIN}/overview"))["attachment_counts"]["ready"] == 1

            async with factory() as session:
                old = await attachment_service.AttachmentService(session).upload(
                    owner, UploadFile(BytesIO(b"old index"), filename="old.txt"),
                )
            old_id = old["attachment_id"]
            async with factory.begin() as session:
                previous = await session.get(Attachment, old_id)
                previous.status = "ready"
                previous.phase = None
                previous.full_text = "旧版原文"
            retriever = SimpleNamespace(retrieve_attachments=AsyncMock(return_value=[]))
            context = LzuAgentContext(owner, conv, retriever=retriever, attachment_ids=[att_id, old_id])
            answer = await ask_tools.search_user_attachments.coroutine(
                "资料", SimpleNamespace(context=context),
            )
            assert set(retriever.retrieve_attachments.await_args.kwargs["attachment_ids"]) == {old_id, f"{att_id}:4"}
            assert "旧版原文" in answer

            image = tmp_path / "uploads" / "images" / "fixture.png"
            image.parent.mkdir(parents=True)
            image.write_bytes(b"image fixture")
            async with factory.begin() as session:
                session.add(UploadedImage(
                    image_id="test-img", user_id=owner, filename=image.name, content_type="image/png",
                    bytes_size=13, file_path=str(image),
                ))
                attachment = await session.get(Attachment, att_id)
                document = attachment.file_path

            async with factory() as session:
                conversations = ConversationService(session)
                owned, existing = await conversations.lock_turn(
                    owner, conv, client_turn_id=None, turn_id=None, turn_index=None,
                )
                turn = await conversations.start_turn(
                    owned, existing, client_turn_id=None, insertion_index=None,
                    question="正在处理的问答", college="", image_urls=[], attachments=[], snapshot={},
                )

            confirm = f"{ADMIN}/users/{owner}/purge"
            assert (await admin.post(confirm, headers=ADMIN_HEADERS, json={"confirm_username": "owner"})).status_code == 409
            _data(await admin.delete(f"{ADMIN}/users/{owner}", headers=ADMIN_HEADERS))
            assert (await admin.post(confirm, headers=ADMIN_HEADERS, json={"confirm_username": "wrong"})).status_code == 409
            purging = _data(await admin.post(confirm, headers=ADMIN_HEADERS, json={"confirm_username": "owner"}), 202)
            assert purging["status"] == "purging"
            pointer = SimpleNamespace(adelete_thread=delete_thread)
            assert not await purge.purge_one_account(pointer)
            assert await worker.process_attachment_job(attachment_pipeline)
            assert await worker.process_attachment_job(attachment_pipeline)
            assert indexed == set()
            assert not await purge.purge_one_account(pointer)
            async with factory() as session:
                assert await ConversationService(session).finish_turn(
                    conv, turn.id, turn.attempt_id, status="answered", answer_text="已完成",
                )
            assert await purge.purge_one_account(pointer)
            assert not image.exists() and not (tmp_path / document).exists()
            assert deleted_threads == [ask_thread_id(conv), conv]
            assert (await admin.get(f"{ADMIN}/users/{owner}")).status_code == 404
            async with factory() as session:
                assert await session.get(Attachment, att_id) is None
                assert await session.scalar(select(AttachmentEvent).where(AttachmentEvent.attachment_id == att_id)) is None
                assert await session.scalar(select(AdminAuditEvent).where(
                    AdminAuditEvent.target_id == owner, AdminAuditEvent.action == "user.purge_completed",
                ))

    run_postgres(check)


def test_metrics_endpoint_keeps_scrape_local():
    async def check():
        async with _http() as local, _http(peer=("203.0.113.10", 123)) as remote:
            await local.get("/healthz")
            result = await local.get("/metrics")
            assert result.status_code == 200 and "lzuask_http_requests_total" in result.text
            assert 'lzuask_http_requests_total{method="GET",route="/healthz",status="200"}' in result.text
            assert "lzuask_db_connections_capacity" in result.text
            assert (await remote.get("/metrics")).status_code == 403

    asyncio.run(check())


def test_schema_keeps_existing_accounts_and_sessions(run_postgres):
    async def check(engine, factory):
        async with engine.begin() as conn:
            await conn.execute(text("ALTER TABLE users DROP COLUMN role, DROP COLUMN status, DROP COLUMN deleted_at, DROP COLUMN purge_retry_at"))
            await conn.execute(text("""
                ALTER TABLE attachments DROP COLUMN job_attempts, DROP COLUMN job_lease_until,
                    DROP COLUMN index_key, DROP COLUMN cleaned_at, DROP COLUMN phase,
                    DROP COLUMN next_attempt_at, DROP COLUMN retry_base_attempt
            """))
        await ensure_schema(engine)
        await ensure_schema(engine)
        async with factory() as session:
            user = await session.get(User, "test-user")
            assert user.username == "test-user" and user.password_hash == "unused"
            assert user.role == "user" and user.status == "active"
            assert (await AuthService(session).get_user_by_token("test-session")).user_id == user.user_id

    run_postgres(check)


def test_attachment_worker_retries_transient_errors_but_not_oversized_chunks(run_postgres, monkeypatch, tmp_path):
    async def check(_engine, factory):
        monkeypatch.setattr(worker, "AsyncSessionFactory", factory)
        store = Mock(collection_name="unused")
        store.client.has_collection.return_value = False
        attachment_pipeline = pipeline.AttachmentRAGPipeline(store)
        monkeypatch.setattr(worker, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(attachment_service, "DATA_ROOT", tmp_path)

        image_data = "data:image/png;base64," + "A" * 120_000
        raw = f"![实验图]({image_data})\n图注仍可检索\n" + "学" * 1600

        async def upload():
            async with factory() as session:
                result = await attachment_service.AttachmentService(session).upload(
                    "test-user", UploadFile(BytesIO(raw.encode()), filename="note.md"),
                )
                return result["attachment_id"]

        async def status(attachment_id):
            async with factory() as session:
                attachment = await session.get(Attachment, attachment_id)
                event = await session.scalar(select(AttachmentEvent).where(
                    AttachmentEvent.attachment_id == attachment_id,
                ).order_by(AttachmentEvent.id.desc()).limit(1))
                return attachment, event

        with monkeypatch.context() as patch:
            patch.setattr(pipeline, "_MILVUS_MAX_TEXT_BYTES", 20)
            oversized_id = await upload()
            assert await worker.process_attachment_job(attachment_pipeline)
        oversized, event = await status(oversized_id)
        assert oversized.status == oversized.phase == "failed" and oversized.job_attempts == 1
        assert oversized.next_attempt_at is None and oversized.job_lease_until is None
        assert event.code == "INDEX_TEXT_TOO_LONG" and "20 字节" in oversized.error_message
        assert not store.mock_calls

        interrupted_id = await upload()
        store.add_documents.side_effect = TimeoutError()
        assert await worker.process_attachment_job(attachment_pipeline)
        interrupted, event = await status(interrupted_id)
        assert interrupted.phase == "retry_wait" and event.code == "INDEX_FAILED"
        assert interrupted.next_attempt_at is not None
        async with factory.begin() as session:
            await session.execute(update(Attachment).where(Attachment.attachment_id == interrupted_id).values(
                next_attempt_at=datetime.now(timezone.utc) - timedelta(seconds=1),
            ))
        store.add_documents.side_effect = None
        assert await worker.process_attachment_job(attachment_pipeline)
        recovered, _ = await status(interrupted_id)
        assert recovered.status == "ready" and recovered.job_attempts == 2
        assert recovered.full_text == raw.replace(image_data, "[内嵌图片]")
        docs = store.add_documents.call_args.args[0]
        assert len(docs) > 2 and all(len(doc.page_content.encode()) < 2000 for doc in docs)

        restarted_id = await upload()
        abandoned, expired = await worker._claim_job()
        assert abandoned.attachment_id == restarted_id and not expired
        async with factory.begin() as session:
            await session.execute(update(Attachment).where(Attachment.attachment_id == restarted_id).values(
                job_lease_until=datetime.now(timezone.utc) - timedelta(seconds=1),
            ))
        assert not await worker._update_job(abandoned, status="ready", phase="ready")
        assert await worker.process_attachment_job(attachment_pipeline)
        restarted, _ = await status(restarted_id)
        assert restarted.status == "ready" and restarted.index_key == f"{restarted_id}:2"

    run_postgres(check)
