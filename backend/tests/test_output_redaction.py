import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langgraph.config import get_stream_writer
from langgraph.runtime import Runtime

from app.core.redaction import MAX_PENDING_CHARS, RedactionBuffer, redact_fields, redact_text
from app.modules.ask.agent.schemas import LzuAgentContext
from app.modules.conversation.models import ConversationTurn
from app.modules.proposal import generator
from app.modules.proposal.schemas import ProposalContent
from tests.test_ask_retry import client, configure_ask, create_conversation, event


@pytest.mark.parametrize(("secret", "replacement"), [
    ("13812345678", "【手机隐藏】"),
    ("+86 138 1234 5678", "【手机隐藏】"),
    ("138-1234-5678", "【手机隐藏】"),
    ("11010519491231002X", "【身份证隐藏】"),
    ("sk-abcdef1234567890", "【密钥隐藏】"),
    ("Bearer  abc.def/ghi+123==", "【密钥隐藏】"),
])
def test_every_split_keeps_unconfirmed_text_private(secret, replacement):
    for i in range(len(secret) + 1):
        buffer = RedactionBuffer()
        assert buffer.feed("联系方式是" + secret[:i]) == "联系方式是"
        assert buffer.feed(secret[i:]) == ""
        assert buffer.flush() == replacement
        assert buffer.flush() == ""
    text = f"研究方向为AI，联系{secret}。[c1] 2026 年，10.1234/abcd"
    expected = text.replace(secret, replacement)
    buffer = RedactionBuffer()
    assert "".join(buffer.feed(c) for c in text) + buffer.flush() == expected
    assert redact_text(text) == redact_text(expected) == expected


def test_sliding_window_keeps_chinese_fast_and_long_links_intact():
    buffer = RedactionBuffer()
    assert MAX_PENDING_CHARS == 128
    assert buffer.feed("中文直接显示") == "中文直接显示"
    link = "https://example.org/" + "a" * 4096
    assert buffer.feed(link) == link[:-128]
    assert len(buffer._pending) == 128
    assert buffer.feed("。") == link[-128:] + "。"
    assert buffer.flush() == ""


@pytest.mark.parametrize("value", [
    "sk-" + "abc-123_" * 512,
    "Bearer " + "abc.def/ghi+" * 300 + "==",
    "Bearer" + " " * 512 + "x" * 512,
    "sk-" + "a" * 256 + "，Bearer " + "b" * 512,
    "a" * 126 + "138 1234 5678" + "b" * 123,
    "a" * 126 + "11010519491231002X" + "b" * 123,
    "138123456789" + "x" * 127,
    "9" * 300 + "13812345678",
])
def test_window_overflow_matches_full_redaction(value):
    for size in (1, 127, 128, 129, len(value)):
        buffer = RedactionBuffer()
        expected = redact_text(value)
        sent = ""
        for offset in range(0, len(value), size):
            sent += buffer.feed(value[offset:offset + size])
            assert len(buffer._pending) <= MAX_PENDING_CHARS
            assert expected.startswith(sent)
        assert sent + buffer.flush() == expected
        assert buffer.feed("新一轮。") == "新一轮。"


def test_overlong_key_stops_masking_at_delimiter_in_same_chunk():
    buffer = RedactionBuffer()
    assert buffer.feed("密钥sk-" + "x" * 128) == "密钥【密钥隐藏】"
    assert buffer.feed("y" * 4096 + "，电话13812345678。") == "，电话【手机隐藏】。"
    assert buffer.flush() == ""


def test_emails_are_public_without_teacher_evidence():
    raw = "请联系student.one+lab@foo.edu.cn 或 lab@lzu.edu.cn，电话13812345678"
    expected = raw.replace("13812345678", "【手机隐藏】")
    assert redact_text(raw) == expected
    for i in range(len(raw) + 1):
        buffer = RedactionBuffer()
        assert buffer.feed(raw[:i]) + buffer.feed(raw[i:]) + buffer.flush() == expected
    for module, field in [("team", "note"), ("project", "summary"), ("ask", "excerpt")]:
        assert redact_fields(module, {field: raw}) == {field: expected}


