"""按指南标题和编号划分可独立检索的方向。页码为阅读器中的物理页码。"""
import bisect
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from pypdf import PdfReader

from app.core.config import DATA_ROOT
from app.rag.parser import _find_mineru_cli

GUIDE_ROOT = DATA_ROOT / "project_guides"


def _text(node) -> str:
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(_text(item) for item in node)
    return _text(node.get("content", ""))


def read_pages(data: dict) -> list[str]:
    pages = []
    for index, page in enumerate(data["pages"]):
        if page["page_idx"] != index:
            raise ValueError("解析结果缺页")
        lines = []
        for block in page.get("blocks", []):
            if block["type"] in {"index", "header", "footer", "page_number", "watermark"}:
                continue
            line = _text(block).strip().replace("：", ":")
            if line:
                lines.append(line)
        pages.append("\n".join(lines))
    return pages


def parse_guide(source: Path, folder: Path) -> tuple[list[str], str]:
    cache = folder / "middle.json"
    cli = _find_mineru_cli()
    if not cache.exists() and cli:
        with TemporaryDirectory(dir=folder) as tmp:
            result = Path(tmp) / "middle.json"
            try:
                subprocess.run(
                    [cli, "parse", str(source), "-o", str(result), "--tier", "flash",
                     "--ocr-mode", "auto", "--format", "middle_json"],
                    env={**os.environ, "MINERU_TELEMETRY_DISABLED": "1", "PYTHONUTF8": "1"},
                    timeout=900, check=True,
                )
                result.replace(cache)
            except (subprocess.SubprocessError, OSError):
                if source.suffix.lower() != ".pdf":
                    raise
                print(f"{source.name} MinerU 失败，尝试 PDF 文本层")
    if cache.exists():
        data = json.loads(cache.read_text(encoding="utf-8"))
        pages = read_pages(data)
        if any(pages):
            return pages, "MinerU/" + data["extensions"]["mineru"]["parse_mode"]
    if source.suffix.lower() != ".pdf":
        raise RuntimeError("请安装支持 middle_json 的 mineru-kit")
    pages = [(p.extract_text() or "").replace("：", ":") for p in PdfReader(source).pages]
    if not any(pages):
        raise ValueError("扫描件缺少 OCR 结果")
    return pages, "pypdf"


@dataclass
class Topic:
    code: str
    title: str
    start: int
    end: int
    content: str
    tags: list[str] = field(default_factory=list)
    conditions: list[str] = field(default_factory=list)


@dataclass
class Guide:
    year: int
    status: str
    level: str | None
    organization: str
    topics: list[Topic]


def compact(value: str) -> str:
    return re.sub(r"\s+", "", value)


def _heading_hints(source: Path) -> dict[tuple[int, str], str]:
    # MinerU 可能把同一段内的标题和正文合并。仅用原 PDF 行界校对标题。
    hints = {}
    if source.suffix.lower() != ".pdf":
        return hints
    for i, page in enumerate(PdfReader(source).pages, 1):
        lines = (page.extract_text() or "").splitlines()
        for index, line in enumerate(lines):
            m = re.match(r"(指南建议\d+|子方向（.+?）)[:：](.+)", compact(line))
            if m:
                title = m[2].split("。")[0]
                if index + 1 < len(lines) and len(title) >= 15:
                    continuation = compact(lines[index+1])
                    if re.fullmatch(r"[\u4e00-\u9fffA-Za-z]{1,16}", continuation):
                        title += continuation
                hints[i, m[1]] = title
    return hints


