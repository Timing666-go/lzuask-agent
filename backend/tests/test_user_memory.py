import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from langgraph.runtime import Runtime
from pydantic import ValidationError
from sqlalchemy import func, select

from app.modules.ask.agent import chitchat as chitchat_agent
from app.modules.ask.agent.academic_advisor import _request_question
from app.modules.ask.agent.orchestrator import intent_router, route_node
from app.modules.ask.agent.output import TeacherIdRedactor
from app.modules.ask.agent.schemas import LzuAgentContext, LzuAgentState, RouteResult
from app.modules.auth.models import User, UserSession
from app.modules.conversation.models import ConversationTurn
from app.modules.memory import extraction, retrieval, worker
from app.modules.memory.context import fit_memory_messages
from app.modules.memory.models import UserMemoryJob, UserMemoryProfile
from app.modules.memory.schemas import (
    PROFILE_UPDATE_TOOL, MemoryCandidate, MemoryItem, MemorySource, ProfileAction, ProfileUpdateArgs,
)
from app.modules.memory.service import apply_memory_command, consolidate, read_profile
from tests.test_ask_retry import client, configure_ask, create_conversation, event


def candidate(field, values, evidence, *, operation="add", scope="user"):
    return MemoryCandidate(
        field=field, values=values, evidence=evidence, operation=operation, scope=scope,
    )


def test_only_grounded_user_profile_candidates_pass_filter():
    message = "我主要做桥梁健康监测。我导师主要做大模型。这个项目只看江苏。以后找合作优先西北。"
    own = candidate("research_topic", ["桥梁健康监测"], "我主要做桥梁健康监测")
    preference = candidate("preferred_region", ["西北"], "以后找合作优先西北")
    items = [
        own,
        candidate("research_topic", ["大模型"], "我导师主要做大模型", scope="other"),
        candidate("preferred_region", ["江苏"], "这个项目只看江苏", scope="task"),
        preference,
        candidate("discipline", ["土木工程"], "我主要做桥梁健康监测"),
        candidate("academic_role", ["教师"], "我是教师"),
        candidate("project_preference", ["合作"], "以后找合作优先西北", scope="uncertain"),
    ]
    assert extraction.filter_candidates(message, items) == [own, preference]
    assert extraction.filter_candidates(f"本轮不要使用我的记忆。{message}", items) == []
    ambiguous = "忘掉刚才那条。"
    inferred_field = candidate("research_topic", [], "忘掉刚才那条", operation="forget")
    assert extraction.filter_candidates(ambiguous, [inferred_field], command="forget") == []


def test_correction_for_one_value_cannot_clear_the_whole_profile_field():
    question = "忘记我的研究方向里的医学影像"
    clear_field = candidate("research_topic", [], question, operation="forget")
    forget_value = candidate("research_topic", ["医学影像"], question, operation="forget")
    assert extraction.filter_candidates(question, [clear_field], command="forget") == []
    assert extraction.filter_candidates(question, [forget_value], command="forget") == [forget_value]


def test_replace_command_does_not_convert_an_add_to_replacement():
    question = "把我最近开始做的医学影像也加到账户画像。"
    addition = candidate("research_topic", ["医学影像"], question)
    assert extraction.filter_candidates(question, [addition], command="replace") == []


def test_multiple_research_topics_keep_each_grounded_candidate():
    first = "我长期研究医学影像分割"
    second = "我也在研究信号处理"
    temporary = "本轮我只做电池回收"
    question = "。".join((first, second, temporary))
    expected = [
        candidate("research_topic", ["医学影像分割"], first),
        candidate("research_topic", ["信号处理"], second),
    ]
    proposed = [*expected, candidate("research_topic", ["电池回收"], temporary, scope="task")]
    assert extraction.filter_candidates(question, proposed) == expected


@pytest.mark.parametrize(
    ("operation", "remaining"),
    [
        ("add", {"既有方向", "ML", "医学影像分割"}),
        ("replace", {"ML", "医学影像分割"}),
        ("forget", {"既有方向"}),
    ],
)
def test_multiple_research_topics_apply_together_and_deduplicate(run_postgres, operation, remaining):
    async def check(_engine, factory):
        now = datetime.now(timezone.utc)
        before = ["既有方向", "ML", "医学影像分割"] if operation == "forget" else ["既有方向"]
        async with factory.begin() as session:
            await consolidate(session, "test-user", MemorySource(now, None), [
                candidate("research_topic", before, "已有画像"),
            ])
        async with factory.begin() as session:
            change = await consolidate(
                session, "test-user", MemorySource(now + timedelta(seconds=1), None),
                [
                    candidate("research_topic", ["ML"], "第一项 ML", operation=operation),
                    candidate("research_topic", ["医学影像分割", "ｍｌ"], "第二项 医学影像分割 和 ｍｌ", operation=operation),
                ],
            )
            assert change.processed
            items = await read_profile(session, "test-user")
            assert {item.value for item in items} == remaining
            assert len(items) == len(remaining)

    run_postgres(check)


