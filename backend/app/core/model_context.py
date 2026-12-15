import json
import re
from collections.abc import Sequence

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from app.core.exceptions import AppError


def with_images(message: BaseMessage, image_inputs: list[str]) -> HumanMessage:
    if not image_inputs:
        return HumanMessage(content=message.text)
    return HumanMessage(content=[
        {"type": "text", "text": message.text},
        *({"type": "image_url", "image_url": {"url": url}} for url in image_inputs),
    ])


# Estimate Chinese prose separately from identifiers, punctuation and other scripts.
# Compare with provider usage in ModelMetrics. Images and schemas are charged separately.
_HAN = re.compile(r"[\u3400-\u9fff\u3000-\u303f\uff01-\uff60]")
_TERMS = re.compile(r"(?=([\u3400-\u9fff]{2}))|([a-z0-9]+)")


def output_truncated(metadata: dict | None) -> bool:
    metadata = metadata or {}
    return (metadata.get("finish_reason") or metadata.get("finishReason")) in {"length", "max_tokens", "model_length"}


def estimate_text_tokens(text: str) -> int:
    if text.isascii():
        return (len(text) + 2) // 3
    han = len(_HAN.findall(text))
    ascii_count = len(text.encode("ascii", errors="ignore"))
    other = len(text) - ascii_count - han
    return han + (ascii_count + 2) // 3 + 3 * other


def message_tokens(message: BaseMessage) -> int:
    cost = 8 + estimate_text_tokens(message.text or "")
    if isinstance(message.content, list):
        cost += 1536 * sum(
            isinstance(block, dict) and block.get("type") in {"image", "image_url"}
            for block in message.content
        )
    if isinstance(message, AIMessage) and message.tool_calls:
        cost += estimate_text_tokens(json.dumps(message.tool_calls, ensure_ascii=False))
    return cost


def clip_tokens(text: str, budget: int, *, tail: bool = False) -> str:
    """按现有估算器找能容纳的最长连续片段，避免按字符数截断英文或超支中文。"""
    if budget <= 0:
        return ""
    if estimate_text_tokens(text) <= budget:
        return text
    low, high = 0, min(len(text), budget * 3)
    while low < high:
        mid = (low + high + 1) // 2
        if estimate_text_tokens(text[-mid:] if tail else text[:mid]) <= budget:
            low = mid
        else:
            high = mid - 1
    return text[-low:] if tail and low else text[:low]


def terms(text: str) -> set[str]:
    return {a or b for a, b in _TERMS.findall(text.lower()) if a or len(b) >= 2}


def relevance(text: str, query: set[str]) -> int:
    return len(query & terms(text)) if query else 0


def relevant_span(text: str, question: str, limit: int, *, chars: int | None = None) -> str:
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


