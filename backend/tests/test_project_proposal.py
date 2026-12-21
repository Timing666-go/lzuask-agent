import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import select

from app.core.agent_runtime import skill
from app.core.security import SlidingWindowRateLimiter
from app.infra.database import get_session
from app.main import app
from app.modules.attachment.models import Attachment
from app.modules.auth.models import User, UserSession
from app.modules.channel.schemas import ChannelSearchResult
from app.modules.conversation.models import Conversation, ConversationTurn
from app.modules.memory import extraction, worker
from app.modules.memory.service import read_profile
from app.modules.proposal.generator import ProposalGenerator, ProposalMaterial, Review, WritingPlan
from app.modules.project import router as project_router
from app.modules.project.planner import ProjectPlan
from app.modules.proposal.schemas import SECTION_TITLES, Outline, OutlineItem, ProposalContent, ProposalInput, ProposalSection
from app.modules.team.schemas import TeamPlanOption, TeamPlanResult, TeamTaskState
from tests.test_ask_retry import client
from tests.test_user_memory import FakeExtractor, candidate


def _content(title, evidence_id):
    return ProposalContent(title=title, sections=[ProposalSection(
        section_id=key, markdown=f"{heading}正文。", evidence_ids=[evidence_id],
    ) for key, heading in SECTION_TITLES.items()])