def test_long_term_response_preferences_and_temporary_inputs():
    message = "这次回答，用三列表格。我偏好先给结论。这个项目，我能负责部署。"
    one_time_style = candidate("response_preference", ["用三列表格"], "这次回答，用三列表格", scope="task")
    temporary_capability = candidate("research_capability", ["部署"], "这个项目，我能负责部署", scope="task")
    lasting = candidate("response_preference", ["先给结论"], "我偏好先给结论")
    assert extraction.filter_candidates(message, [one_time_style, temporary_capability, lasting]) == [lasting]
    updated = candidate("response_preference", ["先给例子"], "以后回答请先给例子")
    assert extraction.filter_candidates("这次想看推导，但以后回答请先给例子。", [updated]) == [updated]


@pytest.mark.parametrize(
    ("message", "field", "value", "evidence", "scope"),
    [
        pytest.param(
            "我长期负责这个项目的医学影像研究。", "research_topic", "医学影像研究",
            "我长期负责这个项目的医学影像研究", "user",
            id="ongoing-personal-research",
        ),
        pytest.param(
            "这个项目里，我长期负责医学影像研究。", "research_topic", "医学影像研究",
            "这个项目里，我长期负责医学影像研究", "user",
            id="project-reference-before-claim",
        ),
        pytest.param(
            "这周开始，我的长期研究主线是医学影像。", "research_topic", "医学影像",
            "这周开始，我的长期研究主线是医学影像", "user",
            id="recent-start-of-long-term-research",
        ),
        pytest.param(
            "这个项目，我负责医学影像研究。", "research_topic", "医学影像研究",
            "这个项目，我负责医学影像研究", "task",
            id="project-only-role",
        ),
        pytest.param(
            "我负责这个长期项目的医学影像研究。", "research_topic", "医学影像研究",
            "我负责这个长期项目的医学影像研究", "task",
            id="duration-describes-project",
        ),
        pytest.param(
            "这个项目长期只考虑江苏。", "preferred_region", "江苏", "这个项目长期只考虑江苏", "task",
            id="long-term-project-condition",
        ),
        pytest.param(
            "本课题里，长期只考虑江苏。", "preferred_region", "江苏", "本课题里，长期只考虑江苏", "task",
            id="long-term-condition-with-project-prefix",
        ),
        pytest.param(
            "我长期负责医学影像研究，但这个项目只考虑江苏。", "research_topic", "医学影像研究",
            "我长期负责医学影像研究，但这个项目只考虑江苏", "user",
            id="long-term-claim-in-mixed-evidence",
        ),
        pytest.param(
            "我长期负责医学影像研究，但这个项目只考虑江苏。", "preferred_region", "江苏",
            "我长期负责医学影像研究，但这个项目只考虑江苏", "task",
            id="project-condition-in-mixed-evidence",
        ),
        pytest.param(
            "我导师长期负责这个项目的医学影像研究。", "research_topic", "医学影像研究",
            "我导师长期负责这个项目的医学影像研究", "other",
            id="another-persons-long-term-research",
        ),
        pytest.param(
            "这个项目，这周我只负责影像标注。", "research_capability", "影像标注",
            "这个项目，这周我只负责影像标注", "task",
            id="temporary-project-assignment",
        ),
    ],
)
def test_profile_filter_respects_model_scope_and_keeps_grounded_values(message, field, value, evidence, scope):
    item = candidate(field, [value], evidence, scope=scope)
    assert extraction.filter_candidates(message, [item]) == ([item] if scope == "user" else [])


def test_profile_selector_honors_route_fields():
    items = [
        MemoryItem(memory_id=f"topic-{i}", field="research_topic", value=f"医学影像方向{i}", revision=i)
        for i in range(8)
    ] + [
        MemoryItem(memory_id="major", field="discipline", value="计算机科学与技术", revision=1),
        MemoryItem(memory_id="method", field="research_method", value="自监督学习", revision=1),
    ]

    matched = retrieval.select_teacher_profile(
        items, "帮我按我的专业和研究方法推荐老师", fields=["discipline", "research_method"],
    )
    assert tuple(item.field for item in matched) == ("discipline", "research_method")


@pytest.mark.parametrize(
    ("question", "command", "keeps_preference"),
    [
        ("清空我的账号画像", "clear", False),
        ("清空我的科研画像", "clear", True),
        ("请忘记我的研究方向。", "forget", True),
    ],
)
def test_delayed_clear_keeps_only_values_observed_after_it(run_postgres, monkeypatch, question, command, keeps_preference):
    def unavailable():
        raise AssertionError("清空指定画像字段无需模型")

    monkeypatch.setattr(extraction, "_extractor", unavailable)

    async def check(_engine, factory):
        now = datetime.now(timezone.utc)
        old = MemorySource(now, None)
        cutoff = MemorySource(now + timedelta(seconds=1), None)
        new = MemorySource(now + timedelta(seconds=2), None)
        async with factory.begin() as session:
            await consolidate(session, "test-user", old, [
                candidate("research_topic", ["医学影像"], "医学影像"),
                candidate("response_preference", ["先给结论"], "先给结论"),
            ])
        async with factory.begin() as session:
            stored = await session.get(UserMemoryProfile, "test-user")
            # 模拟升级前的画像，验证旧 JSONB 条目在未保存条目时间时也能正确处理。
            stored.items = [{key: value for key, value in item.items() if key != "observed_order"} for item in stored.items]
        async with factory.begin() as session:
            newer = await consolidate(session, "test-user", new, [
                candidate("research_topic", ["桥梁诊断"], "桥梁诊断"),
            ])
        async with factory.begin() as session:
            result = await apply_memory_command(session, "test-user", cutoff, question, command)
            assert result.startswith(("已清空", "已忘记"))
            delayed = await consolidate(session, "test-user", old, [
                candidate("research_topic", ["医学影像"], "医学影像"),
            ])
            assert not delayed.processed
            remaining = await read_profile(session, "test-user")
            assert {item.value for item in remaining} == (
                {"桥梁诊断", "先给结论"} if keeps_preference else {"桥梁诊断"}
            )
            assert newer.written[0].reference in {item.reference for item in remaining}

    run_postgres(check)


