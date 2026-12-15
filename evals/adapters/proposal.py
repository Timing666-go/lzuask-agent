"""运行真实大纲确认、流式写作、版本保存和幂等重放。仅替换离线模型响应。"""
import json
from types import SimpleNamespace
from uuid import uuid4

from app.core.exceptions import AppError
from app.modules.conversation.service import ConversationService
from app.modules.proposal.generator import ProposalGenerator
from app.modules.proposal.schemas import GenerateProposalRequest, PlanRequest
from app.modules.proposal.service import generate_proposal, prepare_outline, read_proposal


class Script:
    def __init__(self, task, data):
        self.task, self.data = task, data

    async def ainvoke(self, *args, **kwargs):
        if self.task == "planner":
            return {"sections": [{"title": t} for t in self.data["planned"]]}
        issues = [{"section_id": "s1", "correction": "去掉未证实的金额"}] if self.data.get("revise") else []
        return {"issues": issues}

    async def astream(self, *args, **kwargs):
        revise = self.task == "reviser"
        parts = [{"section_id": f"s{i+1}", "markdown": body, "evidence_ids": [self.data.get("cite", "P1")]}
                 for i, body in enumerate(self.data["bodies"])]
        if revise:
            parts = [dict(parts[0], markdown="经费待确认。")]
        obj = {"sections": parts}
        if not revise:
            obj["title"] = "产学研合作建议"
        raw = json.dumps(obj, ensure_ascii=False)
        for offset in range(0, len(raw), 60):
            yield SimpleNamespace(tool_call_chunks=[{"args": raw[offset:offset+60]}])


async def run(data, trace, env):
    if env.live:
        generator = ProposalGenerator(None)  # 首批无附件，项目证据仍由服务端回查。
    else:
        generator = ProposalGenerator.__new__(ProposalGenerator)
        for task in ("planner", "writer", "reviewer", "reviser"):
            setattr(generator, task, Script(task, data))
    stages, streamed = [], {}

    async def emit(kind, payload):
        if kind == "progress":
            stages.append(payload["stage"])
            trace.log(payload["stage"])
        elif kind == "delta":
            trace.text()
            key = payload["section_id"]
            streamed[key] = ("" if payload["reset"] else streamed.get(key, "")) + payload["text"]

    async with env.sessions() as session:
        conv = await ConversationService(session).create_conversation(env.user, module="proposal")
        cid = conv["conversation_id"]
        args = (session, env.user, cid)
        body = PlanRequest(brief=data["brief"], requested_titles=data.get("titles", []),
                           project_id=data["project"], project_revision=1)
        with trace.span("plan"):
            ready = await prepare_outline(*args, body, generator)
        pending = await read_proposal(*args)
        sections = [{"title": t} for t in data["edited"]] if data.get("edited") else ready["sections"]
        trace.log("confirm", titles=[s["title"] for s in sections])
        request = GenerateProposalRequest(sections=sections, outline_token=(
            uuid4() if data.get("stale") else ready["outline_token"]), client_turn_id=uuid4())
        out = {"pending": pending["draft"] is None and pending["outline"] is not None}
        try:
            await generate_proposal(*args, request, generator, emit=emit)
        except AppError as exc:
            if exc.code not in {"INVALID_EVIDENCE", "OUTLINE_CHANGED"}:
                raise
            await session.rollback()
            out["error"] = exc.code
        else:
            with trace.span("replay"):
                await generate_proposal(*args, request, generator, emit=emit)
        current = await read_proposal(*args)
        out.update(versions=len(current["versions"]), stages=stages)
        if draft := current["draft"]:
            parts = draft["sections"]
            out.update(titles=[s["heading"] for s in parts], project=draft["inputs"]["project_id"],
                       stream_ok=streamed == {s["section_id"]: s["markdown"] for s in parts},
                       bodies=[s["markdown"] for s in parts], answer="\n".join(s["markdown"] for s in parts),
                       context=[(s["evidence_id"], s["excerpt"]) for s in draft["sources"]])
        return out
