import re
from collections.abc import Iterable

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langgraph.config import get_stream_writer

from app.core.agent_runtime import record
from app.core.exceptions import AppError
from app.core.model_context import output_truncated


_ID_WORD = r"[A-Za-z0-9_-]"
_ID_LABEL = r"(?:teacher[_ ]id|教师[ \t]*(?:id|编号))"
_ID_FIELD_START = rf"{_ID_LABEL}[ \t]*[：:=][ \t]*[`\"']?"
_PENDING_FIELD = re.compile(rf"{_ID_FIELD_START}({_ID_WORD}*)\Z", re.IGNORECASE)
_TRAILING_WORD = re.compile(rf"{_ID_WORD}+\Z")
_LABEL_PREFIXES = {
    label[:i] for label in ("教师id", "教师 id", "教师编号", "教师 编号", "teacher_id", "teacher id")
    for i in range(1, len(label) + 1)
}


class TeacherIdRedactor:
    """Redact known catalog IDs and keep incomplete IDs out of streamed text."""

    def __init__(self, teacher_ids: Iterable[str]) -> None:
        ids = {value.casefold() for value in teacher_ids if re.fullmatch(rf"{_ID_WORD}{{6,128}}", value)}
        self._prefixes = {value[:i] for value in ids for i in range(1, len(value) + 1)}
        self._pending = ""
        self._continues_word = False
        if ids:
            values = "|".join(map(re.escape, sorted(ids, key=lambda value: (-len(value), value))))
            word = rf"(?<!{_ID_WORD})(?:{values})(?!{_ID_WORD})"
            self._pattern = re.compile(
                rf"(?:{_ID_FIELD_START}{word}[`\"']?|`{word}`|{word})", re.IGNORECASE,
            )
        else:
            self._pattern = None

    def clean(self, text: str) -> str:
        return self._pattern.sub("", text) if self._pattern else text

    def feed(self, text: str, *, final: bool = False) -> str:
        if self._pattern is None:
            return text

        buffered = self._pending + text
        cut = len(buffered)
        if not final:
            word = _TRAILING_WORD.search(buffered)
            if word and word[0].casefold() in self._prefixes and (word.start() or not self._continues_word):
                cut = word.start()
                if cut and buffered[cut - 1] == "`":
                    cut -= 1
            field = _PENDING_FIELD.search(buffered)
            if field and (not field[1] or field[1].casefold() in self._prefixes):
                cut = min(cut, field.start())
            without_spaces = buffered.rstrip(" \t")
            ending = without_spaces.casefold()
            for prefix in _LABEL_PREFIXES:
                if ending.endswith(prefix):
                    cut = min(cut, len(without_spaces) - len(prefix))
            if buffered.endswith("`") and not any(match.end() == len(buffered) for match in self._pattern.finditer(buffered)):
                cut = min(cut, len(buffered) - 1)

        ready, self._pending = buffered[:cut], buffered[cut:]
        if not ready:
            return ""
        # Retain the word boundary when an ordinary ASCII word spans two deltas.
        cleaned = self.clean(("x" if self._continues_word else "") + ready)
        if self._continues_word:
            cleaned = cleaned[1:]
        self._continues_word = bool(re.fullmatch(_ID_WORD, ready[-1]))
        return cleaned


async def stream_answer(
    model: BaseChatModel, messages: list[BaseMessage], redactor: TeacherIdRedactor | None = None,
) -> AIMessage:
    writer = get_stream_writer()
    parts: list[str] = []
    finish_reason = None
    output_incomplete = False
    usage: dict | None = None
    async for chunk in model.astream(messages):
        metadata = chunk.response_metadata or {}
        if not output_incomplete:
            finish_reason = metadata.get("finish_reason") or metadata.get("finishReason") or finish_reason
            output_incomplete = output_truncated(metadata)
        if usage_metadata := getattr(chunk, "usage_metadata", None):
            usage = dict(usage_metadata)
        text = redactor.feed(chunk.text) if redactor else chunk.text
        if text:
            parts.append(text)
            writer(("delta", {"text": text}))
    if redactor and (tail := redactor.feed("", final=True)):
        parts.append(tail)
        writer(("delta", {"text": tail}))
    answer = "".join(parts).strip()
    if not answer:
        raise AppError("EMPTY_MODEL_RESPONSE", "模型暂未生成可用回答，请重试。", 502)
    record("stream_finish", finish_reason=finish_reason, output_incomplete=output_incomplete)
    if usage:
        record("provider_usage", stage="ask.answer", **usage)
    return AIMessage(content=answer, response_metadata={
        "finish_reason": finish_reason, "output_incomplete": output_incomplete,
    })