class FakeExtractor:
    def __init__(self, answers):
        self.answers = answers
        self.seen = []

    async def ainvoke(self, messages):
        question = messages[-1].text
        self.seen.append(question)
        edits = [item.model_dump(mode="json") for item in self.answers.get(question, [])]
        return AIMessage(content="", tool_calls=[{
            "name": PROFILE_UPDATE_TOOL, "args": {"edits": edits}, "id": "profile-write",
        }] if edits else [])


def test_profile_update_tool_is_optional_and_accepts_only_profile_edits(monkeypatch):
    bound = extraction._extractor()
    tools = bound.kwargs["tools"]
    assert len(tools) == 1 and tools[0]["function"]["name"] == PROFILE_UPDATE_TOOL
    assert bound.kwargs["tool_choice"] == "auto"
    parameters = tools[0]["function"]["parameters"]
    assert set(parameters["properties"]) == {"edits"}
    field_choices = parameters["properties"]["edits"]["items"]["properties"]["field"]["enum"]
    assert len(field_choices) == 11

    question = "我长期研究医学影像"
    proposal = candidate("research_topic", ["医学影像"], question).model_dump(mode="json")
    for args in ({"edits": [proposal], "user_id": "other-user"}, {"edits": [{**proposal, "field": "unknown"}]}):
        with pytest.raises(ValidationError):
            ProfileUpdateArgs.model_validate(args)
    monkeypatch.setattr(extraction, "_extractor", lambda: FakeExtractor({}))
    assert asyncio.run(extraction.extract_candidates(question)) == []

    async def no_edits(_messages):
        return AIMessage(content="", tool_calls=[{"name": PROFILE_UPDATE_TOOL, "args": {"edits": []}, "id": "empty"}])

    monkeypatch.setattr(extraction, "_extractor", lambda: SimpleNamespace(ainvoke=no_edits))
    assert asyncio.run(extraction.extract_candidates("智能储能", workflow_name="接项目")) == []


def test_route_uses_selected_profile_fields_and_replays_the_original_refs(run_postgres, monkeypatch):
    introduction = "本人的主攻方向是医学影像分割。平时用 PyTorch。往后讲解先给例子。这次只看江苏。"
    tailored = "照我平时深入的领域，推荐几位可以交流的老师？"
    private = "我们暂且当作第一次见，照我平时钻研的领域找几位老师。"
    opaque_show = "你档案里给我的研究领域那一栏留的是什么？"
    ordinary = "找几位做机器学习的老师"
    updating_question = "更新我的研究方向时，需要保留过去的课题吗？"
    profile_topic = candidate("research_topic", ["医学影像分割"], "本人的主攻方向是医学影像分割")
    profile_method = candidate("research_method", ["PyTorch"], "平时用 PyTorch")
    profile_style = candidate("response_preference", ["先给例子"], "往后讲解先给例子")
    extractor = FakeExtractor({
        introduction: [
            profile_topic, profile_method, profile_style,
            candidate("preferred_region", ["江苏"], "这次只看江苏", scope="task"),
        ],
    })
    assert not extraction.skip_profile(private)
    assert not extraction.skip_profile("我可以直接在问题里写‘这轮不要使用我的记忆’吗？")
    assert extraction.memory_command(opaque_show) is None
    assert extraction.memory_command(updating_question) is None
    monkeypatch.setattr(extraction, "_extractor", lambda: extractor)

    async def check(_engine, factory):
        selected_fields = ["research_topic"]
        seen_profiles = {}
        seen_styles = {}

        async def route(*, query, **_):
            if query == introduction:
                return RouteResult(intent="chitchat", reason="个人背景自述", may_learn_profile=True)
            if query == opaque_show:
                return RouteResult(
                    intent="chitchat", reason="查看保存的研究领域",
                    profile_action=ProfileAction(command="show", evidence=query, field="research_topic"),
                )
            return RouteResult(
                intent="academic_advisor", reason="查教师",
                profile_fields=[] if query in (ordinary, updating_question) else selected_fields,
                may_learn_profile=query == private,
                skip_memory=query == private,
            )

        async def answer(state: LzuAgentState, runtime: Runtime[LzuAgentContext]):
            routing = await route_node(state, runtime)
            seen_profiles[state["messages"][-1].text] = tuple(
                item.value for item in runtime.context.memory.profile
            )
            seen_styles[state["messages"][-1].text] = tuple(
                item.value for item in runtime.context.memory.response_preferences
            )
            return {"verified_answer": "已处理", "route": "rag" if routing.goto == "academic_advisor" else "general"}

        monkeypatch.setattr(intent_router, "route", route)
        configure_ask(monkeypatch, factory, answer)
        source_conversation = await create_conversation(factory)
        new_conversation = await create_conversation(factory)
        async with client() as http:
            async def ask(question, **options):
                return event(await http.post("/api/v1/ask", json={"question": question, **options}), "done")

            await ask(introduction, conversation_id=source_conversation)
            assert await worker.process_one_memory_job(factory)
            assert extractor.seen == [introduction]
            async with factory() as session:
                profile = await read_profile(session, "test-user")
                assert {(item.field, item.value) for item in profile} == {
                    ("research_topic", "医学影像分割"), ("research_method", "PyTorch"),
                    ("response_preference", "先给例子"),
                }
                topic_ref = next(item.reference for item in profile if item.field == "research_topic")
                style_ref = next(item.reference for item in profile if item.field == "response_preference")

            shown = (await ask(opaque_show))["answer"]
            assert "医学影像分割" in shown and "PyTorch" not in shown

            result = await ask(tailored, conversation_id=new_conversation)
            assert seen_profiles[tailored] == ("医学影像分割",)
            async with factory() as session:
                turn = await session.get(ConversationTurn, result["turn_id"])
                assert set(turn.request_snapshot["memory_refs"]) == {topic_ref, style_ref}

            await ask(ordinary)
            assert (await ask(updating_question))["answer"] == "已处理"
            await ask(private, conversation_id=new_conversation)
            assert seen_profiles[ordinary] == seen_profiles[updating_question] == seen_profiles[private] == ()
            assert seen_styles[ordinary] == ("先给例子",)
            assert seen_styles[private] == ()
            assert not await worker.process_one_memory_job(factory)

            selected_fields[:] = ["research_method"]
            await ask(tailored, conversation_id=new_conversation, turn_index=0)
            assert seen_profiles[tailored] == ("医学影像分割",)
            await ask("忘记我的研究方向")
            await ask(tailored, conversation_id=new_conversation, turn_index=0)
            assert seen_profiles[tailored] == ()

    run_postgres(check)