def test_bookmark_handoff_proposal_replay_and_concurrent_edit(run_postgres, monkeypatch):
    async def check(_engine, factory):
        async def session_dependency():
            async with factory() as session:
                yield session

        started = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def generate(user_id, inputs, project, materials, *, outline, profile, emit=None):
            if emit:
                await emit("progress", {"stage": "generate"})
                await emit("delta", {"section_id": "s1", "text": "本次", "reset": True})
            assert user_id == "test-user"
            assert project and project.evidence_id == "P1" and project.source_revision == 1
            assert "已截止" in project.excerpt and "上海市" in project.excerpt
            assert [(item.attachment_id, item.index_key) for item in materials] == [("att-first", "att-first:3"), ("att-second", "att-second:2")]
            calls.append(inputs.brief)
            if len(calls) == 2:
                started.set()
                await release.wait()
            return ProposalContent(title=f"智能储能方案 {len(calls)}", sections=[ProposalSection(
                section_id=f"s{i}", heading=item.title, markdown="已确认正文，联系人13812345678", evidence_ids=["P1"]
            ) for i,item in enumerate(outline.sections, 1)]), [project]

        monkeypatch.setitem(app.dependency_overrides, get_session, session_dependency)
        monkeypatch.setattr(app.state, "proposal_generator", SimpleNamespace(generate=generate), raising=False)
        monkeypatch.setattr(app.state, "ask_limiter", SlidingWindowRateLimiter(40, 60), raising=False)

        async with client() as http:
            found = await http.get("/api/v1/projects", params={"q": "智能储能", "kind": "program_guide"})
            assert found.status_code == 200, found.text
            item = found.json()["data"]["items"][0]
            assert item["source_url"].startswith("https://www.shanghai.gov.cn/") and item["status"] == "closed"
            project_id = item["project_id"]
            for _ in range(2):
                assert (await http.put(f"/api/v1/projects/{project_id}/bookmark")).status_code == 204
            bookmarked = (await http.get("/api/v1/projects", params={"saved_only": "true"})).json()["data"]
            assert bookmarked["saved_count"] == 1 and bookmarked["items"][0]["project_id"] == project_id

            created = await http.post("/api/v1/conversations", json={"module": "proposal", "title": "储能讨论稿"})
            assert created.status_code == 200, created.text
            conv_id = created.json()["data"]["conversation_id"]
            async with factory.begin() as session:
                for ident, index_key in (("att-first", "att-first:3"), ("att-second", "att-second:2")):
                    session.add(Attachment(
                        attachment_id=ident, user_id="test-user", conversation_id=conv_id,
                        filename=f"{ident}.md", file_path="", status="ready", full_text="参考资料",
                        index_key=index_key, expires_at=datetime.now(timezone.utc) + timedelta(days=1),
                    ))
            url = f"/api/v1/proposals/{conv_id}"
            request = {"brief": "拟一份智能储能技术验证方案", "project_id": project_id, "project_revision": 1,
                       "attachment_ids": ["att-first", "att-second"], "client_turn_id": str(uuid4())}
            assert (await http.post(f"{url}/generate", json=request)).status_code == 400
            plan_payload = {k: v for k, v in request.items() if k != "client_turn_id"}
            plan_payload["requested_titles"] = ["需求", "技术路线"]
            stale = await http.post(f"{url}/outline", json={**plan_payload, "project_revision": 99})
            assert stale.status_code == 409 and stale.json()["error"]["code"] == "PROJECT_UPDATED"
            assert (await http.post(f"{url}/outline", json={**plan_payload, "requested_titles":["章"]*9})).status_code == 400
            proposed = (await http.post(f"{url}/outline", json=plan_payload)).json()["data"]
            assert proposed["sections"] == [{"title": t, "point": ""} for t in plan_payload["requested_titles"]]
            assert not calls
            chapters = [{"title":"验收","point":"列交付要求"}, *reversed(proposed["sections"])]
            saved = (await http.patch(f"{url}/outline", json={"outline_token":proposed["outline_token"],
                                                               "sections": chapters})).json()["data"]
            assert (await http.get(url)).json()["data"]["outline"] == saved
            request = {"outline_token": saved["outline_token"], "sections": chapters, "client_turn_id":str(uuid4())}
            assert (await http.post(f"{url}/generate", json={**request, "outline_token":proposed["outline_token"]})).status_code == 409
            first = await http.post(f"{url}/generate", json=request, headers={"Accept": "text/event-stream"})
            assert first.status_code == 200, first.text
            assert [line for line in first.text.splitlines() if line.startswith("event:")] == [
                "event: progress", "event: delta", "event: done",
            ]
            draft = json.loads(first.text.split("event: done\ndata: ")[1])["draft"]
            assert all(p["markdown"] == "已确认正文，联系人【手机隐藏】" for p in draft["sections"])
            assert [p["heading"] for p in draft["sections"]] == [c["title"] for c in chapters]
            assert draft["revision"] == 1 and draft["inputs"]["project_id"] == project_id and len(draft["attachments"]) == 2
            replay = await http.post(f"{url}/generate", json=request)
            assert replay.json()["data"]["draft"] == draft and len(calls) == 1

            plan2 = (await http.post(f"{url}/outline", json={**plan_payload, "base_revision":1})).json()["data"]
            slower = asyncio.create_task(http.post(f"{url}/generate", json={
                **request, "outline_token": plan2["outline_token"], "client_turn_id": str(uuid4()),
            }))
            await asyncio.wait_for(started.wait(), timeout=3)
            try:
                edit = await http.patch(url, json={"base_revision": 1, "title": "用户保留的改稿", "sections": draft["sections"]})
                assert edit.status_code == 200, edit.text
                assert edit.json()["data"]["current_revision"] == 2
            finally:
                release.set()
            late = await slower
            assert late.status_code == 200, late.text
            assert late.json()["data"]["draft"]["revision"] == 3 and late.json()["data"]["current_revision"] == 2
            reopened = (await http.get(url)).json()["data"]
            assert reopened["draft"]["title"] == "用户保留的改稿" and len(reopened["versions"]) == 3
            conflict = await http.patch(url, json={"base_revision": 1, "title": "过期的编辑", "sections": draft["sections"]})
            assert conflict.status_code == 409

            async with factory.begin() as session:
                session.add(User(user_id="other-project-user", username="other-project-user", display_name="另一账号", password_hash="unused"))
                await session.flush()
                session.add(UserSession(user_id="other-project-user", token="other-project-session",
                                        expires_at=datetime.now(timezone.utc) + timedelta(hours=1)))
            http.cookies.set("lzuask_session", "other-project-session")
            assert (await http.get(url)).status_code == 404
            assert (await http.get("/api/v1/projects", params={"saved_only": "true"})).json()["data"]["items"] == []

    run_postgres(check)


