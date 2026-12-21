import json
import re
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field

from app.modules.ask.agent.evidence import EvidenceCandidate, collect_evidence_candidates
from app.modules.ask.agent.output import TeacherIdRedactor
from app.modules.ask.agent.prompts import build_system_prompt
from app.modules.ask.agent.schemas import LzuAgentContext
from app.core.agent_runtime import record
from app.core.model_context import estimate_text_tokens, select_excerpt
from app.modules.teacher.passages import select_teacher_excerpt


RECOMMENDATION_PROMPT = build_system_prompt("""【查教师和推荐】若用户未指定人数，按证据质量选择合适的人选，不凑数。
使用本轮教师证据中的 citation_id，按相关程度从高到低填写结构化结果。
点名教师的事实填入 named_evidence，只选择 purpose 为 named 的证据，核对用户问的字段。
额外推荐填入 recommendations，只选择 purpose 为 recommendation 的证据。普通推荐每人一条。多条件须逐项确认同一人满足全部要求，可连续选择同一人的多个不同编号，分别摘引原文。人数按不同教师计算。
如果根据某位老师找相近方向，先核对该老师的方向，优先推荐能用原文说明共同研究方向的老师。
evidence_quote 复制 text 中能回答问题的一小段原文，不改写、不添加引用标号。资料不足时少选或留空。
上传文档只用于理解需求。引用只来自这里提供的教师公开证据。""")

_INLINE_REFERENCE = re.compile(r"\[c\d+\]")


class EvidenceSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    citation_id: str = Field(description="本轮提供的证据编号，例如 c1")
    evidence_quote: str = Field(default="", description="从 text 复制的最相关原文，建议一两句话")


class RecommendationDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    named_evidence: list[EvidenceSelection] = Field(default_factory=list)
    recommendations: list[EvidenceSelection] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class OfferedEvidence:
    teacher_id: str
    label: str
    text: str
    is_named: bool