def test_ask_memory_cross_conversation_edit_forget_retry_and_isolation(run_postgres, monkeypatch):
    initial = "我是材料专业的研究生，主要做桥梁健康监测。以后找合作优先西北。"
    delayed = "我长期做振动控制。"
    replace = "我已经转做高熵合金涂层了，资料里的研究方向帮我换一下。"
    remember = "记住我的合作方式偏好是工程中试。"
    forget = "忘记我的研究方向。"
    show = "你记得我的科研偏好吗？"
    personalized = "帮我推荐两位和我研究方向相近的兰大老师"
    directed = "帮我推荐两位信息学院做图神经网络的老师"
    private_question = "本轮不使用我的记忆，帮我找适合我的兰大老师"

    extractor = FakeExtractor({
        initial: [
            candidate("academic_role", ["研究生"], "我是材料专业的研究生"),
            candidate("discipline", ["材料"], "我是材料专业的研究生"),
            candidate("research_topic", ["桥梁健康监测"], "主要做桥梁健康监测"),
            candidate("preferred_region", ["西北"], "以后找合作优先西北"),
        ],
        delayed: [candidate("research_topic", ["振动控制"], "我长期做振动控制")],
        replace: [candidate("research_topic", ["高熵合金涂层"], replace, operation="replace")],
        remember: [candidate("cooperation_mode", ["工程中试"], "我的合作方式偏好是工程中试")],
        forget: [candidate("research_topic", [], "忘记我的研究方向", operation="forget")],
    })
    monkeypatch.setattr(extraction, "_extractor", lambda: extractor)

    async def check(_engine, factory):
        seen = []

        async def route(*, query, **_):
            actions = {replace: "replace", remember: "remember", show: "show"}
            if query in actions:
                return RouteResult(
                    intent="chitchat", reason="操作账号画像",
                    profile_action=ProfileAction(command=actions[query], evidence=query),
                )
            return RouteResult(
                intent="academic_advisor", reason="测试教师问答",
                profile_fields=["research_topic", "discipline", "academic_role"] if query == personalized else [],
                may_learn_profile=query in (initial, delayed),
            )

        async def answer(state: LzuAgentState, runtime: Runtime[LzuAgentContext]):
            await route_node(state, runtime)
            context = runtime.context
            if context.profile_action is not None:
                return {}
            prompt = fit_memory_messages([_request_question(state, context)], 16000, context.memory)[-1].text
            seen.append((context.user_id, tuple(item.value for item in context.user_memory),
                         prompt))
            return {"verified_answer": "问答已完成", "route": "rag"}

        monkeypatch.setattr(intent_router, "route", route)
        configure_ask(monkeypatch, factory, answer)
        original_id = await create_conversation(factory)
        target_id = await create_conversation(factory)
        confirmed = {"conversation_id": original_id, "client_turn_id": str(uuid4()), "question": initial}
        async with client() as http:
            first = event(await http.post("/api/v1/ask", json=confirmed), "done")
            replay = event(await http.post("/api/v1/ask", json=confirmed), "done")
            assert replay == first
            assert len(seen) == 1 and extractor.seen == []
            async with factory() as session:
                assert await session.scalar(select(func.count()).select_from(UserMemoryJob)) == 1

            assert await worker.process_one_memory_job(factory)
            assert not await worker.process_one_memory_job(factory)
            async with factory() as session:
                items = await read_profile(session, "test-user")
                assert {item.value for item in items} == {"研究生", "材料", "桥梁健康监测", "西北"}
                assert all(item.source_turn_ids == [first["turn_id"]] for item in items)
                job = await session.get(UserMemoryJob, first["turn_id"])
                assert job.status == "done" and job.candidates is None

            tailored = event(await http.post("/api/v1/ask", json={
                "conversation_id": target_id, "question": personalized,
            }), "done")
            assert seen[-1][0] == "test-user"
            assert seen[-1][1] == ("桥梁健康监测", "材料", "研究生")
            assert "桥梁健康监测" in seen[-1][2]
            async with factory() as session:
                turn = await session.get(ConversationTurn, tailored["turn_id"])
                assert len(turn.request_snapshot["memory_refs"]) == 3

            for question in (directed, private_question):
                event(await http.post("/api/v1/ask", json={"question": question}), "done")
                assert seen[-1][1] == ()

            event(await http.post("/api/v1/ask", json={
                "conversation_id": original_id, "question": delayed,
            }), "done")
            graph_calls = len(seen)

            reply = event(await http.post("/api/v1/ask", json={
                "conversation_id": original_id, "question": replace,
            }), "done")
            assert "高熵合金涂层" in reply["answer"] and reply["route"] == "general"
            assert len(seen) == graph_calls

            reply = event(await http.post("/api/v1/ask", json={"question": remember}), "done")
            assert "工程中试" in reply["answer"]
            reply = event(await http.post("/api/v1/ask", json={"question": show}), "done")
            assert "工程中试" in reply["answer"] and "高熵合金涂层" in reply["answer"]
            assert "桥梁健康监测" not in reply["answer"]

            reply = event(await http.post("/api/v1/ask", json={
                "conversation_id": target_id, "question": forget,
            }), "done")
            assert "已忘记" in reply["answer"]
            assert len(seen) == graph_calls
            assert await worker.process_one_memory_job(factory)
            async with factory() as session:
                assert not any(item.field == "research_topic" for item in await read_profile(session, "test-user"))

            # Legacy index-based retries get the original context only while those
            # memory versions are still active.
            event(await http.post("/api/v1/ask", json={
                "conversation_id": target_id, "turn_index": 0, "question": personalized,
            }), "done")
            assert seen[-1][1] == ("材料", "研究生")

            async with factory.begin() as session:
                session.add(User(
                    user_id="other-user", username="other-user", display_name="另一个账号", password_hash="unused",
                ))
                await session.flush()
                session.add(UserSession(
                    user_id="other-user", token="other-session", expires_at=datetime(2050, 1, 1, tzinfo=timezone.utc),
                ))
            http.cookies.set("lzuask_session", "other-session")
            event(await http.post("/api/v1/ask", json={"question": personalized}), "done")
            assert seen[-1][:2] == ("other-user", ())
            reply = event(await http.post("/api/v1/ask", json={"question": show}), "done")
            assert reply["answer"] == "目前没有保存你的科研画像或偏好。"

    run_postgres(check)