def test_proposal_retrieves_a_late_requirement_by_attachment_index():
    async def check():
        writing, review_rules = skill("proposal-writing"), skill("proposal-review")

        def check_stage(messages, *, reviewing=False):
            # 查看模型实际收到的系统指令，避免技能只注册了名字或两个阶段互相干扰。
            system = messages[0].text
            assert system.count(writing) == int(not reviewing)
            assert system.count(review_rules) == int(reviewing)
            assert "description:" not in system

        async def retrieve(query, user_id, ids, top_k):
            assert user_id == "account" and ids == ["att-guide:4"]
            if "验收" in query:
                return [SimpleNamespace(attachment_id="att-guide:4", content="尾页要求于现场完成三轮连续运行验收。")]
            return []

        async def plan(messages, **kwargs):
            check_stage(messages)
            assert "尾页要求于现场完成三轮连续运行验收" in messages[-1].text
            return WritingPlan(sections=[OutlineItem(title=t) for t in ["背景", "验证", "交付"]])

        async def review(messages, **kwargs):
            check_stage(messages, reviewing=True)
            assert "尾页要求于现场完成三轮连续运行验收" in messages[-1].text
            return Review(issues=[{"section_id": "s3", "correction": "补充三轮验收要求"}])

        events = []
        async def emit(kind, payload):
            events.append((kind, payload))

        def writer(name, data):
            async def stream(messages, config):
                check_stage(messages)
                if name == "Revisions":
                    assert "第3章正文。" in messages[-1].text
                    assert "第1章正文。" not in messages[-1].text
                raw = json.dumps(data, ensure_ascii=False)
                for start in range(0, len(raw), 3):
                    yield SimpleNamespace(tool_call_chunks=[{
                        "name": name if start == 0 else None, "args": raw[start:start+3], "index": 0,
                    }])
            return SimpleNamespace(astream=stream)

        generator = ProposalGenerator.__new__(ProposalGenerator)
        generator.retriever = SimpleNamespace(retrieve_attachments=retrieve)
        generator.planner = SimpleNamespace(ainvoke=plan)
        generator.reviewer = SimpleNamespace(ainvoke=review)
        part_data = [{"section_id":f"s{i}", "markdown":f"第{i}章正文。", "evidence_ids":["M1"]} for i in range(1,4)]
        generator.writer = writer("ProposalContent", {"title":"验证方案", "sections":part_data})
        from app.modules.memory.context import MemorySelection
        outline = await generator.plan("account", ProposalInput(brief="测试"), None,
            [ProposalMaterial("att-guide", "指南.pdf", "att-guide:4", "材料")], profile=MemorySelection())
        # 真实模型有时把未要求修改的章节一起发回。预览与最终稿都只能更新审核命中的章。
        generator.reviser = writer("Revisions", {"sections": [
            {"section_id": "s1", "markdown": "不应覆盖原有背景", "evidence_ids": []},
            {"section_id": "s3", "markdown": "现场三轮连续运行验收", "evidence_ids": ["M1"]},
        ]})
        content, sources = await generator.generate(
            "account", ProposalInput(brief="拟一份储能中试方案"), None,
            [ProposalMaterial("att-guide", "长指南.pdf", "att-guide:4", "开头" * 1200)], outline=outline, emit=emit,
        )
        assert [data["stage"] for kind, data in events if kind == "progress"] == [
            "generate", "reflection", "revise", "finalize",
        ]
        bodies = {}
        for kind, data in events:
            if kind == "delta":
                key = data["section_id"]
                bodies[key] = ("" if data["reset"] else bodies[key]) + data["text"]
        assert bodies == {part.section_id: part.markdown for part in content.sections}
        assert "不应覆盖原有背景" not in str(events)
        assert bodies["s1"] == "第1章正文。"
        assert bodies["s3"] == "现场三轮连续运行验收"
        assert content.title == "验证方案" and sources[0].attachment_id == "att-guide"

        async def approved(*args, **kwargs):
            return Review(issues=[])
        generator.reviewer = SimpleNamespace(ainvoke=approved)
        generator.reviser = None  # 审查已通过，不应再次调用修订模型。
        good = generator.writer
        broken = writer("ProposalContent", {"title": "半成稿", "sections": []})
        writers = iter((broken, good))
        generator.writer = SimpleNamespace(astream=lambda *args, **kwargs: next(writers).astream(*args, **kwargs))
        events.clear()
        approved_content, _ = await generator.generate(
            "account", ProposalInput(brief="拟一份储能中试方案"), None,
            [ProposalMaterial("att-guide", "长指南.pdf", "att-guide:4", "开头" * 1200)], outline=outline, emit=emit,
        )
        assert [p.heading for p in approved_content.sections] == ["背景", "验证", "交付"]
        assert [data["stage"] for kind, data in events if kind == "progress"] == [
            "generate", "regenerate", "reflection", "finalize",
        ]

    asyncio.run(check())


