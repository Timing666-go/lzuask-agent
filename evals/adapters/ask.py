"""离线用真实教师库构造可复现词法基线，live 运行无会话的正式 Agent 图。"""
import re
import sqlite3
from hashlib import sha256

from langchain_core.messages import AIMessage, HumanMessage

from app.infra.faculty_db import faculty_repo
from app.modules.ask.schemas import AskRequest
from app.modules.teacher.profiles import read_teacher_markdown
from app.modules.teacher.scope import TeacherScope
from ..core import GraphTrace


def terms(text):
    for word in re.findall(r"[a-z0-9]+|[\u3400-\u9fff]+", text.lower()):
        if word.isascii():
            yield word
        else:
            for i in range(len(word)-1):
                yield word[i:i+2]


class LexicalIndex:
    def __init__(self, source="full"):
        self.source = source
        self.db = sqlite3.connect(":memory:")
        self.db.execute("CREATE VIRTUAL TABLE docs USING fts5(id UNINDEXED, tokens)")
        self.teachers = {}
        self.documents = {}
        digest = sha256()
        for teacher in faculty_repo.list_all_teachers():
            key = teacher["teacher_id"]
            doc = read_teacher_markdown(key)
            if not doc:
                raise ValueError(f"缺少教师原文 {key}")
            self.teachers[key] = teacher
            self.documents[key] = doc
            profile = " ".join(teacher.get(field) or "" for field in ("name", "college", "research_interests"))
            digest.update((key + profile + doc).encode())
            indexed = profile if source == "profile" else doc
            self.db.execute("INSERT INTO docs VALUES(?, ?)", (key, " ".join(terms(indexed))))
        self.version = digest.hexdigest()

    def search(self, request, scope, trace):
        query = " ".join([h.question for h in request.history] + [request.question])
        tokens = list(dict.fromkeys(terms(query)))[:256]
        if not tokens:
            return dict(ids=[], retrieved=True, context=[])
        expression = " OR ".join(f'"{word}"' for word in tokens)
        with trace.span("fts5_bm25", source=self.source):
            rows = self.db.execute("SELECT id FROM docs WHERE docs MATCH ? ORDER BY rank, id", (expression,))
            ids = []
            for (key,) in rows:
                if scope.allows(self.teachers[key]):
                    ids.append(key)
                    if len(ids) == 10:
                        break
        # 仅选每位教师与问题重合最大的原文窗口。这个指标不代表正式 Agent 的 Prompt。
        with trace.span("select_windows"):
            context = []
            for key in ids:
                doc = self.documents[key]
                windows = [doc[i:i+900] for i in range(0, len(doc), 700)]
                best = max(windows, key=lambda w: len(set(terms(w)) & set(tokens)))
                context.append((key, best))
        return dict(ids=ids, retrieved=True, context=context)


class RecordingRetriever:
    def __init__(self, retriever, trace):
        self.delegate, self.trace = retriever, trace
        self.calls = []

    async def retrieve_teachers(self, **kwargs):
        index = len(self.calls)
        self.calls.append([])
        with self.trace.span("hybrid", query=kwargs):
            result = await self.delegate.retrieve_teachers(**kwargs)
        self.calls[index] = list(dict.fromkeys(c.teacher_id for c in result.chunks))
        self.trace.log("ranked", ids=self.calls[index], incomplete=result.incomplete)
        return result


def visible_evidence(blocks, sources):
    # 普通问答按 [cN] 分段，推荐写作直接使用结构化证据块。
    evidence = []
    for block in blocks:
        if isinstance(block, dict):
            pairs = [(block.get("citation_id"), block.get("text", ""))]
        else:
            parts = re.split(r"\[(c\d+)\]", block)
            pairs = zip(parts[1::2], parts[2::2])
        for cid, text in pairs:
            if cid in sources:
                evidence.append((sources[cid].get("teacher_id"), f"[{cid}] {text}"))
    return evidence


async def run(data, trace, env):
    request = AskRequest.model_validate(data)
    scope = TeacherScope().narrow(**request.filters.model_dump()) if request.filters else TeacherScope()
    if not env.live:
        return env.index.search(request, scope, trace)

    from app.modules.ask.agent.schemas import LzuAgentContext
    retriever = RecordingRetriever(env.retriever, trace)
    ctx = LzuAgentContext(user_id=env.user, conversation_id="", retriever=retriever,
                          mode=request.mode, teacher_scope=scope)
    messages = []
    for h in request.history[-6:]:
        messages.extend([HumanMessage(h.question), AIMessage(h.answer)])
        ctx.previous_route, ctx.previous_teacher_ids = h.route, tuple(h.teacher_ids)
        ctx.history_teacher_ids.extend(h.teacher_ids)
    messages.append(HumanMessage(request.question))
    final = {}
    async for part in env.graph.astream({"messages": messages}, context=ctx,
            config={"recursion_limit": 24, "callbacks": [GraphTrace(trace)]},
            stream_mode=["custom", "values"], version="v2"):
        if part["type"] == "values":
            final = part["data"]
        elif part["type"] == "custom" and part["data"][0] == "delta":
            trace.text()
    if not final.get("verified_answer"):
        raise ValueError("Agent 没有返回有效回答")
    trace.log("verification", errors=[e.code for e in ctx.tool_errors], incomplete=ctx.incomplete_evidence)
    evidence = visible_evidence(trace.blocks, ctx.collector.citations_by_id)
    if ctx.collector.citations_by_id and not evidence:
        raise ValueError("未采集到实际出现在写作节点的引用证据")
    # 多次检索没有统一名次，只对首次检索算排名，后续检索保留在轨迹。
    return dict(ids=retriever.calls[0] if retriever.calls else [], retrieved=bool(retriever.calls),
                tools=[e["node"] for e in trace.events if e.get("tool")], directory_only=ctx.directory_only,
                known_ids=ctx.collector.known_teacher_ids, rankings=retriever.calls, tool_calls=len(ctx.tool_keys),
                status=final["verified_status"], answer=final["verified_answer"],
                answer_ids=final.get("verified_teacher_ids", []), citations=final.get("verified_citations", []),
                # 外部论文和检索状态没有校内引用号，仍属于回答模型可见的事实依据。
                judge_context=[*trace.blocks, *([{"directory_misses": ctx.missing_teacher_names}]
                                               if ctx.missing_teacher_names else [])],
                context=evidence, incomplete=ctx.incomplete_evidence, tool_errors=[e.code for e in ctx.tool_errors])