def test_structured_results_keep_machine_fields_and_inputs():
    phone = "13812345678"
    for module, value in [
        ("team", {"roles": [{"query": phone}], "plans": [{"members": [{"reason": phone}]}]}),
        ("channel", {"warnings": [phone], "companies": [{"sources": [{"title": phone}]}]}),
        ("project", {"guide_fields": {"lead_requirement": phone}, "tags": [phone], "summary": phone}),
        ("proposal", {"sections": [{"markdown": phone, "heading": phone}], "sources": [{"excerpt": phone}]}),
    ]:
        ids = {"teacher_id": phone, "project_code": phone, "source_url": "https://test/" + phone}
        original = json.dumps(value)
        cleaned = redact_fields(module, {**value, **ids})
        assert all(cleaned[key] == v for key, v in ids.items())
        assert phone not in json.dumps({key: cleaned[key] for key in value})
        assert json.dumps(value) == original


def test_ask_stream_done_storage_and_replay(run_postgres, monkeypatch):
    async def check(_engine, factory):
        async def node(state, runtime: Runtime[LzuAgentContext]):
            collector = runtime.context.collector
            collector.register_teacher_citation(
                "demo-001", "兰剑", "信息科学与工程学院", "", "", "档案",
                "邮箱：lab@lzu.edu.cn，手机号13812345678",
            )
            text = "教师邮箱lab@lzu.edu.cn[c1]，私人邮箱student@lzu.edu.cn，电话13812345678"
            for char in text:
                get_stream_writer()(("delta", {"text": char}))
            return {"route": "rag", "verified_answer": text, "verified_teacher_ids": ["demo-001"],
                    "verified_citations": list(collector.citations_by_id.values())}

        configure_ask(monkeypatch, factory, node)
        cid = await create_conversation(factory)
        body = {"conversation_id": cid, "question": "如何联系老师", "client_turn_id": str(uuid4())}
        async with client() as http:
            response = await http.post("/api/v1/ask", json=body)
            answer = event(response, "done")
            parts = [json.loads(frame.split("data: ", 1)[1])["text"]
                     for frame in response.text.split("\n\n") if frame.startswith("event: delta\n")]
            expected = "教师邮箱lab@lzu.edu.cn[c1]，私人邮箱student@lzu.edu.cn，电话【手机隐藏】"
            assert "".join(parts) == answer["answer"] == expected
            assert answer["citations"][0]["excerpt"] == "邮箱：lab@lzu.edu.cn，手机号【手机隐藏】"
            async with factory.begin() as session:
                turn = await session.get(ConversationTurn, answer["turn_id"])
                assert turn.answer_text == expected and turn.citations == answer["citations"]
                # 模拟上线前已存过明文的旧回答。
                turn.answer_text = expected.replace("【手机隐藏】", "13812345678")
            assert event(await http.post("/api/v1/ask", json=body), "done") == answer
            turns = (await http.get(f"/api/v1/conversations/{cid}")).json()["data"]["turns"]
            assert turns[0]["answer"]["answer"] == expected

    run_postgres(check)


def test_proposal_cumulative_previews_never_publish_a_partial_secret(monkeypatch):
    sections = [{"section_id": "s1", "markdown": "项目联系人138 1234 5678"},
                {"section_id": "s2", "markdown": "邮箱a.user@example.org。"},
                {"section_id": "s3", "markdown": "密钥sk-" + "a" * 256 + "。"}]
    raw = json.dumps({"title": "申请书", "sections": sections}, ensure_ascii=False)
    monkeypatch.setattr(generator, "monotonic", iter(range(1, 10000)).__next__)
    sent = {}

    async def stream(*args, **kwargs):
        for c in raw:
            yield SimpleNamespace(tool_call_chunks=[{"args": c}])

    async def emit(event, payload):
        key = payload["section_id"]
        previous = "" if payload["reset"] else sent[key]
        sent[key] = previous + payload["text"]
        assert redact_text(sections[int(key[1]) - 1]["markdown"]).startswith(sent[key])

    asyncio.run(generator._write(SimpleNamespace(astream=stream), [], ProposalContent, emit))
    assert sent == {"s1": "项目联系人【手机隐藏】", "s2": "邮箱a.user@example.org。", "s3": "密钥【密钥隐藏】。"}