def test_workflows_write_and_read_the_same_account_profile(run_postgres, monkeypatch):
    team_text = "我是计算机学生。我的主攻方向是管理研究。这次组一个临时的图像处理项目团队。"
    channel_text = "我也长期做智能储能。校企合作我平时优先西北，这次只找江苏的企业。"
    project_text = "我通常优先企业揭榜挂帅项目。"
    proposal_brief = "我长期做桥梁监测。"
    proposal_requirements = "平时合作倾向成果转化。"
    proposal_text = proposal_brief + "\n" + proposal_requirements
    async def plan_query(query):
        return ProjectPlan(kind="enterprise_challenge")

    monkeypatch.setattr(project_router, "plan_query", plan_query)
    model = FakeExtractor({
        team_text: [
            candidate("academic_role", ["学生"], "我是计算机学生"),
            candidate("research_topic", ["管理研究"], "我的主攻方向是管理研究"),
            candidate("research_topic", ["图像处理"], "这次组一个临时的图像处理项目团队"),
        ],
        channel_text: [
            candidate("research_topic", ["智能储能"], "我也长期做智能储能"),
            candidate("preferred_region", ["西北"], "校企合作我平时优先西北"),
        ],
        project_text: [candidate("project_preference", ["企业揭榜挂帅项目"], project_text)],
        proposal_text: [
            candidate("research_topic", ["桥梁监测"], "我长期做桥梁监测"),
            candidate("cooperation_mode", ["成果转化"], "平时合作倾向成果转化"),
        ],
    })
    monkeypatch.setattr(extraction, "_extractor", lambda: model)

    async def review(messages):
        proposed = json.loads(messages[-1].text)["候选"]
        assert all(item["field"] != "academic_role" for item in proposed)
        return {"accepted": [item["id"] for item in proposed if "图像处理" not in item["values"]]}

    monkeypatch.setattr(extraction, "_workflow_reviewer", lambda: SimpleNamespace(ainvoke=review))

    async def check(_engine, factory):
        async def session_dependency():
            async with factory() as session:
                yield session

        team_planning = []

        async def recommend(body, *, on_progress, planning):
            team_planning.append(planning)
            return TeamPlanResult("insufficient", TeamTaskState(None, body.requirement, 1), [], "待补位。",
                                  plans=[TeamPlanOption([], [], "待补位。")])

        async def search(body, *, planning):
            assert body.region == "江苏"
            assert "管理研究" in planning.messages("制定检索计划", body.requirement)[-1].text
            return ChannelSearchResult(companies=[])

        async def generate(user_id, inputs, project, materials, *, outline, profile):
            fields = {(item.field, item.value) for item in profile.profile}
            assert ("research_topic", "智能储能") in fields
            assert ("project_preference", "企业揭榜挂帅项目") in fields
            assert all(field != "preferred_region" for field, _ in fields)
            return ProposalContent(title="科研合作方案", sections=[ProposalSection(
                section_id="s1", heading=outline.sections[0].title, markdown="分工内容", evidence_ids=["P1"],
            )]), [project]

        monkeypatch.setitem(app.dependency_overrides, get_session, session_dependency)
        monkeypatch.setattr(app.state, "ask_limiter", SlidingWindowRateLimiter(40, 60), raising=False)
        monkeypatch.setattr(app.state, "channel_limiter", SlidingWindowRateLimiter(40, 60), raising=False)
        monkeypatch.setattr(app.state, "team_service", SimpleNamespace(recommend_team=recommend), raising=False)
        monkeypatch.setattr(app.state, "channel_service", SimpleNamespace(search=search), raising=False)
        monkeypatch.setattr(app.state, "proposal_generator", SimpleNamespace(generate=generate), raising=False)

        async with client() as http:
            async def create(module):
                response = await http.post("/api/v1/conversations", json={"module": module})
                assert response.status_code == 200, response.text
                return response.json()["data"]["conversation_id"]

            team_id = await create("team")
            assert (await http.post("/api/v1/team/recommend", json={
                "conversation_id": team_id, "requirement": team_text,
            })).status_code == 200
            assert await worker.process_one_memory_job(factory)

            listing = await http.get("/api/v1/projects")
            assert listing.json()["data"]["items"][0]["project_id"] == "lzu-lanfa-cooperation-2024"
            assert not await worker.process_one_memory_job(factory)

            assert (await http.post("/api/v1/channel/search", json={
                "conversation_id": await create("channel"), "requirement": channel_text, "region": "江苏",
            })).status_code == 200
            assert await worker.process_one_memory_job(factory)

            project_query = {"q": project_text, "client_turn_id": str(uuid4())}
            for _ in range(2):
                assert (await http.post("/api/v1/projects/search", json=project_query)).status_code == 200
            assert await worker.process_one_memory_job(factory)
            assert not await worker.process_one_memory_job(factory)

            ranked = await http.get("/api/v1/projects", params={"q": "智能储能"})
            assert ranked.json()["data"]["items"][0]["kind"] == "enterprise_challenge"
            found = await http.get("/api/v1/projects", params={"q": "智能储能", "kind": "program_guide"})
            project = found.json()["data"]["items"][0]
            proposal_id = await create("proposal")
            handoff = f"围绕「{project['title']}」起草一份科研合作对接方案。"
            prepared = await http.post(f"/api/v1/proposals/{proposal_id}/outline", json={
                "brief": handoff + proposal_brief, "writing_requirements": proposal_requirements, "project_id": project["project_id"],
                "project_revision": project["source_revision"], "requested_titles": ["分工"],
            })
            ready = prepared.json()["data"]
            generated = await http.post(f"/api/v1/proposals/{proposal_id}/generate", json={
                "outline_token": ready["outline_token"], "sections": ready["sections"], "client_turn_id": str(uuid4())})
            assert generated.status_code == 200, generated.text
            assert await worker.process_one_memory_job(factory)

            assert (await http.post("/api/v1/team/recommend", json={
                "conversation_id": await create("team"), "requirement": "本轮不要参考我的记忆。请帮我安排科研分工。",
            })).status_code == 200
            assert not team_planning[-1].profile.profile
            assert not await worker.process_one_memory_job(factory)

            async with factory.begin() as session:
                session.add(User(user_id="other-profile", username="other-profile", display_name="另一账号", password_hash="unused"))
                await session.flush()
                session.add(UserSession(user_id="other-profile", token="other-profile-session",
                                        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5)))
            http.cookies.set("lzuask_session", "other-profile-session")
            unpersonalized = await http.get("/api/v1/projects", params={"q": "智能储能"})
            assert unpersonalized.json()["data"]["items"][0]["kind"] == "program_guide"

        assert model.seen == [team_text, channel_text, project_text, proposal_text]
        async with factory() as session:
            items = await read_profile(session, "test-user")
            assert {(item.field, item.value) for item in items} == {
                ("research_topic", "管理研究"), ("research_topic", "智能储能"), ("research_topic", "桥梁监测"),
                ("preferred_region", "西北"), ("cooperation_mode", "成果转化"), ("project_preference", "企业揭榜挂帅项目"),
            }
            sources = (await session.scalars(select(Conversation.module).join(ConversationTurn).where(
                ConversationTurn.id.in_([source for item in items for source in item.source_turn_ids]),
            ))).all()
            assert set(sources) == {"team", "channel", "project", "proposal"}

    run_postgres(check)