def test_account_profile_groups_and_response_preferences(run_postgres, monkeypatch):
    initial = (
        "我是信息学院的研究生。我会用 PyTorch。我能负责模型评估。"
        "我主要研究引力波噪声。我长期关注时序分类。以后回答请先给结论。"
        "这个项目，我只考虑江苏合作。"
    )
    replace = "把我的回答偏好改成先给例子。"
    forget = "忘记我的回答偏好。"
    show_profile = "你记得我的账号画像吗？"
    show_response_preference = "你记得我的回答偏好吗？"
    ordinary = "解释一下交叉验证的用途。"
    personalized = "请帮我找和我的科研能力互补的兰大老师"
    extractor = FakeExtractor({
        initial: [
            candidate("academic_role", ["研究生"], "我是信息学院的研究生"),
            candidate("department", ["信息学院"], "我是信息学院的研究生"),
            candidate("research_method", ["PyTorch"], "我会用 PyTorch"),
            candidate("research_capability", ["模型评估"], "我能负责模型评估"),
            candidate("research_topic", ["引力波噪声"], "我主要研究引力波噪声"),
            candidate("research_interest", ["时序分类"], "我长期关注时序分类"),
            candidate("response_preference", ["先给结论"], "以后回答请先给结论"),
            candidate("preferred_region", ["江苏"], "这个项目，我只考虑江苏合作", scope="task"),
        ],
        replace: [candidate("response_preference", ["先给例子"], "我的回答偏好改成先给例子", operation="replace")],
        forget: [candidate("response_preference", [], "忘记我的回答偏好", operation="forget")],
    })
    monkeypatch.setattr(extraction, "_extractor", lambda: extractor)

    async def check(_engine, factory):
        chat_inputs = []
        teacher_inputs = []

        async def route(*, query, context, allow_social_shortcut):
            if query in (replace, show_profile, show_response_preference):
                return RouteResult(
                    intent="chitchat", reason="操作账号画像",
                    profile_action=ProfileAction(
                        command="replace" if query == replace else "show", evidence=query,
                        field="response_preference" if query == show_response_preference else None,
                    ),
                )
            if query == personalized:
                return RouteResult(
                    intent="academic_advisor", reason="按照能力匹配教师",
                    profile_fields=["research_capability", "research_method"],
                )
            return RouteResult(intent="chitchat", reason="测试通用路由", may_learn_profile=query == initial)

        async def stream_answer(_model, messages, _public):
            chat_inputs.append(messages[-1].text)
            return AIMessage(content="通用回答已完成")

        monkeypatch.setattr(intent_router, "route", route)
        monkeypatch.setattr(chitchat_agent, "init_chat_model", lambda **_: object())
        monkeypatch.setattr(chitchat_agent, "stream_answer", stream_answer)
        answer_chat = chitchat_agent.init_chitchat_agent()

        async def answer(state: LzuAgentState, runtime: Runtime[LzuAgentContext]):
            routing = await route_node(state, runtime)
            if runtime.context.profile_action is not None:
                return {}
            if routing.goto == "chitchat":
                return await answer_chat(state, runtime)
            assert routing.goto == "academic_advisor"
            context = runtime.context
            public = TeacherIdRedactor(context.answer_teacher_ids)
            question = _request_question(state, context, public=public)
            teacher_inputs.append(fit_memory_messages([question], 16000, context.memory, clean=public.clean)[-1].text)
            return {"verified_answer": "教师匹配已完成", "route": "rag"}

        configure_ask(monkeypatch, factory, answer)
        source_id = await create_conversation(factory)
        new_id = await create_conversation(factory)
        async with client() as http:
            async def ask(question, **options):
                return event(await http.post("/api/v1/ask", json={"question": question, **options}), "done")

            source = await ask(initial, conversation_id=source_id)
            assert await worker.process_one_memory_job(factory)
            async with factory() as session:
                profile = await read_profile(session, "test-user")
                assert len(profile) == 7 and all(item.source_turn_ids == [source["turn_id"]] for item in profile)
                assert not any(item.field == "preferred_region" for item in profile)
                style = next(item for item in profile if item.field == "response_preference")

            shown = await ask(show_profile)
            assert all(label in shown["answer"] for label in ("基础背景", "知识与能力", "兴趣与研究方向", "个人偏好"))
            tailored = await ask(ordinary, conversation_id=new_id)
            assert tailored["route"] == "general"
            assert "先给结论" in chat_inputs[-1] and "PyTorch" not in chat_inputs[-1]
            async with factory() as session:
                turn = await session.get(ConversationTurn, tailored["turn_id"])
                assert turn.request_snapshot["memory_refs"] == [style.reference]

            assert (await ask(personalized))["route"] == "rag"
            assert "PyTorch" in teacher_inputs[-1] and "模型评估" in teacher_inputs[-1]
            assert "先给结论" in teacher_inputs[-1]

            async with factory.begin() as session:
                session.add(User(
                    user_id="other-user", username="other-user", display_name="另一个账号", password_hash="unused",
                ))
                await session.flush()
                session.add(UserSession(
                    user_id="other-user", token="other-session", expires_at=datetime(2050, 1, 1, tzinfo=timezone.utc),
                ))
            http.cookies.set("lzuask_session", "other-session")
            await ask(ordinary)
            assert "先给结论" not in chat_inputs[-1]
            http.cookies.set("lzuask_session", "test-session")

            await ask(replace)
            await ask(ordinary, conversation_id=new_id, turn_index=0)
            assert "先给结论" not in chat_inputs[-1] and "先给例子" not in chat_inputs[-1]
            await ask(ordinary, mode="general")
            assert "先给例子" in chat_inputs[-1]
            await ask(f"本轮不要使用我的记忆。{ordinary}")
            assert "先给例子" not in chat_inputs[-1]

            await ask("清空我的科研画像")
            target = await ask(show_response_preference)
            assert "先给例子" in target["answer"]
            assert "PyTorch" not in (await ask(show_profile))["answer"]
            assert "已忘记" in (await ask(forget))["answer"]
            await ask(ordinary)
            assert "先给例子" not in chat_inputs[-1]

    run_postgres(check)