def split_guide(source: Path, pages: list[str]) -> Guide:
    text = "\n".join(pages)
    offsets = [0]
    for page in pages:
        offsets.append(offsets[-1] + len(page) + 1)
    header = compact(text[:250] + source.stem)
    year = re.search(r"20\d{2}(?=年)", header)
    if not year:
        raise ValueError(f"无法确认指南年度 {source.name}")
    draft = "征求意见" in header
    level = "国家级" if re.search("国家重点研发计划|国家科技重大专项", header) else None
    org = next((s for s in ("中国工程院", "工业和信息化部") if s in header), "发布单位待核实")
    guide = Guide(int(year[0]), "draft" if draft else "guide", level, org, [])
    if "征求意见的通知" in header and "研究内容:" not in text and "指南建议1:" not in compact(text):
        guide.status = "notice"
        return guide

    def add(code, title, start, end, tags, conditions):
        content = text[start:end].strip()
        title = re.sub(r"\s+", " ", title).strip()
        if not 2 <= len(title) <= 150 or len(content) < 40:
            raise ValueError(f"请核对条目 {code} {title[:45]}，正文长度 {len(content)}")
        guide.topics.append(Topic(
            code, title, bisect.bisect_right(offsets, start),
            bisect.bisect_right(offsets, start + len(content) - 1), content,
            list(tags), list(conditions),
        ))

    if "重点支持方向" in text and "指南建议" in text:
        hints = _heading_hints(source)
        pattern = (r"(?m)^附件\s*(?P<section>\d+[-‑]\d+)|^重点支持方向(?P<group>[一二三四五六七八九十]+):"
                   r"|(?P<sub>子方向（[一二三四五六七八九十]+）):|指南建议\s*(?P<item>\d+)\s*:")
        markers = list(re.finditer(pattern, text))
        section = domain = group = direction = ""
        conditions = []
        for index, match in enumerate(markers):
            end = markers[index+1].start() if index+1 < len(markers) else len(text)
            rest = text[match.end():end].strip()
            if match["section"]:
                section = match["section"]
                domain_title = re.search(r"[—–-]\s*(\S+领域)", rest)
                if not domain_title:
                    raise ValueError(f"附件 {section} 的领域标题无法确认")
                domain = domain_title[1]
                common = re.split(r"指南内容:", rest)[0].split("领域", 1)[-1]
                conditions = [compact(c) for c in re.split(r"(?=财政资金|申报条件)", common) if c.strip()]
                group = direction = ""
                continue
            if match["group"]:
                group = match["group"]
                direction = compact(rest if domain == "合作交流领域" else rest.splitlines()[0])
                continue
            if not section or not group:
                raise ValueError("指南建议缺少附件或方向标题")
            if domain == "合作交流领域":
                if not match["sub"]:
                    raise ValueError("合作交流条目编号不明")
                code = f"{section}-{group}-{match['sub']}"
            elif match["item"]:
                code = f"{section}-{match['item']}"
            else:
                continue
            page = bisect.bisect_right(offsets, match.start())
            title = hints.get((page, compact(match[0][:-1])), "")
            if domain == "工业领域":
                title = compact(rest.split("。")[0])
            if not title:
                title = rest.splitlines()[0].split("。")[0]
            if domain == "合作交流领域":
                title = f"{title}（合作方向{group}）"
                add(code, title, match.start(), end, [domain, f"合作方向{group}"], [*conditions, direction])
            else:
                add(code, title, match.start(), end, [domain, direction], conditions)
    else:
        if re.search(r"项目\s*\d+[-‑]\d+:", text):
            pattern = r"项目\s*(\d+[-‑]\d+):"
        elif re.search(r"(?m)^\d+\.\d+\s*[\u4e00-\u9fff]", text):
            pattern = r"(?m)^(\d+\.\d+)(?=\s*[\u4e00-\u9fffA-Za-z])"
        else:
            pattern = r"(?m)^([1-9]\d*)[.、](?!\d)"
        headings = [m for m in re.finditer(pattern, text)
                    if not re.search(r"\.{3,}|…{2,}", text[m.end():].split("\n", 1)[0])]
        for index, match in enumerate(headings):
            end = headings[index+1].start() if index+1 < len(headings) else len(text)
            rest = text[match.end():end]
            boundary = re.search(r"\n(?:任务方向[一二三四五]|(?:一般|青年科学家)项目指南|\d+\.\s*面向|\d+\.\s*基础理论)", rest)
            if boundary:
                end = match.end() + boundary.start()
                rest = rest[:boundary.start()]
            title = re.split(r"研究内容:|[（(]项目类型:|关键词:|\n", rest.strip())[0]
            keywords = re.search(r"关键词:(.*?)(?:研究内容:|项目说明:|研究目标:|$)", rest, re.S)
            tags = re.split(r"[，；、;]", keywords[1].replace("\n", ""))[:6] if keywords else []
            conditions = [compact(m[0]) for m in re.finditer(
                r"(?:实施期限|经费比例及支持方式|申报方式):.*?(?=实施期限:|经费比例及支持方式:|申报方式:|$)", rest, re.S)]
            classes = re.findall(r"(?:青年科学家|一般)项目指南", text[:match.start()])
            if classes:
                tags.append(classes[-1])
            add(match[1], title, match.start(), end, tags, conditions)
    if not guide.topics or len({t.code for t in guide.topics}) != len(guide.topics):
        raise ValueError(f"未识别出唯一的项目编号，请核对 {source.name}")
    sequences = {}
    for topic in guide.topics:
        number = re.fullmatch(r"(.*[.‑-])?(\d+)", topic.code)
        if number:
            prefix = number[1] or ""
            if int(number[2]) != sequences.get(prefix, 0) + 1:
                raise ValueError(f"检测到编号跳跃，请核对 {topic.code}")
            sequences[prefix] = int(number[2])
    return guide
