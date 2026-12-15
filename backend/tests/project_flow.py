"""由根目录的 test_project.py 显式收集，给 Vitest 提供一个临时的真实 HTTP 服务。"""

import asyncio
import os
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import uvicorn

from app.core.security import SlidingWindowRateLimiter, hash_password
from app.infra.faculty_db import faculty_repo
from app.main import app
from app.modules.auth.models import User
from app.modules.channel import service as channel_service
from app.modules.project import router as project_router
from app.modules.project.planner import ProjectPlan
from app.modules.proposal.schemas import ProposalContent, ProposalSection
from app.modules.teacher.scope import resolve_college
from app.modules.team import service as team_service
from tests import test_channel as channel_cases
from tests import test_team_replan as team_cases
from tests.test_ask_retry import configure_ask

ROOT = Path(__file__).resolve().parents[2]


async def generate(user_id, inputs, project, materials, *, outline, profile, emit=None):
    sections = [
        ProposalSection(
            section_id=f"s{index}", heading=item.title,
            markdown=f"{inputs.brief}，合作方为{inputs.partner}。", evidence_ids=[project.evidence_id],
        )
        for index, item in enumerate(outline.sections, 1)
    ]
    if emit:
        await emit("delta", {"section_id": "s1", "text": sections[0].markdown, "reset": True})
    return ProposalContent(title="储能合作方案", sections=sections), [project]


async def run_frontend(capfd):
    # 端口由操作系统分配，避免误连用户正在开发的后端。
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        config = uvicorn.Config(app, lifespan="off", log_level="warning", access_log=False)
        server = uvicorn.Server(config)
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if serving.done():
                        await serving
                        raise RuntimeError("测试服务提前退出")
                    await asyncio.sleep(0.02)
            env = {
                **os.environ, "VITE_PROJECT_TEST_SERVER": origin,
                "VITE_API_BASE_URL": "", "VITE_USE_MOCK_API": "false",
            }
            command = [
                "node", "node_modules/vitest/vitest.mjs", "run", "--coverage",
                "--coverage.include=src/**/*.{ts,tsx}", "--coverage.exclude=src/**/*.test.*",
                "--coverage.exclude=src/test/**", "--coverage.exclude=src/**/*.d.ts",
                "--coverage.reporter=text-summary", "--coverage.reporter=html", "--coverage.reporter=json-summary",
                "--coverage.reportsDirectory=../.scratch/coverage/frontend",
            ]
            with capfd.disabled():
                await asyncio.to_thread(
                    subprocess.run, command, cwd=ROOT / "frontend", env=env, check=True, timeout=180,
                )
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, timeout=10)


def test_frontend_against_api(run_postgres, monkeypatch, capfd):
    async def check(_engine, factory):
        async with factory.begin() as session:
            account = await session.get(User, "test-user")
            account.password_hash = hash_password("local-fixture-only")

        college = resolve_college("信息学院")
        monkeypatch.setattr(team_cases, "COLLEGE", college)
        teachers, _ = faculty_repo.list_teachers(college=college, page_size=1)
        assert teachers, f"测试目录中缺少{college}教师"
        teacher = teachers[0]

        async def answer(state):
            return {
                "route": "rag", "verified_answer": f"已找到{teacher['name']}老师的公开档案。",
                "verified_teacher_ids": [teacher["teacher_id"]],
            }

        async def plan_query(query):
            return ProjectPlan(terms=[query])

        configure_ask(monkeypatch, factory, answer)
        monkeypatch.setattr(project_router, "plan_query", plan_query)
        monkeypatch.setattr(app.state, "proposal_generator", SimpleNamespace(generate=generate), raising=False)

        # 仅替换检索和模型输入，组队分配、证据校验、企业抽取及会话写回仍运行项目代码。
        monkeypatch.setattr(team_cases, "ROLES", [
            {"name": "数据分析", "task": "分析智能储能实验数据", "query": "储能数据分析"},
        ])
        retriever = team_cases.FakeRetriever()
        retriever.teachers["储能数据分析"] = [teacher["teacher_id"]]
        model = team_cases.FakeModel([team_cases._draft(1)])
        monkeypatch.setattr(team_service, "init_chat_model", lambda **kwargs: model)
        team = team_service.TeamAgentService(retriever=retriever)
        monkeypatch.setattr(app.state, "team_service", team, raising=False)
        monkeypatch.setattr(app.state, "channel_limiter", SlidingWindowRateLimiter(20, 60), raising=False)
        monkeypatch.setattr(channel_service, "init_chat_model", lambda **kwargs: channel_cases.FakeModel())
        monkeypatch.setattr(channel_service, "ChannelProviders", lambda *_: channel_cases.FakeProviders())
        async with httpx.AsyncClient() as client:
            monkeypatch.setattr(app.state, "channel_service", channel_service.ChannelService(client), raising=False)
            await run_frontend(capfd)
        # 防止测试文件被漏选、只跑了前端的独立用例时误报通过。
        assert retriever.calls == ["储能数据分析"]

    run_postgres(check)
