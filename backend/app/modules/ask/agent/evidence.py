"""查证与作答分开装配。先在全部证据上排序，再按预算保留相关原文。"""
from dataclasses import dataclass
import json
import re
from itertools import zip_longest

from app.core.agent_runtime import record
from app.core.relevant_text import excerpt, relevance, terms
from app.core.model_context import clip_tokens, estimate_text_tokens, select_excerpt
from app.modules.teacher.passages import select_teacher_excerpt, teacher_fields, text_terms

_CITATION_START = re.compile(r"(?m)(?=^\[c\d+\] )")
_INLINE_REFERENCE = re.compile(r"\[c\d+\]")
_TEACHER_HEADER = re.compile(r"^\[(c\d+)\][^\n]*\n")


@dataclass(slots=True)
class EvidenceCandidate:
    key: str
    text: str
    source_type: str
    teacher_id: str = ""
    citation_id: str = ""
    rank: int | None = None
    named: bool = False
    order: int = 0
    label: str = ""
    section: str = ""

    def priority(self, question: str) -> tuple[int, int, int, int, int]:
        overlap = len(text_terms(question) & text_terms(self.text))
        fields = len(teacher_fields(question) & teacher_fields(self.section + "\n" + self.text)) if self.citation_id else 0
        rank_priority = max(0, 100 - self.rank) if self.rank is not None else 0
        return (int(self.named), fields, overlap, rank_priority, -self.order)


def _segments(message, clean):
    text = clean(message.text)
    if message.name in {"search_user_attachments", "search_teacher_papers"}:
        return [_INLINE_REFERENCE.sub("", text)]
    chunks = [c.strip() for c in _CITATION_START.split(text) if c.strip()]
    if len(chunks) > 1 and not chunks[0].startswith("[c"):
        chunks = chunks[1:]
    return chunks


def _cost(text: str) -> int:
    return estimate_text_tokens(json.dumps(text, ensure_ascii=False)) + 2


def collect_evidence_candidates(context, question: str, clean) -> list[EvidenceCandidate]:
    """从本轮证据区读取完整原文，在预算裁剪之前完成权限过滤和稳定去重。"""
    allowed = set(context.lookup_scope.teacher_ids)
    named = set(context.named_teacher_ids)
    candidates: list[EvidenceCandidate] = []
    seen: set[str] = set()
    for order, (cid, source) in enumerate(context.collector.citations_by_id.items()):
        teacher_id = source.get("teacher_id", "")
        if source.get("source_type") != "teacher" or (allowed and teacher_id not in allowed):
            continue
        text = clean(context.collector.evidence_by_id.get(cid) or source.get("excerpt") or "").strip()
        text = _INLINE_REFERENCE.sub("", text).strip()
        if not text:
            continue
        meta = context.collector.evidence_meta_by_id.get(cid, {})
        identity = str(meta.get("source_id") or cid)
        identity = f"{teacher_id}:{identity}"
        if identity in seen:
            record("evidence_drop", reason="duplicate", citation_id=cid)
            continue
        seen.add(identity)
        candidates.append(EvidenceCandidate(
            key=cid, text=text, source_type="teacher", teacher_id=teacher_id,
            citation_id=cid, rank=meta.get("rank"), named=teacher_id in named, order=order,
            label=clean(source.get("title", "").partition(" - ")[0]), section=meta.get("section_label", ""),
        ))
    for order, (key, item) in enumerate(context.collector.supplemental_by_id.items(), start=len(candidates)):
        text = _INLINE_REFERENCE.sub("", clean(item["text"])).strip()
        if not text or key in seen:
            continue
        seen.add(key)
        candidates.append(EvidenceCandidate(
            key=key, text=f"【{item['title']}】\n{text}", source_type=item["source_type"], order=order,
        ))
    return candidates


