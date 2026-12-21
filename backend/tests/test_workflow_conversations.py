from base64 import b64decode
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import select

from app.core.exceptions import AppError
from app.core.security import SlidingWindowRateLimiter
from app.infra.database import get_session
from app.main import app
from app.modules.attachment import service as attachment_service
from app.modules.attachment.models import Attachment
from app.modules.auth.models import User, UserSession
from app.modules.channel.schemas import ChannelCompany, ChannelSearchResult, CompanySource
from app.modules.conversation.models import ConversationTurn
from app.modules.image import router as image_router
from app.modules.team.schemas import TeamPlanOption, TeamPlanResult, TeamTaskState
from tests.test_ask_retry import client, event


PNG = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aFOcAAAAASUVORK5CYII=")


def test_workflow_conversation_round_trip_with_materials_and_follow_up(run_postgres, monkeypatch, tmp_path):
    role = {"role_id": 1, "name": "图像分割", "task": "制定分割方案", "query": "医学影像分割 13812345678"}
    seen_team = []
    seen_channel = []

    async def recommend(body, *, on_progress, planning):
        seen_team.append(planning)
        await on_progress({"kind": "planned", "roles": [role]})
        return TeamPlanResult(
            "insufficient", TeamTaskState(None, body.requirement, 1), [], "图像分割仍需补位。",
            roles=[role], gaps=[role], plans=[TeamPlanOption([], [role], "图像分割仍需补位。")],
        )

    async def search(body, *, planning):
        seen_channel.append(planning)
        if body.requirement == "模拟查询失败":
            raise AppError("TEST_CHANNEL_ERROR", "模拟渠道查询失败。", 503)
        return ChannelSearchResult(companies=[ChannelCompany(
            company_name="测试合作企业", business_scope="开放中试验证平台 test@example.com",
            sources=[CompanySource(title="公开来源", url="https://example.test/lead")],
        )])

    async def check(_engine, factory):
        async def session_dependency():
            async with factory() as session:
                yield session

        monkeypatch.setitem(app.dependency_overrides, get_session, session_dependency)
        monkeypatch.setattr(app.state, "team_service", SimpleNamespace(recommend_team=recommend), raising=False)
        monkeypatch.setattr(app.state, "channel_service", SimpleNamespace(search=search), raising=False)
        monkeypatch.setattr(app.state, "ask_limiter", SlidingWindowRateLimiter(30, 60), raising=False)
        monkeypatch.setattr(app.state, "channel_limiter", SlidingWindowRateLimiter(30, 60), raising=False)
        monkeypatch.setattr(attachment_service, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(image_router, "DATA_ROOT", tmp_path)

        async with client() as http:
            async def create(module):
                response = await http.post("/api/v1/conversations", json={"module": module})
                assert response.status_code == 200, response.text
                return response.json()["data"]["conversation_id"]

            ask_id = await create("ask")
            team_id = await create("team")
            channel_id = await create("channel")
            for module, conversation_id in (("ask", ask_id), ("team", team_id), ("channel", channel_id)):
                result = await http.get("/api/v1/conversations", params={"module": module} if module != "ask" else {})
                assert [item["conversation_id"] for item in result.json()["data"]] == [conversation_id]

            uploaded = await http.post("/api/v1/attachments", data={"conversation_id": team_id}, files={
                "file": ("项目需求.md", "需建立医学影像分割流程".encode(), "text/markdown"),
            })
            assert uploaded.status_code == 200, uploaded.text
            attachment_id = uploaded.json()["data"]["attachment_id"]
            picture = await http.post("/api/v1/images", files={"file": ("分工图.png", PNG, "image/png")})
            assert picture.status_code == 200, picture.text
            image = picture.json()["data"]

            request = {
                "requirement": "分配医学影像课题岗位", "conversation_id": team_id, "client_turn_id": str(uuid4()),
                "attachment_ids": [attachment_id], "image_ids": [image["image_id"]], "plan_count": 1,
            }
            not_ready = await http.post("/api/v1/team/recommend", json=request)
            assert not_ready.status_code == 409 and not_ready.json()["error"]["code"] == "ATTACHMENT_NOT_READY"
            async with factory.begin() as session:
                stored = await session.get(Attachment, attachment_id)
                stored.status = "ready"
                stored.full_text = "需建立医学影像分割流程"

            forbidden = await http.post("/api/v1/channel/search", json={"requirement": "分配医学影像课题岗位", "conversation_id": team_id})
            assert forbidden.status_code == 404
            wrong_attachment = await http.post("/api/v1/channel/search", json={
                "requirement": "查找合作单位", "conversation_id": channel_id, "attachment_ids": [attachment_id],
            })
            assert wrong_attachment.status_code == 404 and wrong_attachment.json()["error"]["code"] == "ATTACHMENT_NOT_FOUND"

            streamed = await http.post("/api/v1/team/recommend", json=request, headers={"Accept": "text/event-stream"})
            safe_roles = [{**role, "query": "医学影像分割 【手机隐藏】"}]
            assert event(streamed, "progress")["roles"] == safe_roles
            assert "13812345678" not in streamed.text
            planned = event(streamed, "done")
            assert planned["roles"] == safe_roles
            replay = await http.post("/api/v1/team/recommend", json=request)
            assert replay.json()["data"] == planned and len(seen_team) == 1
            assert "需建立医学影像分割流程" in seen_team[0].document
            assert seen_team[0].images and seen_team[0].images[0].startswith("data:image/png;base64,")

            team_detail = (await http.get(f"/api/v1/conversations/{team_id}")).json()["data"]
            first = team_detail["turns"][0]
            assert team_detail["module"] == "team" and first["workflow_result"]["plans"] == planned["plans"]
            assert first["attachments"] == [{"attachment_id": attachment_id, "filename": "项目需求.md"}]
            assert first["image_urls"] == [image["url"]]
            assert "count" not in first["workflow_input"] and planned["state"]["count"] == 1
            assert first["workflow_input"]["plan_count"] == 1 and "image_ids" not in first["workflow_input"]

            follow_up = await http.post("/api/v1/team/recommend", json={"requirement": "再补一位老师做验证", "conversation_id": team_id})
            assert follow_up.status_code == 200, follow_up.text
            assert [item.text for item in seen_team[-1].history][0] == request["requirement"]
            assert "图像分割仍需补位" in seen_team[-1].history[1].text
            assert seen_team[-1].images == [] and seen_team[-1].document == seen_team[0].document

            searched = await http.post("/api/v1/channel/search", json={
                "requirement": "找图像处理产业伙伴", "conversation_id": channel_id, "region": "甘肃", "image_ids": [image["image_id"]],
            })
            assert searched.status_code == 200, searched.text
            assert searched.json()["data"]["companies"][0]["business_scope"] == "开放中试验证平台 test@example.com"
            assert seen_channel[0].history == [] and seen_channel[0].images == seen_team[0].images
            failed = await http.post("/api/v1/channel/search", json={"requirement": "模拟查询失败", "conversation_id": channel_id})
            assert failed.status_code == 503
            channel_detail = (await http.get(f"/api/v1/conversations/{channel_id}")).json()["data"]
            assert channel_detail["turns"][0]["workflow_result"] == searched.json()["data"]
            assert "测试合作企业" in seen_channel[-1].history[1].text
            assert channel_detail["turns"][1]["answer"]["status"] == "failed"

            async with factory.begin() as session:
                session.add(User(user_id="other", username="other", display_name="另一账号", password_hash="unused"))
                await session.flush()
                session.add(UserSession(
                    user_id="other", token="other-workflow-session", expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                ))
            http.cookies.set("lzuask_session", "other-workflow-session")
            assert (await http.get("/api/v1/conversations", params={"module": "team"})).json()["data"] == []
            assert (await http.get(f"/api/v1/conversations/{team_id}")).status_code == 404
            foreign = await http.post("/api/v1/channel/search", json={"requirement": "尝试打开他人渠道", "conversation_id": channel_id})
            assert foreign.status_code == 404

        async with factory() as session:
            turns = (await session.scalars(select(ConversationTurn))).all()
            assert len(turns) == 4 and all(turn.attempt_expires_at is None for turn in turns)

    run_postgres(check)
