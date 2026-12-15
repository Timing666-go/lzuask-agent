import json

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.core.model_context import fit_messages, message_tokens, estimate_text_tokens
from app.core.relevant_text import excerpt, receipt
from app.modules.ask.agent.evidence import pack_tool_results
from app.modules.ask.agent.schemas import LzuAgentContext
from app.modules.ask.agent.output import TeacherIdRedactor
from app.modules.ask.agent.recommendations import pack_evidence

QUERY = "光纤传感"
DOCUMENT = "开头" * 3000 + QUERY + "项目" + "尾段" * 1300


def test_rank_before_pruning_and_keep_late_quote():
    msg = ToolMessage("[c1] 无关资料\n[c2] " + DOCUMENT, name="retrieve_teacher_kb", tool_call_id="x")
    for limit in (120, 200, 290):
        rows = pack_tool_results([msg], str, limit, question=QUERY)
        assert len(rows) == 1 and rows[0].startswith("[c2] ") and QUERY in rows[0]
        assert estimate_text_tokens(json.dumps(rows, ensure_ascii=False)) <= limit
    assert excerpt(DOCUMENT, QUERY, 160) in DOCUMENT


def test_all_identifiers_survive_when_only_metadata_fits():
    rows = [f"[c{i}] 姓名：张{i}；{DOCUMENT}\n教师ID：id{i:04}" for i in range(20)]
    short = receipt("\n".join(rows), QUERY, 1000)
    assert estimate_text_tokens(short) <= 1000
    assert all(f"[c{i}] 教师ID：id{i:04}" in short for i in range(20))
    smaller = receipt(short, QUERY, 300)
    assert estimate_text_tokens(smaller) <= 300
    for line in smaller.splitlines():
        if line.startswith("[c"):
            assert "教师ID：id" in line and len(line.split()[1]) == len("教师ID：id0000")


def test_oversize_history_does_not_block_previous_scope():
    messages = [HumanMessage("仅限信息学院"), AIMessage("好的"), HumanMessage("问方向"),
                AIMessage(DOCUMENT), HumanMessage("再推荐几位")]
    result = fit_messages(messages, 500)
    assert result[0].text == "仅限信息学院" and result[-1] is messages[-1]
    assert sum(map(message_tokens, result)) <= 500


def test_recommendation_includes_partial_file_and_verifiable_quote():
    context = LzuAgentContext("user", "conversation", retriever=None, question=QUERY)
    context.tool_results.append(ToolMessage(DOCUMENT, name="search_user_attachments", tool_call_id="x"))
    cid = context.collector.register_teacher_citation("teacher01", "张三", "学院", "", "", "", DOCUMENT)
    rows, offered = pack_evidence(context, TeacherIdRedactor([]), 780)
    assert rows[0]["purpose"] == "attachment" and QUERY in rows[0]["text"]
    assert QUERY in offered[cid].text and offered[cid].text in DOCUMENT
    assert estimate_text_tokens(json.dumps(rows, ensure_ascii=False)) <= 780