def test_background_retry_reuses_committed_candidates(run_postgres, monkeypatch):
    question = "我的研究方向是光纤传感。"
    extractor = FakeExtractor({
        question: [candidate("research_topic", ["光纤传感"], "我的研究方向是光纤传感")],
    })
    monkeypatch.setattr(extraction, "_extractor", lambda: extractor)

    async def transient_failure(*_args, **_kwargs):
        raise RuntimeError("consolidation unavailable")

    async def check(_engine, factory):
        async def answer(state: LzuAgentState, runtime: Runtime[LzuAgentContext]):
            runtime.context.may_learn_profile = True
            return {"verified_answer": "问答已完成", "route": "general"}

        configure_ask(monkeypatch, factory, answer)
        conv_id = await create_conversation(factory)
        async with client() as http:
            turn = event(await http.post("/api/v1/ask", json={
                "conversation_id": conv_id, "question": question,
            }), "done")
        with monkeypatch.context() as patch:
            patch.setattr(worker, "update_user_profile", transient_failure)
            assert await worker.process_one_memory_job(factory)

        async with factory.begin() as session:
            job = await session.get(UserMemoryJob, turn["turn_id"])
            assert job.status == "pending" and job.attempts == 1
            assert job.candidates[0]["values"] == ["光纤传感"]
            assert await read_profile(session, "test-user") == []
            # Regenerating an already committed answer can fail later; its original
            # message and already queued memory job remain valid.
            prior = await session.get(ConversationTurn, turn["turn_id"])
            prior.status = "failed"
            job.available_at = datetime.now(timezone.utc)
        assert await worker.process_one_memory_job(factory)
        assert extractor.seen == [question]
        async with factory() as session:
            assert [item.value for item in await read_profile(session, "test-user")] == ["光纤传感"]
            job = await session.get(UserMemoryJob, turn["turn_id"])
            assert job.status == "done" and job.attempts == 2 and job.candidates is None

    run_postgres(check)