def _pack_ranked(candidates: list[EvidenceCandidate], question: str, budget: int) -> list[str]:
    ordered = sorted(candidates, key=lambda item: item.priority(question), reverse=True)
    first, extras = [], []
    seen_teachers = set()
    for item in ordered:
        if item.teacher_id and item.teacher_id in seen_teachers:
            extras.append(item)
        else:
            first.append(item)
        seen_teachers.add(item.teacher_id)
    ordered = first + extras
    requested_fields = teacher_fields(question)
    remaining = budget - 2
    packed: list[str] = []
    for index, candidate in enumerate(ordered):
        original = candidate.text
        share = min(remaining, max(180, remaining // (len(ordered) - index)))
        if candidate.source_type == "teacher":
            header = f"[{candidate.citation_id}] {candidate.label}\n"
            if not requested_fields and _cost(header + original) <= share:
                text = header + original
            else:
                excerpt = select_teacher_excerpt(
                    original, question, share, section=candidate.section, max_passages=3,
                    measure=lambda passage: _cost(header + passage),
                )
                text = header + excerpt if excerpt else ""
        elif _cost(original) <= share:
            text = original
        elif share >= 48:
            text = select_excerpt(original, question, share - 12) if share >= 150 else clip_tokens(original, share - 8)
            while text and _cost(text + "…") > share:
                text = text[:len(text) * 9 // 10]
            text += "…"
        else:
            text = ""
        cost = _cost(text)
        if not text or cost > share:
            record("evidence_drop", reason="budget", evidence_id=candidate.key)
            continue
        packed.append(text)
        remaining -= cost
    record("evidence_pack", candidates=len(candidates), kept=len(packed), limit=budget,
           dropped=len(candidates) - len(packed), estimated_tokens=budget - remaining)
    return packed


def pack_collected_evidence(context, question: str, clean, budget: int, overrides: dict[str, str] | None = None) -> list[str]:
    candidates = collect_evidence_candidates(context, question, clean)
    if overrides:
        for candidate in candidates:
            replacement = overrides.get(candidate.key)
            if replacement:
                candidate.text = replacement
    return _pack_ranked(candidates, question, budget)


def offered_citations(collector, packed: list[str], clean) -> dict[str, dict]:
    """Only server-generated headers authorize a card. Derive its preview from the actual passage."""
    offered = {}
    for text in packed:
        header = _TEACHER_HEADER.match(text)
        if not header:
            continue
        cid = header[1]
        source = collector.citations_by_id.get(cid)
        if not source:
            continue
        excerpt = clean(_INLINE_REFERENCE.sub("", text[header.end():])).strip()
        if excerpt:
            offered[cid] = {**source, "excerpt": " ".join(excerpt.split())[:280]}
    return offered


def missing_named_candidates(context, packed: list[str], question: str, clean=lambda value: value) -> list[EvidenceCandidate]:
    """找仍缺少可用原文的教师或字段，忽略已经覆盖的重复证据。"""
    if not context.named_teacher_ids:
        return []
    candidates = {
        item.citation_id: item for item in collect_evidence_candidates(context, question, clean)
        if item.named and item.citation_id
    }
    requested = teacher_fields(question)
    covered: dict[str, set[str]] = {}
    for text in packed:
        header = _TEACHER_HEADER.match(text)
        candidate = candidates.get(header[1]) if header else None
        if candidate:
            fields = teacher_fields(candidate.section + "\n" + text[header.end():])
            covered.setdefault(candidate.teacher_id, set()).update(fields)
    missing = []
    for candidate in sorted(candidates.values(), key=lambda item: item.priority(question), reverse=True):
        fields = teacher_fields(candidate.section + "\n" + candidate.text) & requested
        if requested:
            if not fields - covered.get(candidate.teacher_id, set()):
                continue
        elif candidate.teacher_id in covered:
            continue
        missing.append(candidate)
        covered.setdefault(candidate.teacher_id, set()).update(fields)
    return missing


def pack_tool_results(messages, clean, budget: int, *, question: str = "") -> list[str]:
    pools = [_segments(m, clean) for m in messages]
    seen, ordered = set(), []
    for row in zip_longest(*pools):
        for fragment in row:
            if fragment and fragment not in seen:
                ordered.append(fragment)
                seen.add(fragment)
    # 先对所有来源打分，同分保留来源轮转顺序。
    query = terms(question)
    if query:
        ordered.sort(key=lambda text: -relevance(text, query))
    remaining = budget - 2
    count = min(len(ordered), max(int(remaining >= 32), remaining // 150))
    if not count:
        return []
    packed = [""] * count
    for n, i in enumerate(sorted(range(count), key=lambda k: _cost(ordered[k]))):
        share = remaining // (count - n)
        original = ordered[i]
        if _cost(original) <= share:
            text = original
        else:
            tag = re.match(r"^\[c\d+\] ", original)
            header = tag[0] if tag else ""
            body = original[len(header):]
            # Keep teacher names next to their citation even for a late matching paragraph.
            identity = re.match(r"(?:教师完整档案（[^\n]+）|教师：[^（\n]+|姓名：[^；\n]+)", body)
            if identity and _cost(header + identity[0]) + 24 < share:
                header += identity[0] + " "
                body = body[identity.end():]
            space = share - _cost(header + "…") - 1
            text = ""
            while space > 0:
                span = excerpt(body, question, space)
                if not span:
                    break
                text = header + ("…" if not body.startswith(span) else "") + span
                if _cost(text) <= share:
                    break
                space = min(space * 3 // 4, space - (_cost(text) - share))
                text = ""
        packed[i] = text
        remaining -= _cost(text)
    record("evidence_pack", candidates=len(ordered), kept=len(packed), limit=budget,
           estimated_tokens=budget-remaining)
    return [text for text in packed if text]
