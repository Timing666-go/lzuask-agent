"""Select whole, traceable sentences or entries from teacher records."""
import re
from collections.abc import Callable
from dataclasses import dataclass

from app.core.model_context import estimate_text_tokens, relevant_span

_FIELD_LABELS = {
    "project": re.compile(r"项目|课题|基金|主持|牵头|project|grant", re.I),
    "paper": re.compile(r"论文|发表|专著|期刊|代表作|publication|papers?|DOI", re.I),
    "interests": re.compile(r"研究方向|研究兴趣|研究领域|科研方向|research.interests", re.I),
    "contact": re.compile(r"邮箱|电子邮件|邮件|联系方式|电话|办公地点|办公室|e-?mail|office|phone", re.I),
    "experience": re.compile(r"经历|履历|简历|个人简介|教育背景|任职|biography", re.I),
    "admission": re.compile(r"招生|招收|报考|招生专业|admission", re.I),
    "award": re.compile(r"获奖|荣誉|奖项|award", re.I),
    "patent": re.compile(r"专利|patent", re.I),
}
_ROLE = re.compile(r"主持|牵头|(?:项目|课题)负责人")
_HEADING = re.compile(r"^[ \t]{0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_LIST_ITEM = re.compile(r"^\s*(?:[-*+•]\s+|[（(]\d+[)）]\s*|\d+[、.．]\s+)")
_SENTENCE_END = re.compile(r"""[。！？!?]+[”’」』）】]*|(?<=[A-Za-z]{2})\.(?=\s|$)""")
_CONTINUATION = re.compile(r"^\s*(?:该项目|本项目|此项目|其中|本人|项目负责人[:：为]|起止时间|项目编号|执行期|角色)")
_TERMS = re.compile(r"(?=([\u3400-\u9fff]{2}))|([a-z0-9]{2,})")


def teacher_fields(text: str) -> set[str]:
    return {field for field, pattern in _FIELD_LABELS.items() if pattern.search(text)}


def text_terms(text: str) -> set[str]:
    return {chinese or word for chinese, word in _TERMS.findall(text.casefold())}


@dataclass(frozen=True, slots=True)
class _Sentence:
    start: int
    end: int
    section: str
    group: int


def _sentences(text: str, section: str) -> list[_Sentence]:
    headings: list[tuple[int, str]] = []
    sentences = []
    group = -1
    previous_end = 0
    for line in re.finditer(r"[^\r\n]+", text):
        body = line[0].strip()
        if not body:
            group = -1
            continue
        if heading := _HEADING.fullmatch(line[0]):
            level = len(heading[1])
            while headings and headings[-1][0] >= level:
                headings.pop()
            headings.append((level, heading[2]))
            group = -1
            continue
        if group < 0 or text[previous_end:line.start()].count("\n") > 1 or _LIST_ITEM.match(line[0]):
            group = line.start()
        previous_end = line.end()
        label = " ".join([section, *(title for _, title in headings)])
        numbered = _LIST_ITEM.match(line[0])
        start = 0
        ends = [match.end() for match in _SENTENCE_END.finditer(line[0], numbered.end() if numbered else 0)]
        for end in [*ends, len(line[0])]:
            part = line[0][start:end]
            if part.strip():
                left = start + len(part) - len(part.lstrip())
                right = start + len(part.rstrip())
                sentences.append(_Sentence(line.start() + left, line.start() + right, label, group))
            start = end
    return sentences


def ranked_teacher_passages(text: str, question: str, *, section: str = "") -> list[str]:
    """Rank the sections and their sentences before making any size decision."""
    sentences = _sentences(text, section)
    fields = teacher_fields(question)
    terms = text_terms(question)
    asks_role = "project" in fields and bool(_ROLE.search(question))

    def score(sentence: _Sentence) -> tuple[int, int, int, int]:
        body = text[sentence.start:sentence.end]
        heading_fields = teacher_fields(sentence.section) & fields
        body_fields = teacher_fields(body) & fields
        return (len(heading_fields | body_fields), len(heading_fields),
                int(asks_role and bool(_ROLE.search(body))), len(terms & text_terms(body)))

    priorities = [score(sentence) for sentence in sentences]
    matches_field = any(priority[0] for priority in priorities)
    indices = sorted(range(len(sentences)), key=priorities.__getitem__, reverse=True)
    passages: dict[str, None] = {}
    for index in indices:
        if matches_field and not priorities[index][0]:
            continue
        sentence = sentences[index]
        body = text[sentence.start:sentence.end]
        # Keep an immediately adjacent project title or qualification with its statement.
        if index and _CONTINUATION.match(body):
            previous = sentences[index - 1]
            if sentence.group == previous.group:
                passages.setdefault(text[previous.start:sentence.end], None)
        if index + 1 < len(sentences):
            following = sentences[index + 1]
            if sentence.group == following.group and _CONTINUATION.match(text[following.start:following.end]):
                passages.setdefault(text[sentence.start:following.end], None)
        passages.setdefault(body, None)
    return list(passages)


def select_teacher_excerpt(
    text: str, question: str, limit: int, *, section: str = "", max_passages: int = 1,
    max_chars: int | None = None, measure: Callable[[str], int] = estimate_text_tokens,
) -> str:
    selected: list[str] = []
    ranked = ranked_teacher_passages(text, question, section=section)
    for passage in ranked:
        if any(passage in earlier or earlier in passage for earlier in selected):
            continue
        excerpt = "\n…\n".join([*selected, passage])
        if (max_chars is None or len(excerpt) <= max_chars) and measure(excerpt) <= limit:
            selected.append(passage)
            if len(selected) == max_passages:
                break
    # An unrelated short sentence must not displace the only relevant long line.
    terms = text_terms(question)
    best_only = selected and terms and not any(terms & text_terms(item) for item in selected)
    if ranked and limit >= 32 and (not selected or (best_only and terms & text_terms(ranked[0]))):
        # A single unpunctuated line may occupy an entire parent. Keep a contiguous, verifiable span.
        room = limit - measure("")
        while room >= 24:
            span = relevant_span(ranked[0], question, room, chars=max_chars)
            if span and measure(span) <= limit:
                return span
            room = room * 3 // 4
    return "\n…\n".join(selected)
