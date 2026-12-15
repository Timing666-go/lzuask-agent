"""Budgeted extracts, without synthesizing or rewriting source evidence."""
import re

from app.core.model_context import clip_tokens, estimate_text_tokens

_TERMS = re.compile(r"(?=([\u3400-\u9fff]{2}))|([a-z0-9]+)")
_RECORD = re.compile(r"(?m)(?=^\[c\d+\] )")
_ID = re.compile(r"(?m)^教师ID：[^\n]+")
_HEADER = re.compile(r"^\[c\d+\] ")


def terms(text: str) -> set[str]:
    return {a or b for a, b in _TERMS.findall(text.lower()) if a or len(b) >= 2}


def relevance(text: str, query: set[str]) -> int:
    return len(query & terms(text)) if query else 0


def excerpt(text: str, question: str, limit: int, *, chars: int | None = None) -> str:
    """One contiguous original span, suitable for verbatim quotes. Score before cropping."""
    if limit <= 0:
        return ""
    size = min(len(text), chars if chars is not None else len(text))
    if size == len(text) and estimate_text_tokens(text) <= limit:
        return text
    query = terms(question)
    if not query or not size:
        return clip_tokens(text[:size], limit)
    width = max(1, min(size, max(8, limit // 3), 320))
    step = max(1, width // 2)
    start = max(range(0, len(text), step),
                key=lambda i: relevance(text[i:i+width], query), default=0)
    window = text[start:start+width]
    hits = [m.start() for m in _TERMS.finditer(window.lower()) if (m[1] or m[2]) in query]
    anchor = start + (hits[len(hits)//2] if hits else 0)
    left = clip_tokens(text[max(0, anchor-size//3):anchor], limit // 3, tail=True)
    right = clip_tokens(text[anchor:anchor+size-len(left)], limit-estimate_text_tokens(left))
    left = clip_tokens(text[max(0, anchor-size+len(right)):anchor],
                       limit-estimate_text_tokens(right), tail=True)
    return left + right


def receipt(text: str, question: str, limit: int) -> str:
    """Internal research messages: prioritize complete ID/citation pairs over biographies."""
    if estimate_text_tokens(text) <= limit:
        return text
    # Handle already compacted rows too: a second budget pass must not split an ID.
    text = re.sub(r"(?m)^(\[c\d+\] )(教师ID：\S+) ", r"\1\n\2\n", text)
    records = [r for r in _RECORD.split(text) if _HEADER.match(r)]
    if not records:
        return excerpt(text, question, limit-3) + "…" if limit >= 3 else ""
    query = terms(question)
    chosen = []
    for row in sorted(records, key=lambda r: -relevance(r, query)):
        tag = _HEADER.match(row)[0]
        identity = _ID.search(row)
        head = tag + (identity[0] + " " if identity else "")
        cost = estimate_text_tokens(head + "\n") + 1
        if cost <= limit:
            chosen.append((head, _ID.sub("", row[len(tag):]).strip()))
            limit -= cost
    parts = []
    for i, (head, body) in enumerate(chosen):
        share = limit // (len(chosen) - i)
        name = re.match(r"(?:姓名：|教师：|教师完整档案（)[^；（，\n]+", body)
        label = name[0] + " " if name and estimate_text_tokens(name[0]+" ") < share else ""
        if label:
            body = body[len(name[0]):]
        value = label + excerpt(body, question, share-estimate_text_tokens(label))
        parts.append(head + value)
        limit -= estimate_text_tokens(value)
    return "\n".join(parts)