def pack_evidence(
    context: LzuAgentContext, public: TeacherIdRedactor, budget: int,
) -> tuple[list[dict[str, str]], dict[str, OfferedEvidence]]:
    """先在所有完整证据上排序，每位候选保留一条相关原文，再使用剩余预算。"""
    question = context.question
    candidates = collect_evidence_candidates(context, question, public.clean)
    excluded = set(context.excluded_recommendation_ids)
    teachers = sorted(
        (item for item in candidates if item.source_type == "teacher"
         and (item.named or item.teacher_id not in excluded)),
        key=lambda item: item.priority(question), reverse=True,
    )
    attachments = sorted(
        (item for item in candidates if item.source_type == "attachment"),
        key=lambda item: item.priority(question), reverse=True,
    )
    payload: list[dict[str, str]] = []
    offered: dict[str, OfferedEvidence] = {}

    # 兼容只保存本轮工具回执的旧调用方。已有完整附件证据时不再重复装入回执。
    if not attachments:
        for index, message in enumerate(context.tool_results):
            if message.name == "search_user_attachments" and getattr(message, "status", "") != "error":
                text = _INLINE_REFERENCE.sub("", public.clean(message.text)).strip()
                if text:
                    attachments.append(EvidenceCandidate(f"legacy-{index}", text, "attachment"))
        attachments.sort(key=lambda item: item.priority(question), reverse=True)
    attachment_budget = budget // 4
    for candidate in attachments:
        if attachment_budget < 48:
            record("evidence_drop", reason="budget", evidence_id=candidate.key)
            continue
        item = {"purpose": "attachment", "evidence_id": candidate.key, "text": ""}
        room = min(1200, attachment_budget - estimate_text_tokens(json.dumps(item, ensure_ascii=False)) - 6)
        while room >= 24:
            item["text"] = select_excerpt(candidate.text, question, room)
            cost = estimate_text_tokens(json.dumps(item, ensure_ascii=False)) + 4
            if cost <= attachment_budget:
                break
            room -= max(8, cost - attachment_budget)
        if room < 24 or not item["text"]:
            record("evidence_drop", reason="budget", evidence_id=candidate.key)
            continue
        payload.append(item)
        attachment_budget -= cost
        budget -= cost

    # 第一遍只放每位教师的最佳证据，避免同一教师的长档案挤掉其他候选。
    best_by_teacher: dict[str, object] = {}
    extras = []
    for candidate in teachers:
        if candidate.teacher_id in best_by_teacher:
            extras.append(candidate)
        else:
            best_by_teacher[candidate.teacher_id] = candidate
    ordered = sorted(best_by_teacher.values(), key=lambda item: item.priority(question), reverse=True) + extras
    # 先保障不同教师获得一份证据。后续条目按剩余空间分配，避免首位独占。
    for index, candidate in enumerate(ordered):
        cid = candidate.citation_id
        source = context.collector.citations_by_id[cid]
        remaining = (len(best_by_teacher) if index < len(best_by_teacher) else len(ordered)) - index
        share = min(budget, max(180, budget // remaining))
        cap = 1200 if candidate.named else 800 if context.recommendation_limit == 1 else 320
        if context.cross_check:
            cap = 1400
        label = source["title"].partition(" - ")[0]
        item = {"citation_id": cid, "teacher": label,
                "purpose": "named" if candidate.named else "recommendation", "text": ""}
        overhead = estimate_text_tokens(json.dumps(item, ensure_ascii=False)) + 4
        room = min(cap, share - overhead)
        while room >= 24:
            text = select_teacher_excerpt(candidate.text, question, room, section=candidate.section,
                                          max_passages=6 if context.cross_check else 3)
            item["text"] = " ".join(text.split())
            cost = estimate_text_tokens(json.dumps(item, ensure_ascii=False)) + 4
            if cost <= share and item["text"]:
                break
            room = min(room * 3 // 4, room - max(1, cost - share))
        else:
            record("evidence_drop", reason="budget", evidence_id=cid)
            continue
        evidence = OfferedEvidence(candidate.teacher_id, label, item["text"], candidate.named)
        payload.append(item)
        offered[cid] = evidence
        budget -= cost
    return payload, offered


def render_recommendations(
    draft: RecommendationDraft, offered: dict[str, OfferedEvidence],
    limit: int | None, missing_names: tuple[str, ...], *, cross_check: bool = False,
) -> str:
    def evidence_line(selection: EvidenceSelection, candidate: OfferedEvidence) -> str:
        quote = " ".join(selection.evidence_quote.split())
        if len(quote) < 4 or quote not in candidate.text:
            quote = candidate.text
        quote = _INLINE_REFERENCE.sub("", quote).strip()
        return f"**{candidate.label}**。{quote} [{selection.citation_id}]"

    sections = []
    named_lines = []
    seen_named_ids = set()
    for selection in draft.named_evidence:
        candidate = offered.get(selection.citation_id)
        if candidate and candidate.is_named and candidate.teacher_id not in seen_named_ids:
            seen_named_ids.add(candidate.teacher_id)
            named_lines.append("- " + evidence_line(selection, candidate))
    if not named_lines:
        first_named = next(((cid, candidate) for cid, candidate in offered.items() if candidate.is_named), None)
        if first_named is not None:
            cid, candidate = first_named
            named_lines.append("- " + evidence_line(EvidenceSelection(citation_id=cid), candidate))
    if missing_names:
        named_lines.append("当前教师目录未查到以下老师的可靠资料：" + "、".join(missing_names) + "。")
    if named_lines:
        sections.append("### 教师查证\n\n" + "\n\n".join(named_lines))

    items: list[str] = []
    grouped: dict[str, dict[str, str]] = {}
    for selection in draft.recommendations:
        cid = selection.citation_id
        candidate = offered.get(cid)
        if candidate is None or candidate.is_named:
            record("recommendation_drop", reason="unknown_id" if candidate is None else "named")
            continue
        teacher = candidate.teacher_id
        if limit is not None and teacher not in grouped and len(grouped) >= limit:
            continue
        lines = grouped.setdefault(teacher, {})
        if lines and (not cross_check or cid in lines):
            continue
        line = evidence_line(selection, candidate)
        if lines:
            line = line.removeprefix(f"**{candidate.label}**。")
            quote = line.removesuffix(f" [{cid}]").rstrip("。")
            # 同一原文可能同时来自教师目录和检索块。保留出处，不重复展示同一句。
            if quote and any(quote in previous for previous in lines.values()):
                line = f"[{cid}]"
        lines[cid] = line
    for lines in grouped.values():
        items.append(f"{len(items) + 1}. " + " ".join(lines.values()))

    if not items:
        items.append("本轮资料不足，未找到有可核实依据的推荐人选。")
    elif limit is not None and len(items) < limit:
        items.append(f"本轮只找到 {len(items)} 位有明确证据支持的相关老师。")
    sections.append("### 推荐教师\n\n" + "\n\n".join(items))
    return "\n\n".join(sections)