def test_project_natural_query_uses_current_topics_and_keeps_filters(run_postgres):
    from app.modules.memory.service import consolidate
    from app.modules.memory.schemas import MemorySource
    from app.modules.project.service import search_projects

    async def check(_engine, factory):
        async with factory.begin() as session:
            async def search(plan):
                return await search_projects(session, "test-user", query="按我的研究方向推荐项目",
                                             kind=None, saved_only=False, limit=20, offset=0, plan=plan)
            empty = await search(ProjectPlan(use_topics=True))
            assert not empty.items and empty.notice
            await consolidate(session, "test-user", MemorySource(datetime.now(timezone.utc), None), [
                candidate("research_topic", ["智能储能"], "智能储能"),
            ])
            assert (await search(ProjectPlan(use_topics=True))).items
            open_result = await search(ProjectPlan(use_topics=True, open_only=True))
            assert all(item.status == "open" for item in open_result.items)
            expanded = await search(ProjectPlan(terms=["测试未收录词"], alternatives=["智能储能"]))
            assert expanded.items and expanded.notice
            assert not (await search(ProjectPlan(use_topics=True, ignore_profile=True))).items
            national = await search(ProjectPlan(national_only=True))
            assert not national.items and "国家级" in national.notice
    run_postgres(check)


def test_planning_notes_are_not_limited_to_six_document_sections():
    questions = [f"待核实条件{i}" for i in range(7)]
    plan = WritingPlan(sections=[OutlineItem(title="目标")], unknowns=questions)
    assert plan.unknowns == questions



