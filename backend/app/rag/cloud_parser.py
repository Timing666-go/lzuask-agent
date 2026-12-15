import re
from pathlib import Path

import httpx

from app.core.config import DocumentSettings
from app.core.exceptions import AppError
from app.rag.parser import PLAIN_TEXT_EXTS


class DocumentParseError(ValueError):
    """A user-visible error that repeating the same parse cannot fix."""


class DeepSeekOCR:
    extensions = {".pdf", ".doc", ".docx", ".ppt", ".pptx"}
    layout_box = re.compile(r"<｜box｜>.*?<｜/box｜>", re.DOTALL)

    @classmethod
    def parse(cls, path: Path, config: DocumentSettings) -> str:
        with path.open("rb") as source:
            response = httpx.post(
                f"{config.base_url.rstrip('/')}/v1/tools/ocr",
                headers={"Authorization": f"Bearer {config.api_key.get_secret_value()}"},
                data={"purpose": "text_recognition"},
                files={"file": (path.name, source, "application/octet-stream")},
                timeout=httpx.Timeout(190, connect=10),
            )
        if response.status_code in (401, 402, 403):
            raise DocumentParseError("文档解析服务暂不可用，请联系管理员。")
        if response.status_code in (400, 413, 422):
            raise DocumentParseError("无法处理该文件，请检查格式、大小或密码保护。")
        response.raise_for_status()
        result = response.json()
        if result.get("error"):
            raise RuntimeError("云解析服务未完成识别")

        pages = sorted(result["pages"], key=lambda page: page["index"])
        if len(pages) != result["page_count"]:
            raise ValueError("云解析页数不一致")
        sections = []
        for index, page in enumerate(pages):
            if page["index"] != index or page["finish_reason"] != "stop":
                raise DocumentParseError(f"第 {index + 1} 页识别不完整，请拆分文件后重新上传。")
            body = cls.layout_box.sub("", page["text"]).replace("<｜ref｜>", "").replace("<｜/ref｜>", "").strip()
            if body:
                sections.append(f"## 第 {index + 1} 页\n\n{body}")
        if not sections:
            raise DocumentParseError("未识别到正文。")
        return "\n\n".join(sections)


# Each protocol owns its supported formats and converts its response to Markdown.
PROTOCOLS = {"deepseek_ocr": DeepSeekOCR}


def _cloud_profile(config: DocumentSettings) -> str | None:
    if config.protocol in PROTOCOLS and config.base_url and config.api_key.get_secret_value():
        return f"{config.protocol}@{config.base_url.rstrip('/')}"
    return None


def select_profile(config: DocumentSettings, ext: str) -> str:
    if config.default == "local" or ext in PLAIN_TEXT_EXTS:
        return "local"
    adapter = PROTOCOLS.get(config.protocol)
    if adapter and ext not in adapter.extensions:
        return "local"
    profile = _cloud_profile(config)
    if not profile:
        raise AppError("DOCUMENT_PARSE_UNAVAILABLE", "文档解析服务暂不可用，请联系管理员。", 503)
    return profile


def parse_cloud_document(path: Path, profile: str, config: DocumentSettings) -> str:
    if profile != _cloud_profile(config):
        raise DocumentParseError("文档解析服务已变更，请重新上传。")
    return PROTOCOLS[config.protocol].parse(path, config)
