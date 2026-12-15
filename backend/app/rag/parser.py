import os
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from pypdf import PdfReader

from app.core.logging import get_logger

logger = get_logger(__name__)

PLAIN_TEXT_EXTS = {".txt", ".md", ".markdown", ".csv", ".json"}
MINERU_EXTS = {".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".rtf"}
SUPPORTED_ATTACHMENT_EXTS = PLAIN_TEXT_EXTS | MINERU_EXTS
_INLINE_IMAGE_DATA = re.compile(
    r"data:image/[a-z0-9.+-]+(?:;[a-z0-9_-]+=[^;,\s\"'<>]+)*;base64,[a-z0-9+/_-]+={0,2}",
    re.IGNORECASE,
)


def replace_inline_image_data(text: str) -> str:
    """替换内嵌图片数据，保留链接周围的图注和正文。"""
    return _INLINE_IMAGE_DATA.sub("[内嵌图片]", text)


def _find_mineru_cli() -> str | None:
    cli = shutil.which("mineru-kit")
    if cli:
        return cli
    uv_cli = (
        Path(os.environ.get("APPDATA", ""))
        / "uv"
        / "tools"
        / "mineru"
        / "Scripts"
        / "mineru-kit.exe"
    )
    return str(uv_cli) if uv_cli.is_file() else None


def _read_plain_text(file_path: Path) -> str:
    raw = file_path.read_bytes()
    for encoding in ("utf-8", "utf-8-sig", "gb18030", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_pdf_with_pypdf(file_path: Path) -> str:
    reader = PdfReader(str(file_path))
    pages = []
    for idx, page in enumerate(reader.pages, start=1):
        text = (page.extract_text() or "").strip()
        if text:
            pages.append(f"## 第 {idx} 页\n\n{text}")
    return "\n\n".join(pages)


def parse_document_to_markdown(file_path: Path) -> str:
    """使用本地 MinerU (--tier flash --ocr-mode txt) 快速解析文档，失败时回退到 pypdf/纯文本"""
    ext = file_path.suffix.lower()
    if ext in PLAIN_TEXT_EXTS:
        return _read_plain_text(file_path).strip()

    if ext not in MINERU_EXTS:
        raise ValueError(f"不支持的文档格式: {ext}")

    mineru_cli = _find_mineru_cli()
    if mineru_cli:
        try:
            with TemporaryDirectory() as tmp_dir:
                out_md = Path(tmp_dir) / "parsed.md"
                cmd = [
                    mineru_cli,
                    "parse",
                    str(file_path),
                    "-o",
                    str(out_md),
                    "--tier",
                    "flash",
                    "--ocr-mode",
                    "txt",
                ]
                proc = subprocess.run(
                    cmd,
                    env={**os.environ, "MINERU_TELEMETRY_DISABLED": "1"},
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=90,
                )
                if proc.returncode == 0 and out_md.is_file():
                    content = out_md.read_text(encoding="utf-8").strip()
                    if content:
                        return content
                logger.warning("mineru_no_text", return_code=proc.returncode)
        except Exception as exc:
            logger.warning("mineru_failed", error_type=type(exc).__name__)

    if ext == ".pdf":
        text = _extract_pdf_with_pypdf(file_path).strip()
        if text:
            return text

    raise RuntimeError("未能从上传文档中提取到有效文本内容。")
