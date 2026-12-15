"""找教师上下文整改的确定性回归（A01–A11）。不连接模型、向量库或付费接口。"""
import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.core.model_context import estimate_text_tokens
from app.modules.ask.agent import output as output_module
from app.modules.ask.agent.condense import CondensedEvidence, PassageChoice, condense_missing
from app.modules.ask.agent.evidence import (
    collect_evidence_candidates, missing_named_candidates, pack_collected_evidence,
)
from app.modules.ask.agent.orchestrator import _apply_task_constraints
from app.modules.ask.agent.schemas import EvidenceCollector, RouteResult
from app.modules.ask.agent.tools import (
    _decode_cursor, _encode_cursor, _cursor_signature, _complete_attachment_text, search_teachers_sql,
)
from app.modules.teacher.scope import TeacherScope, resolve_college
from app.modules.teacher.passages import select_teacher_excerpt
from app.infra.faculty_db import faculty_repo


def _ctx(**overrides):
    base = dict(
        collector=EvidenceCollector(), named_teacher_ids=(), lookup_scope=TeacherScope(),
        question="", tool_results=[], extraction_used=False, excluded_recommendation_ids=(),
        previous_constraints={}, teacher_scope=TeacherScope(), previous_teacher_ids=(),
        resolved_teacher_ids=(), paper_year_from=None, recommendation_limit=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _cite(collector, teacher_id, text, *, source_id="", excerpt=None, name=None, rank=None):
    return collector.register_teacher_citation(
        teacher_id=teacher_id, name=name or teacher_id, college="信息科学与工程学院",
        source_url="", fetched_at="2026-01-01", section_label="档案",
        excerpt=excerpt or text[:120], evidence_text=text, source_id=source_id, rank=rank,
    )


def _run_tool(ctx, **kwargs):
    return asyncio.run(search_teachers_sql.coroutine(runtime=SimpleNamespace(context=ctx), **kwargs))


# A01/A02：短名单完整性、游标可续页、游标不能跨条件复用
def test_sql_short_list_keeps_identity_and_pages_with_cursor():
    rows = faculty_repo.search_teachers(limit=1)
    if not rows:
        pytest.skip("教师库为空")
    college = rows[0]["college"]
    ctx = _ctx()
    first = json.loads(_run_tool(ctx, college=college, limit=4))
    assert first["status"] == "ok" and first["items"]
    for item in first["items"]:
        assert set(item) == {"name", "college", "title", "teacher_id", "citation_id"}
        assert all(item[k] for k in ("name", "college", "teacher_id", "citation_id"))
    # 结果不超过回执保险阈值（字符与 token 双阈值），且没有半截 JSON
    assert len(json.dumps(first, ensure_ascii=False, separators=(",", ":"))) <= 2200
    assert estimate_text_tokens(json.dumps(first, ensure_ascii=False, separators=(",", ":"))) <= 1200

    seen = [item["teacher_id"] for item in first["items"]]
    if first["has_more"]:
        second = json.loads(_run_tool(ctx, college=college, limit=4, cursor=first["next_cursor"]))
        assert second["status"] == "ok"
        assert not set(seen) & {item["teacher_id"] for item in second["items"]}
        assert first["next_cursor"] != second["next_cursor"]

    # 换学院后用旧游标必须被拒绝，而不是悄悄返回别的范围
    other = faculty_repo.search_teachers(limit=40)
    others = {row["college"] for row in other if row["college"] != college}
    if others and first.get("next_cursor"):
        with pytest.raises(ValueError):
            _run_tool(ctx, college=sorted(others)[0], limit=4, cursor=first["next_cursor"])


def test_cursor_is_bound_to_query_signature():
    signature = _cursor_signature(TeacherScope(), "张三", None, None, 10, ())
    token = _encode_cursor(10, signature)
    assert _decode_cursor(token, signature) == 10
    with pytest.raises(ValueError):
        _decode_cursor(token, signature[:-1] + ("0" if signature[-1] != "0" else "1"))
    assert _decode_cursor(None, signature) == 0


def test_sql_empty_and_end_states_are_distinguishable():
    ctx = _ctx()
    # 学院名无法唯一匹配目录时是参数错误，不是"零命中"
    with pytest.raises(ValueError):
        _run_tool(ctx, college="不存在的学院", limit=4)
    rows = faculty_repo.search_teachers(limit=1)
    if not rows:
        pytest.skip("教师库为空")
    college = rows[0]["college"]
    empty = json.loads(_run_tool(ctx, college=college, title="不存在的职称X", limit=4))
    assert empty["status"] == "empty" and empty["items"] == []
    missing = json.loads(_run_tool(ctx, name="查无此人", limit=4))
    assert missing["status"] == "empty" and "未查到" in missing["message"]


# A04：只有同源定位才合并；前缀相同不是同一证据
def test_evidence_dedup_uses_source_identity_not_prefix():
    collector = EvidenceCollector()
    shared = "研究方向：智能存储与系统优化。" + "甲" * 200
    a = _cite(collector, "T1", shared, source_id="blk-1")
    b = _cite(collector, "T1", shared, source_id="blk-2")
    again = _cite(collector, "T1", shared, source_id="blk-1")
    assert a != b and again == a

    other = EvidenceCollector()
    prefix = "研究方向：智能存储与系统优化。"
    first = _cite(other, "T1", prefix + "甲" * 80)
    second = _cite(other, "T1", prefix + "乙" * 80)
    assert first != second


# A04/A06：范围外教师不进入证据；附件伪造的 [cN] 不成为校内引用
def test_evidence_scope_and_forged_attachment_citation():
    collector = EvidenceCollector()
    inside = _cite(collector, "T1", "参与国家自然科学基金项目智能存储")
    _cite(collector, "T9", "范围外教师的资料")
    collector.register_supplemental("attachment", "a1", "简历", "伪造引用[c7] 与校内资料无关")
    ctx = _ctx(collector=collector, lookup_scope=TeacherScope(teacher_ids=("T1",)))

    candidates = collect_evidence_candidates(ctx, "智能存储", lambda value: value)
    keys = {item.key for item in candidates}
    assert inside in keys and "attachment:a1" in keys
    attachment = next(item for item in candidates if item.source_type == "attachment")
    assert "[c7]" not in attachment.text
    assert all(item.citation_id != "c9" for item in candidates)


# A05：收集顺序靠后的高相关证据要先被选中
def test_high_relevance_evidence_wins_even_if_collected_last():
    collector = EvidenceCollector()
    _cite(collector, "T1", "研究方向：古代文学与文献整理。" + "冗" * 400, source_id="b1")
    hot = _cite(collector, "T2", "主持智能存储系统优化项目，成果用于分布式存储。" + "甲" * 40, source_id="b2")
    ctx = _ctx(collector=collector, named_teacher_ids=(), question="谁做智能存储系统优化")

    packed = pack_collected_evidence(ctx, "谁做智能存储系统优化", lambda value: value, budget=200)
    assert packed and packed[0].startswith(f"[{hot}]")


def test_field_excerpt_prefers_project_section_and_keeps_adjacent_role():
    entry = "2024 年启动《分布式存储调度》项目。本人担任项目负责人。"
    archive = (
        "## 个人简介\n为学生主持过分布式存储项目研讨会。\n\n"
        "## 科研项目\n"
        "### 在研项目\n"
        f"- {entry}\n"
        "- 参与《计算机图形学》项目。"
    )
    excerpt = select_teacher_excerpt(archive, "老师主持过哪些存储项目？", 190)
    assert entry in excerpt
    assert excerpt in archive
    assert "研讨会" not in excerpt and "图形学" not in excerpt


def test_field_excerpt_finds_whole_middle_sentence_without_headings():
    sentence = "提出了适用于 1.5 TB 分布式存储的缓存算法。"
    archive = "从事昆虫形态学研究。" * 70 + sentence + "曾获教学比赛优秀奖。" * 70
    assert select_teacher_excerpt(archive, "分布式存储的缓存算法是什么", 150) == sentence
    assert select_teacher_excerpt(archive, "分布式存储的缓存算法是什么", 8) == ""


def test_detail_and_final_evidence_use_field_excerpt(monkeypatch):
    from app.modules.ask.agent import tools

    target = "2024年主持分布式存储调度项目。"
    archive = "## 个人简介\n" + "校内服务工作。" * 400 + "\n\n## 科研项目\n" + target
    teacher = {"teacher_id": "T1", "name": "示例教师", "college": "信息科学与工程学院"}
    monkeypatch.setattr(tools.faculty_repo, "get_teacher", lambda _teacher_id: teacher)
    monkeypatch.setattr(tools, "read_teacher_markdown", lambda _teacher_id: archive)
    ctx = _ctx(question="这位老师主持过哪些存储项目？", named_teacher_ids=("T1",))
    detail = json.loads(asyncio.run(tools.get_teacher_detail.coroutine(
        teacher_id="T1", runtime=SimpleNamespace(context=ctx),
    )))
    assert detail["excerpt"] == target
    assert archive in ctx.collector.evidence_by_id[detail["citation_id"]]
    packed = pack_collected_evidence(ctx, ctx.question, lambda text: text, budget=220)
    assert len(packed) == 1 and packed[0].endswith(target)
    assert "示例教师" in packed[0] and "校内服务" not in packed[0]


def test_short_requested_field_fits_and_does_not_trigger_condense():
    ctx = _ctx(question="老师的邮箱是什么", named_teacher_ids=("T1",))
    address = "邮箱：example@example.test"
    cid = _cite(ctx.collector, "T1", address, source_id="directory")
    _cite(ctx.collector, "T1", "从事机器学习和优化算法研究。" * 80, source_id="research", rank=1)

    packed = pack_collected_evidence(ctx, ctx.question, lambda text: text, budget=200)
    assert packed[0].startswith(f"[{cid}]") and address in packed[0]
    assert missing_named_candidates(ctx, packed, ctx.question) == []


def test_general_profile_question_keeps_full_short_record():
    ctx = _ctx(question="请详细介绍这位老师", named_teacher_ids=("T1",))
    profile = "姓名：示例教师\n学院：信息学院\n职称：教授\n获教学一等奖。\n曾任实验室主任。"
    _cite(ctx.collector, "T1", profile, source_id="directory")
    packed = pack_collected_evidence(ctx, ctx.question, lambda text: text, budget=500)
    assert len(packed) == 1 and packed[0].endswith(profile)


def test_teacher_pack_keeps_one_whole_sentence_when_two_overrun_serialized_budget():
    ctx = _ctx(question="这位老师在智能存储方面的研究方向是什么？")
    first = "研究方向：智能存储。"
    second = "研究方向：分布式文件系统。"
    cid = _cite(ctx.collector, "T1", f"{first}\n{second}", name="示例教师")
    first_entry = f"[{cid}] 示例教师（信息科学与工程学院）\n{first}"
    two_entries = f"{first_entry}\n…\n{second}"
    budget = estimate_text_tokens(json.dumps(two_entries, ensure_ascii=False)) + 3

    assert pack_collected_evidence(ctx, ctx.question, lambda text: text, budget) == [first_entry]


def test_named_teacher_coverage_is_reported_before_condense():
    collector = EvidenceCollector()
    named = _cite(collector, "T1", "点名教师的关键项目：智能存储" + "甲" * 600, source_id="n1")
    _cite(collector, "T2", "背景材料" + "乙" * 600, source_id="f1")
    ctx = _ctx(collector=collector, named_teacher_ids=("T1",), question="T1 的项目")

    packed = pack_collected_evidence(ctx, "T1 的项目", lambda value: value, budget=28)
    missing = missing_named_candidates(ctx, packed, "T1 的项目")
    assert [item.citation_id for item in missing] == [named]


# A03：作答装配只读证据区，不携带原始工具轨迹
def test_answer_evidence_ignores_raw_tool_trajectory():
    ctx = _ctx(tool_results=[SimpleNamespace(name="search_teachers_sql", text="原始长轨迹" * 500)])
    packed = pack_collected_evidence(ctx, "问题", lambda value: value, budget=4000)
    assert packed == []
    assert "原始长轨迹" not in json.dumps(packed, ensure_ascii=False)


# A07：查证笔记能恢复已核实的人与证据编号
def test_research_notes_restore_verified_names_and_citations():
    collector = EvidenceCollector()
    collector.record_outcome(
        "search_teachers_sql", "ok", "从偏移 0 起返回 2 位：张三(T1)、李四(T2)",
        citation_ids=["c1", "c2"], has_more=True,
    )
    collector.record_outcome("search_teacher_papers", "failed", "OpenAlex 当前限流")
    collector.note_budget("工具调用上限")
    notes = collector.render_notes()
    assert "张三(T1)" in notes and "c1" in notes and "下一页" in notes
    assert "限流" in notes and "工具调用上限" in notes
    assert "程序根据实际工具结果生成" in notes


# A08：继承、覆盖、清除、新话题
def _route(**fields):
    return RouteResult(intent="academic_advisor", reason="r", **fields)


def test_cross_turn_constraints_inherit_override_clear_and_reset():
    previous = {
        "college": "信息科学与工程学院", "paper_year_from": 2023,
        "displayed_recommendation_ids": ["T5"],
    }

    ctx = _ctx(previous_constraints=previous)
    _apply_task_constraints(_route(follow_up=True), ctx)
    assert ctx.teacher_scope.college == "信息科学与工程学院" and ctx.paper_year_from == 2023

    ctx = _ctx(previous_constraints=previous)
    _apply_task_constraints(_route(exclude_previous_recommendations=True, follow_up=True), ctx)
    assert ctx.excluded_recommendation_ids == ("T5",)

    ctx = _ctx(previous_constraints=previous)
    _apply_task_constraints(_route(new_topic=True), ctx)
    assert ctx.paper_year_from is None and ctx.excluded_recommendation_ids == ()

    ctx = _ctx(previous_constraints=previous)
    _apply_task_constraints(_route(clear_college_filter=True, follow_up=True), ctx)
    assert ctx.teacher_scope.college is None
    assert ctx.paper_year_from == 2023  # 只清除学院，不连带清掉时间条件

    ctx = _ctx(previous_constraints=previous)
    _apply_task_constraints(_route(college_filter="化学化工学院"), ctx)
    assert ctx.teacher_scope.college == resolve_college("化学化工学院")
    assert ctx.paper_year_from is None  # 换任务范围时不继承旧年份


# A09：附件全文不再截 5 万字；旧截断件有界重解析并如实标记
def test_attachment_full_text_is_not_truncated_and_legacy_is_flagged():
    short = SimpleNamespace(attachment_id="a1", full_text="正文" * 100, file_path="x")
    text, incomplete = asyncio.run(_complete_attachment_text(_ctx(), short))
    assert text == short.full_text and incomplete is False

    legacy = SimpleNamespace(attachment_id="a2", full_text="字" * 50000, file_path="")
    text, incomplete = asyncio.run(_complete_attachment_text(_ctx(), legacy))
    assert len(text) == 50000 and incomplete is True


# A03/A04：知识库父块按 token 收口，只丢尾部低名次条目，每条 ID 与章节保持完整
class _Chunk(SimpleNamespace):
    pass


class _FakeRetriever:
    def __init__(self, chunks):
        self._chunks = chunks
        self.incomplete = False

    async def retrieve_teachers(self, **_kwargs):
        return SimpleNamespace(chunks=self._chunks, incomplete=False)


def test_kb_blocks_are_trimmed_by_tokens_without_cutting_ids():
    from app.modules.ask.agent.tools import retrieve_teacher_kb

    chunk = _Chunk(
        teacher_id="T1", name="张三", college="信息科学与工程学院", title="教授",
        source_url="", fetched_at="2026-01-01", section_path=("科研项目",),
        content=(
            "主持智能存储系统优化项目，负责智能分布式存储系统中的调度、查询、"
            "性能诊断、跨节点容错策略评估以及端到端数据一致性验证。"
        ).rstrip("。") * 3 + "。", parent_id="p1",
    )
    chunks = [_Chunk(**{**chunk.__dict__, "parent_id": f"p{i}"}) for i in range(6)]
    ctx = _ctx(retriever=_FakeRetriever(chunks), question="谁做智能存储")
    receipt = asyncio.run(retrieve_teacher_kb.coroutine(
        runtime=SimpleNamespace(context=ctx), queries=["智能存储"], top_k=6,
    ))
    payload = json.loads(receipt)
    assert payload["status"] == "ok" and 0 < len(payload["items"]) < 6
    assert len(receipt) <= 2200 and estimate_text_tokens(receipt) <= 1200
    for item in payload["items"]:
        assert item["citation_id"] and item["teacher_id"] and item["section"]
        assert item["excerpt"] and not item["excerpt"].endswith("…")
        assert item["excerpt"] in chunk.content and item["excerpt"].endswith("。")
    assert payload["registered"] == len(ctx.collector.citations_by_id) == 6
    assert ctx.collector.evidence_by_id["c6"] == chunks[-1].content
    assert len(collect_evidence_candidates(ctx, ctx.question, str)) == 6
    from app.modules.ask.agent.tools import read_evidence
    assert "c6" not in {i["citation_id"] for i in payload["items"]}
    raw = asyncio.run(read_evidence.coroutine(
        runtime=SimpleNamespace(context=ctx), evidence_id="[c6]", query="智能存储",
    ))
    assert json.loads(raw)["excerpt"] == chunks[-1].content
    with pytest.raises(ValueError):
        asyncio.run(read_evidence.coroutine(
            runtime=SimpleNamespace(context=_ctx()), evidence_id="c6", query="智能存储",
        ))


# A03：多条工具回执逐条完整，绝不在中文长回执中间截断
def test_multi_tool_receipts_stay_whole_within_budget():
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from app.core.config import settings
    from app.core.model_context import message_tokens
    from app.modules.memory.context import MemorySelection, fit_memory_messages

    def receipt(cid, chars):
        return json.dumps({"status": "ok", "items": [{"citation_id": cid, "excerpt": "甲" * chars}]},
                          ensure_ascii=False)

    calls = AIMessage("", tool_calls=[dict(name="retrieve_teacher_kb", args={}, id=str(i)) for i in range(3)])
    replies = [ToolMessage(receipt(f"c{i}", 200), name="retrieve_teacher_kb", tool_call_id=str(i))
               for i in range(3)]
    messages = [HumanMessage("对比三位老师"), calls, *replies]
    system_tokens = 900
    budget = settings.app.input_token_budget - system_tokens - 600

    packed = fit_memory_messages(messages, budget, MemorySelection())
    assert sum(map(message_tokens, packed)) <= budget
    kept = [m for m in packed if isinstance(m, ToolMessage)]
    assert len(kept) == 3
    for original, kept_message in zip(replies, kept):
        assert kept_message.text == original.text  # 没有省略号，没有半截 JSON
    assert all(json.loads(m.text)["items"][0]["citation_id"] for m in kept)

    # 回执按 token 收口后，最坏情况（3 条都顶到 1200 token）离 16K 预算仍有余量，
    # 因此真实装配不会走到按字符硬切回执的分支。
    worst = sum(message_tokens(ToolMessage("甲" * 400, tool_call_id=str(i))) for i in range(3))
    assert worst + system_tokens + 1200 <= settings.app.input_token_budget


# A09：附件回查的权限与时效条件收在 SQL 层，跨账号/已过期/未就绪都查不出来
def test_attachment_lookup_is_scoped_to_owner_ready_and_unexpired():
    from app.modules.ask.agent.tools import _usable_attachment_query

    statement = _usable_attachment_query("u1", ["a1", "a2"], datetime.now(timezone.utc))
    sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
    for column in ("attachments.user_id", "attachments.attachment_id", "attachments.status", "attachments.expires_at"):
        assert column in sql
    assert "'u1'" in sql and "'ready'" in sql


# A09：向量零命中走全文回退，尾部条款也能被定向摘出来；索引异常单独标"不完整"
class _FakeSession:
    def __init__(self, rows):
        self._rows = rows

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def scalars(self, _statement):
        return SimpleNamespace(all=lambda: self._rows)


def _attachment_row(text):
    return SimpleNamespace(
        attachment_id="a1", index_key="a1", filename="培养方案.pdf", full_text=text, file_path="",
        status="ready",
    )


def _attachment_ctx(retriever):
    return _ctx(attachment_ids=["a1"], user_id="u1", retriever=retriever, question="转专业条件")


def test_attachment_zero_hit_falls_back_to_tail_clause(monkeypatch):
    import app.modules.ask.agent.tools as tools_module
    from app.modules.ask.agent.tools import search_user_attachments

    text = "附件正文" * 7500 + "第十二条 转专业需通过学院考核。"   # 超过旧 5 万字截断线，目标在尾部
    monkeypatch.setattr(tools_module, "AsyncSessionFactory", lambda: _FakeSession([_attachment_row(text)]))

    class _EmptyRetriever:
        async def retrieve_attachments(self, **_kwargs):
            return []

    ctx = _attachment_ctx(_EmptyRetriever())
    payload = json.loads(asyncio.run(search_user_attachments.coroutine(
        runtime=SimpleNamespace(context=ctx), query="转专业条件",
    )))
    assert payload["status"] == "ok" and payload["items"]
    item = payload["items"][0]
    assert item["source"] == "full_text_fallback"
    assert "转专业需通过" in item["excerpt"] and "incomplete_source" not in item

    class _BrokenRetriever:
        async def retrieve_attachments(self, **_kwargs):
            raise TimeoutError

    ctx = _attachment_ctx(_BrokenRetriever())
    payload = json.loads(asyncio.run(search_user_attachments.coroutine(
        runtime=SimpleNamespace(context=ctx), query="转专业条件",
    )))
    assert payload["status"] == "partial" and "转专业需通过" in payload["items"][0]["excerpt"]
    assert ctx.incomplete_evidence is True


# A10：输出触顶被标记，正常结束不误标
class _FakeChunk:
    def __init__(self, text, finish_reason=None):
        self.text = text
        self.response_metadata = {"finish_reason": finish_reason}


class _FakeStream:
    def __init__(self, chunks):
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk


class _FakeModel:
    def __init__(self, chunks):
        self._chunks = chunks

    def astream(self, _messages):
        return _FakeStream(self._chunks)


def _stream(chunks, monkeypatch):
    monkeypatch.setattr(output_module, "get_stream_writer", lambda: (lambda event: None))
    return asyncio.run(output_module.stream_answer(_FakeModel(chunks), []))


def test_stream_marks_output_incomplete_only_on_length(monkeypatch):
    answer = _stream([_FakeChunk("前半句", "length")], monkeypatch)
    assert answer.text == "前半句" and answer.response_metadata["output_incomplete"] is True

    answer = _stream([_FakeChunk("完整回答", "stop")], monkeypatch)
    assert answer.response_metadata["output_incomplete"] is False

    answer = _stream([_FakeChunk("没有结束原因")], monkeypatch)
    assert answer.response_metadata["output_incomplete"] is False


# A11：压缩兜底只在一处触发、只接受可回查条目，失败回退
class _FakeStructured:
    def __init__(self, result):
        self._result = result

    async def ainvoke(self, _prompt):
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


class _FakeCondenseModel:
    def __init__(self, result):
        self._result = result

    def with_structured_output(self, _schema, method=None):
        return _FakeStructured(self._result)


def _condense_ctx(source_text, *, used=False):
    collector = EvidenceCollector()
    cid = _cite(collector, "T1", source_text, source_id="b1")
    ctx = _ctx(collector=collector, question="智能存储")
    ctx.extraction_used = used
    candidate = collect_evidence_candidates(ctx, "智能存储", lambda value: value)[0]
    return ctx, candidate, cid


def test_condense_restores_middle_passage_by_id_and_runs_once():
    original = "主持智能存储系统优化项目，负责分布式存储调度。"
    source = "开展其他研究。" * 100 + original + "曾获教学奖。" * 100
    ctx, candidate, cid = _condense_ctx(source)
    good = CondensedEvidence(items=[PassageChoice(evidence_id=cid, passage_index=1)])
    result = asyncio.run(condense_missing(_FakeCondenseModel(good), ctx, [candidate], budget=600))
    assert result == {cid: original}
    assert ctx.extraction_used is True

    # 同一轮第二次不再调用
    assert asyncio.run(condense_missing(_FakeCondenseModel(good), ctx, [candidate], budget=600)) == {}


def test_condense_rejects_unknown_passages_generated_claims_and_errors():
    source = "主持智能存储系统优化项目。" * 3
    ctx, candidate, cid = _condense_ctx(source)
    unknown = CondensedEvidence(items=[PassageChoice(evidence_id="c9", passage_index=1)])
    assert asyncio.run(condense_missing(_FakeCondenseModel(unknown), ctx, [candidate], budget=600)) == {}
    assert ctx.extraction_used

    ctx, candidate, cid = _condense_ctx(source)
    ungrounded = CondensedEvidence(items=[PassageChoice(evidence_id=cid, passage_index=2)])
    assert asyncio.run(condense_missing(_FakeCondenseModel(ungrounded), ctx, [candidate], budget=600)) == {}
    assert ctx.extraction_used

    ctx, candidate, cid = _condense_ctx(source)
    generated_claim = {"items": [{"evidence_id": cid, "passage_index": 1, "point": "主持五项重大项目"}]}
    assert asyncio.run(condense_missing(
        _FakeCondenseModel(generated_claim), ctx, [candidate], budget=600)) == {}

    ctx, candidate, cid = _condense_ctx(source)
    assert asyncio.run(condense_missing(
        _FakeCondenseModel(TimeoutError()), ctx, [candidate], budget=600)) == {}

    # 没有剩余额度时直接跳过
    ctx, candidate, cid = _condense_ctx(source)
    assert asyncio.run(condense_missing(
        _FakeCondenseModel(None), ctx, [candidate], budget=0)) == {}
    assert not ctx.extraction_used


def test_condense_requires_actual_reduction():
    source = "主持智能存储系统优化项目。"
    ctx, candidate, cid = _condense_ctx(source)
    no_gain = CondensedEvidence(items=[PassageChoice(evidence_id=cid, passage_index=1)])
    assert asyncio.run(condense_missing(_FakeCondenseModel(no_gain), ctx, [candidate], budget=600)) == {}
    assert not ctx.extraction_used


def test_attachment_search_checks_files_not_represented_by_vector_hits(monkeypatch):
    from app.modules.ask.agent import tools
    rows = [_attachment_row("文件甲"), _attachment_row("背景" * 27000 + "文件乙要求由医学院牵头。")]
    rows[1].filename, rows[1].index_key, rows[1].attachment_id = "乙.pdf", "version-B", "a2"
    monkeypatch.setattr(tools, "AsyncSessionFactory", lambda: _FakeSession(rows))

    class Retriever:
        async def retrieve_attachments(self, **kwargs):
            return [SimpleNamespace(attachment_id=key, filename="甲.pdf", content="甲的向量命中段")
                    for key in ("a1", "outside")]

    ctx = _ctx(attachment_ids=["a1", "a2"], user_id="u1", retriever=Retriever(), question="谁牵头")
    payload = json.loads(asyncio.run(tools.search_user_attachments.coroutine(
        runtime=SimpleNamespace(context=ctx), query="谁牵头",
    )))
    assert len(payload["items"]) == 2
    assert "甲的向量命中段" in payload["items"][0]["excerpt"]
    assert "医学院牵头" in payload["items"][1]["excerpt"]
    assert all("outside" not in k for k in ctx.collector.supplemental_by_id)