def select_excerpt(text: str, question: str, limit: int) -> str:
    """首段保留文件/引用标识，尾段保留结论，中部优先覆盖查询词。不生成原文没有的事实。"""
    if estimate_text_tokens(text) <= limit:
        return text
    if limit < 150:
        return relevant_span(text, question, limit)

    query = terms(question)
    head = clip_tokens(text, limit // 4)
    tail = clip_tokens(text, limit // 4, tail=True)
    remaining = limit - estimate_text_tokens(head + tail) - 10
    # 略微重叠，避免专有名词刚好跨窗口。已选段落不重复计入。
    width = max(16, min(360, remaining // 4))
    end = len(text) - len(tail)
    spans = [(i, text[i:min(i+width, end)]) for i in range(len(head), end, width - min(12, width//4))]
    chosen = []
    for pos, body in sorted(spans, key=lambda span: len(query & terms(span[1])), reverse=True):
        if any(start < pos+len(body) and start+len(chunk) > pos for start, chunk in chosen):
            continue
        excerpt = clip_tokens(body, remaining)
        if not excerpt:
            break
        chosen.append((pos, excerpt))
        remaining -= estimate_text_tokens(excerpt) + 5
    return clip_tokens("\n…\n".join([head, *(s for _, s in sorted(chosen)), tail]), limit)


def compact_receipt(text: str, limit: int, question: str = "", *, chars: int | None = None) -> str:
    """Keep JSON parseable on a second budget pass, including tool-call exchanges."""
    def fits(value: str) -> bool:
        return (chars is None or len(value) <= chars) and estimate_text_tokens(value) <= limit

    if fits(text):
        return text
    try:
        payload = json.loads(text)
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        return relevant_span(text, question, limit - 3, chars=chars - 1 if chars else None) + "…"

    def render() -> str:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    payload["omitted"] = True
    for key in ("message", "next", "sections", "excerpt", "suggested_action"):
        payload.pop(key, None)
        if fits(render()):
            return render()
    items = payload.get("items", [])
    if isinstance(items, list):
        # Trim verbose fields before removing whole records. SQL cursors are tied to page size.
        for item in reversed(items):
            if isinstance(item, dict):
                item.pop("excerpt", None)
                item.pop("venue", None)
            if fits(render()):
                return render()
        if payload.get("next_cursor"):
            payload.pop("next_cursor")
            payload.pop("has_more", None)
        while items:
            items.pop()
            if fits(render()):
                return render()
    payload = {k: v for k, v in payload.items() if k in (
        "status", "omitted", "error_code", "citation_id", "evidence_id", "teacher_id", "repairable",
    )}
    if fits(render()):
        return render()
    return '{"status":"omitted"}'


def _compact_exchange(exchange: list[BaseMessage], remaining: int, question: str) -> list[BaseMessage]:
    """最近一批并行工具回执必须全有或全无。保留调用 ID，短回执的剩余额度留给长回执。"""
    calls, *results = exchange
    space = remaining - message_tokens(calls) - 8 * len(results)
    if not results or space < 32 * len(results):
        return []
    sizes = [estimate_text_tokens(m.text) for m in results]
    packed = list(results)
    for n, index in enumerate(sorted(range(len(results)), key=sizes.__getitem__)):
        share = space // (len(results) - n)
        text = results[index].text
        if sizes[index] > share:
            text = compact_receipt(text, share, question)
        packed[index] = results[index].model_copy(update={"content": text})
        space -= estimate_text_tokens(text)
    return [calls, *packed]


def fit_messages(messages: Sequence[BaseMessage], budget: int) -> list[BaseMessage]:
    """Keep the current question and complete model/tool exchanges."""
    current_index = next(
        (i for i in range(len(messages) - 1, -1, -1) if isinstance(messages[i], HumanMessage)),
        None,
    )
    if current_index is None:
        raise AppError("INVALID_ARGUMENT", "缺少当前问题。", 400)
    current = messages[current_index]
    remaining = budget - message_tokens(current)
    if remaining < 0:
        raise AppError("CONTEXT_LIMIT", "本轮输入过长，请缩短问题或减少图片。", 400)

    exchanges: list[list[BaseMessage]] = []
    exchange: list[BaseMessage] = []
    for message in messages[current_index + 1:]:
        if isinstance(message, AIMessage):
            if exchange:
                exchanges.append(exchange)
            exchange = [message] if message.tool_calls else []
        elif isinstance(message, ToolMessage) and exchange:
            exchange.append(message)
    if exchange:
        exchanges.append(exchange)

    kept_exchanges: list[list[BaseMessage]] = []
    exchange_budget = min(remaining, 4000 if sum(message_tokens(m) for e in exchanges for m in e) > 8000 else 8000)
    for exchange in reversed(exchanges):
        expected = {call["id"] for call in exchange[0].tool_calls}
        actual = {message.tool_call_id for message in exchange[1:]}
        cost = sum(map(message_tokens, exchange))
        if expected != actual or len(expected) != len(exchange) - 1 or len(expected) != len(exchange[0].tool_calls):
            continue
        if cost > exchange_budget:
            if kept_exchanges:
                break
            exchange = _compact_exchange(exchange, exchange_budget, current.text)
            if not exchange:
                break
            cost = sum(map(message_tokens, exchange))
        kept_exchanges.append(exchange)
        exchange_budget -= cost
        remaining -= cost

    history: list[BaseMessage] = []
    prefix = messages[:current_index]
    for index in range(len(prefix) - 2, -1, -2):
        pair = list(prefix[index:index + 2])
        if not isinstance(pair[0], HumanMessage) or not isinstance(pair[1], AIMessage):
            break
        cost = sum(map(message_tokens, pair))
        if cost > remaining:
            share = remaining // 2 if index else remaining
            if share < 150 or pair[1].tool_calls:
                continue
            query = current.text.partition("本轮工具证据")[0] + " 学院 范围 仅限 排除"
            prompt = relevant_span(pair[0].text, query, (share - 24) // 2)
            answer = relevant_span(pair[1].text, query, share - 24 - estimate_text_tokens(prompt))
            if not prompt or not answer:
                continue
            pair = [HumanMessage(content="…" + prompt), AIMessage(content="…" + answer)]
            cost = sum(map(message_tokens, pair))
        history[:0] = pair
        remaining -= cost

    return [
        *history, current,
        *(message for exchange in reversed(kept_exchanges) for message in exchange),
    ]