@pytest.mark.parametrize("order", [(0, 1, 2, 3), (3, 2, 1, 0), (1, 3, 0, 2), (2, 0, 3, 1)])
def test_independent_adds_and_removal_converge(run_postgres, order):
    async def check(_engine, factory):
        now = datetime.now(timezone.utc)
        edits = [
            candidate("research_topic", ["医学影像"], "医学影像"),
            candidate("research_topic", ["智能储能"], "智能储能"),
            candidate("research_topic", ["智能储能"], "不做智能储能", operation="forget"),
            candidate("research_topic", ["光伏"], "光伏"),
        ]
        for index in order:
            async with factory.begin() as session:
                await consolidate(session, "test-user", MemorySource(now, index + 1), [edits[index]])
        async with factory.begin() as session:
            assert {i.value for i in await read_profile(session, "test-user")} == {"医学影像", "光伏"}
            await consolidate(session, "test-user", MemorySource(now, 6), [
                candidate("research_topic", ["引力波"], "只研究引力波", operation="replace")])
            await consolidate(session, "test-user", MemorySource(now, 5), [
                candidate("research_topic", ["旧研究"], "旧研究")])
            assert [i.value for i in await read_profile(session, "test-user")] == ["引力波"]
    run_postgres(check)


def test_targeted_update_rejects_stale_reference_and_supports_mixed_edits(run_postgres):
    from app.modules.memory.service import update_user_profile
    async def check(_engine, factory):
        now = datetime.now(timezone.utc)
        async with factory.begin() as session:
            added = await consolidate(session, "test-user", MemorySource(now, 1), [
                candidate("research_topic", ["储能", "医学影像"], "储能和医学影像")])
            question = "我不做储能了，改做光伏"
            edit = candidate("research_topic", ["光伏"], question).model_copy(update={
                "operation": "update", "target_ref": added.written[0].reference, "previous_value": "储能",
            })
            await update_user_profile(session, "test-user", MemorySource(now, 2), question, [edit])
            assert {i.value for i in await read_profile(session, "test-user")} == {"光伏", "医学影像"}
            late = await update_user_profile(session, "test-user", MemorySource(now, 3), question, [edit])
            assert not late.processed
            question = "不做光伏，转向光纤传感"
            await update_user_profile(session, "test-user", MemorySource(now, 4), question, [
                candidate("research_topic", ["光伏"], question, operation="forget"),
                candidate("research_topic", ["光纤传感"], question),
            ])
            assert {i.value for i in await read_profile(session, "test-user")} == {"光纤传感", "医学影像"}
    run_postgres(check)