def test_initial_proposal_repairs_only_invalid_sections():
    calls = []

    def writer(name, sections):
        async def stream(messages, config):
            calls.append(name)
            data = {"sections": sections}
            if name == "ProposalContent":
                data["title"] = "方案"
            else:
                assert "s2" in messages[0].text and "s3" in messages[0].text
                assert "保留原文" not in messages[-1].text
            yield SimpleNamespace(tool_call_chunks=[{"name": name, "args": json.dumps(data)}])
        return SimpleNamespace(astream=stream)

    async def review(messages, **kwargs):
        calls.append("Review")
        if calls.count("Review") == 1:
            return {}
        assert "保留原文" in messages[-1].text and "修复正文" in messages[-1].text
        assert "无效引用" not in messages[-1].text
        return Review(issues=[])

    gen = ProposalGenerator.__new__(ProposalGenerator)
    gen.writer = writer("ProposalContent", [
        {"section_id": "s1", "markdown": "保留原文"},
        {"section_id": "s2", "markdown": ""},
        {"section_id": "s3", "markdown": "无效引用", "evidence_ids": ["M999"]},
    ])
    gen.reviser = writer("Revisions", [
        {"section_id": "s3", "markdown": "修复引用"},
        {"section_id": "s1", "markdown": "禁止覆盖"},
        {"section_id": "s2", "markdown": "修复正文"},
    ])
    gen.reviewer = SimpleNamespace(ainvoke=review)
    outline = Outline(sections=[OutlineItem(title=t) for t in ("目标", "分工", "成果")])
    content, _ = asyncio.run(gen.generate("user", ProposalInput(brief="合作方案"), None, [], outline=outline))
    assert [s.markdown for s in content.sections] == ["保留原文", "修复正文", "修复引用"]
    assert [s.heading for s in content.sections] == ["目标", "分工", "成果"]
    assert calls == ["ProposalContent", "Revisions", "Review", "Review"]


def test_project_plan_years_and_negated_filters(run_postgres):
    from app.modules.project.models import ProjectOpportunity
    from app.modules.project.service import search_projects

    async def check(_engine, factory):
        async with factory.begin() as session:
            project = await session.get(ProjectOpportunity, "lzu-lanfa-cooperation-2024")
            project.year = 2024
            await session.flush()

            async def search(query, years):
                result = await search_projects(session, "test-user", query=query, kind=None, saved_only=False,
                                               limit=10, offset=0, plan=ProjectPlan(terms=["兰发集团"], years=years))
                return [card.project_id for card in result.items]
            assert await search("国家级不限，兰发集团，不限2025年", []) == [project.project_id]
            assert await search("看前年的兰发集团", [2024]) == [project.project_id]
            assert not await search("看去年的兰发集团", [2025])

    run_postgres(check)


def test_project_planner_keeps_intentionally_empty_filters(monkeypatch):
    from unittest.mock import AsyncMock
    from app.modules.project import planner

    model = AsyncMock()
    model.ainvoke.return_value = {"list_all": True, "national_only": False, "years": []}
    monkeypatch.setattr(planner, "_planner", lambda: model)
    plan = asyncio.run(planner.plan_query("国家级不限，也不限定在2025年，全部看看"))
    assert plan and not plan.national_only and not plan.years
    model.ainvoke.assert_awaited_once()
