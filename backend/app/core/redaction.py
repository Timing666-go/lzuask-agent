"""用户可见输出的脱敏。完整文本和流式预览共享同一组规则。"""

import re

MAX_PENDING_CHARS = 128

_SECRET = re.compile(r"(?:sk-[a-z0-9_-]{12,}|Bearer[ \t]+[a-z0-9._~+/-]+=*)", re.I | re.ASCII)
_SK_TAIL = re.compile(r"[a-z0-9_-]*", re.I | re.ASCII)
_BEARER_TAIL = re.compile(r"[a-z0-9._~+/-]*=*", re.I | re.ASCII)
_PADDING = re.compile(r"=*")
_BEARER_GAP = re.compile(r"Bearer[ \t]+\Z", re.I | re.ASCII)
_ID_CARD = re.compile(r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)")
_MOBILE = re.compile(r"(?<!\d)(?:(?:\+?86)[ -]?)?1[3-9]\d[ -]?\d{4}[ -]?\d{4}(?!\d)")

_NUMBER = re.compile(rf"(?P<id>{_ID_CARD.pattern})|(?P<mobile>{_MOBILE.pattern})")

# 只有不可能落在敏感串内部的位置才能切开。数字、Bearer 后的空格也可能属于同一个值。
_BOUNDARY = re.compile(r"[^a-z0-9._+~/=\d \t-]|(?<![\d \t])(?<!Bearer)[ \t]+", re.I)


def _boundary_end(text: str, start: int) -> int:
    """累计预览只展示到最后一个安全边界，保留末尾尚无法判定的部分。"""
    end = 0
    for match in _BOUNDARY.finditer(text, start):
        end = match.end()
    return end


def redact_text(text: str) -> str:
    text = _SECRET.sub("【密钥隐藏】", text)
    text = _ID_CARD.sub("【身份证隐藏】", text)
    return _MOBILE.sub("【手机隐藏】", text)


class RedactionBuffer:
    """每次请求独享。异常或取消时丢弃尾部，正常结束才 flush。"""

    def __init__(self) -> None:
        self._pending = ""
        self._continuation: re.Pattern | None = None
        self._after_digit = False

    def _mask_secret(self, match: re.Match) -> str:
        # 超长凭据已确定时立即替换。之后只记录如何识别结尾，不再存储密钥原文。
        if match.end() == len(match.string):
            if match[0].lower().startswith("sk-"):
                self._continuation = _SK_TAIL
            else:
                self._continuation = _PADDING if match[0].endswith("=") else _BEARER_TAIL
        return "【密钥隐藏】"

    def feed(self, chunk: str) -> str:
        if self._continuation is not None:
            end = self._continuation.match(chunk).end()
            if end == len(chunk):
                if chunk.endswith("="):
                    self._continuation = _PADDING
                return ""
            self._continuation = None
            chunk = chunk[end:]

        # 滑窗可能切在连续数字中间，保留一位左侧上下文供 (?<!\d) 判断。
        left = "0" if self._after_digit else ""
        text = left + self._pending + chunk
        cut = _boundary_end(text, len(left) + len(self._pending))
        if len(text) - max(cut, len(left)) <= MAX_PENDING_CHARS:
            self._pending = text[max(cut, len(left)):]
            if cut:
                self._after_digit = False
            return redact_text(text[:cut])[len(left):]

        ready = redact_text(text[:cut])
        tail = _SECRET.sub(self._mask_secret, text[cut:])
        # 密钥替换后出现了新的安全边界，前面的内容可直接结算。
        safe = _boundary_end(tail, 0)
        ready += redact_text(tail[:safe])
        tail = tail[safe:]
        # Bearer 和令牌之间的空白也可能无限延长，只需保留一个分隔符。
        gap = _BEARER_GAP.search(tail)
        if gap and len(gap[0]) > MAX_PENDING_CHARS:
            tail = tail[:gap.start()] + "Bearer "

        # 先看完整窗口再切开，避免在手机号中间截断，或把长编号的前 11 位当作手机号。
        # 仅替换即将滑出窗口的匹配，其余留到下一次 feed 或 flush。
        split = max(0, len(tail) - MAX_PENDING_CHARS)
        parts = [ready]
        start = 0
        for match in _NUMBER.finditer(tail):
            if match.start() >= split:
                break
            parts.append(tail[start:match.start()])
            parts.append("【身份证隐藏】" if match.lastgroup == "id" else "【手机隐藏】")
            start = match.end()
            split = max(split, start)

        self._pending = tail[split:]
        self._after_digit = bool(split and self._pending and tail[split - 1].isdecimal())
        parts.append(tail[start:split])
        return "".join(parts)[len(left):]

    def flush(self) -> str:
        left = "0" if self._after_digit else ""
        tail, self._pending = self._pending, ""
        self._after_digit = False
        self._continuation = None
        return redact_text(left + tail)[len(left):]


def redact_answer(answer: dict) -> dict:
    citations = answer.get("citations") or []
    return {
        **answer, "answer": redact_text(answer.get("answer") or ""),
        "citations": redact_fields("ask", citations),
    }


# 只处理业务展示字段，保留标识符、链接、引用关系和状态。
_DISPLAY_FIELDS = {
    "ask": {"title", "excerpt"},
    "team": {"name", "college", "title", "topic", "role", "task", "query", "evidence_quote", "reason", "note"},
    "channel": {"expanded_requirement", "company_name", "business_scope", "research_need",
                "parent_group", "title", "warnings"},
    "proposal": {"title", "point", "heading", "markdown", "excerpt"},
    "project": {"title", "organization", "summary", "tags", "conditions", "source_title",
                "source_excerpt", "matched_terms", "guide_fields"},
}


def redact_fields(module: str, data):
    fields = _DISPLAY_FIELDS.get(module, set())

    def visit(value, display: bool = False):
        if isinstance(value, dict):
            return {key: visit(item, display or key in fields) for key, item in value.items()}
        if isinstance(value, list):
            return [visit(item, display) for item in value]
        if display and isinstance(value, str):
            return redact_text(value)
        return value

    return visit(data)