def test_routed_teacher_history_dates_retry_and_topic(run_postgres, monkeypatch):
    from app.modules.conversation.service import ConversationService
    from app.modules.memory.schemas import CAMPUS_TZ, TeacherHistoryQuery

    question = "昨天推荐给我的那几位老师，哪位更适合我？"
    day = datetime(2026, 5, 1, tzinfo=CAMPUS_TZ)
    dated = TeacherHistoryQuery(
        evidence="昨天推荐给我的那几位老师", mode="dates", start_date=day.date(), end_date=day.date(),
        recommendations_only=True,
    )

    async def check(_engine, factory):
        source = await create_conversation(factory)
        dest = await create_conversation(factory)
        selection = dated
        seen = []

        async def route(**kwargs):
            return RouteResult(intent="academic_advisor", reason="历史追问", teacher_history=selection)

        async def answer(state, runtime):
            decision = await route_node(state, runtime)
            ctx = runtime.context
            if decision.goto != "academic_advisor":
                return decision.update
            seen.append(ctx.memory)
            return {"verified_answer": "已复核", "route": "rag", "verified_teacher_ids": ["test"],
                    "verified_citations": [{"teacher_id": "test", "source_type": "teacher", "title": "测试"}]}

        async def add_event(i, when, name, *, displayed=True):
            key = f"{i:032d}"
            async with factory.begin() as session:
                turn = ConversationTurn(
                    conversation_id=source, turn_index=i, attempt_id=key, created_at=when,
                    question="肺部CT" if i == 1 else "教师匹配", status="pending",
                    request_snapshot={"displayed_recommendation_ids": ["a"] if displayed else []},
                )
                session.add(turn)
                await session.flush()
                assert await ConversationService(session).finish_turn(
                    source, turn.id, key, status="answered", route="rag", remember_teacher_event=True,
                    answer_text="肺部ct 影像" if i == 2 else "教师资料",
                    teacher_ids=["a", "b"],
                    citations=[{"source_type": "teacher", "teacher_id": "a", "title": name},
                               {"source_type": "teacher", "teacher_id": "b", "title": "仅查阅"}],
                )
            return key

        before = await add_event(1, day - timedelta(seconds=1), "前天")
        target = await add_event(2, day, "张老师")
        await add_event(3, day + timedelta(hours=20), "查档", displayed=False)
        after = await add_event(4, day + timedelta(days=1), "今天")
        configure_ask(monkeypatch, factory, answer)
        monkeypatch.setattr(intent_router, "route", route)
        async with client() as http:
            async def ask(q=question, **options):
                return event(await http.post("/api/v1/ask", json={
                    "conversation_id": dest, "question": q, **options,
                }), "done")
            await ask()
            assert seen[-1].references == ["episode:" + target]
            assert seen[-1].episodes[0].teachers == ("张老师",)
            assert "2026-05-01" in seen[-1].render()
            await add_event(5, day + timedelta(minutes=1), "后来补录")
            tomorrow = (day + timedelta(days=1)).date()
            selection = dated.model_copy(update={"start_date": tomorrow, "end_date": tomorrow})
            assert (await ask(turn_index=0))["status"] == "answered"
            assert seen[-1].references == ["episode:" + target]
            selection = TeacherHistoryQuery(evidence="上次", mode="latest")
            await ask("上次查阅了哪些老师？")
            assert seen[-1].references == ["episode:" + after]
            selection = TeacherHistoryQuery(evidence="过去做肺部CT", mode="topic", topic="肺部CT")
            await ask("过去做肺部CT的是哪个老师？")
            assert seen[-1].references == ["episode:" + target, "episode:" + before]
            selection = TeacherHistoryQuery(evidence="过去做CT%", mode="topic", topic="CT%")
            assert (await ask("过去做CT%的是谁？"))["status"] == "insufficient_evidence"
            assert (await ask("查哪位老师？"))["status"] == "insufficient_evidence"
            await ask("这次不要参考我的记忆，过去做肺部CT的是哪个老师？")
            assert not seen[-1].episodes
            selection = dated
            await ask("清空我的账号画像")
            assert (await ask())["status"] == "insufficient_evidence"
            async with factory() as session:
                assert not await session.scalar(select(ConversationTurn).where(
                    ConversationTurn.conversation_id == dest,
                    ConversationTurn.request_snapshot["teacher_history_enabled"].as_boolean().is_(True),
                ))

    run_postgres(check)


def test_history_upgrade_only_recovers_active_versions_for_the_owner(run_postgres):
    from sqlalchemy import text
    from app.infra.schema import ensure_schema
    from app.modules.memory.episodes import read_teacher_history
    from app.modules.memory.schemas import TeacherHistoryQuery

    async def check(engine, factory):
        source = await create_conversation(factory)
        async with factory.begin() as session:
            assert not await session.scalar(text("SELECT to_regclass('user_memory_episodes') IS NOT NULL"))
            await session.execute(text("CREATE TABLE user_memory_episodes (turn_id integer, episode_id text)"))
            for i in range(3):
                turn = ConversationTurn(
                    conversation_id=source, turn_index=i, attempt_id=str(i), question="教师资料",
                    status="answered", teacher_ids=["a"], request_snapshot={"displayed_recommendation_ids": ["a"]},
                    citations=[{"source_type": "teacher", "teacher_id": "a", "title": "张老师"}],
                )
                session.add(turn)
                await session.flush()
                if i < 2:  # 仅第一轮匹配。第二轮已重新生成，第三轮未开启历史回顾。
                    await session.execute(text("INSERT INTO user_memory_episodes VALUES (:id, :key)"),
                                          {"id": turn.id, "key": "0" if i == 0 else "old"})

        await ensure_schema(engine)
        await ensure_schema(engine)
        async with factory.begin() as session:
            async def lookup(owner="test-user", *, other=False, refs=None):
                return await read_teacher_history(
                    session, user_id=owner, conversation_id=source, previous_refs=refs,
                    query=TeacherHistoryQuery(mode="latest", evidence="上次", other_conversation=other),
                )

            assert [row.episode_id for row in await lookup()] == ["0"]
            assert not await lookup("another-user", refs=["episode:0"])
            assert not await lookup(other=True)
            assert not await lookup(refs=["episode:old"])
            assert not await lookup(refs=[])
            await session.execute(text("DELETE FROM conversations WHERE conversation_id = :id"), {"id": source})
            assert not await lookup(refs=["episode:0"])

    run_postgres(check)
