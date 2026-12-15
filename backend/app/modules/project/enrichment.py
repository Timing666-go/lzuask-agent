"""本地模型仅摘取原文术语，数值、资格、日期和页码保留原文依据。"""
import hashlib
from pathlib import Path

import httpx
from pydantic import BaseModel, Field

from app.core.config import settings
from app.modules.project.guides import Topic, compact


class Keywords(BaseModel):
    terms: list[str] = Field(max_length=4)


async def enrich(topics: list[Topic], folder: Path, model: str) -> None:
    base = settings.rag.ollama_base_url.rstrip("/")
    async with httpx.AsyncClient(timeout=120, trust_env=False) as http:
        for topic in topics:
            snippet = topic.title + "\n" + topic.content[:360]
            key = hashlib.sha256((model + snippet).encode()).hexdigest()
            path = folder / f"terms-{key}.json"
            if path.exists():
                data = Keywords.model_validate_json(path.read_bytes())
            else:
                response = await http.post(base + "/api/chat", json={
                    "model": model, "stream": False, "format": Keywords.model_json_schema(),
                    "options": {"temperature": 0, "num_predict": 120},
                    "messages": [
                        {"role": "system", "content": "从项目中摘录3个简短的技术关键词，必须是正文中连续原文。只输出含 terms 数组的JSON。"},
                        {"role": "user", "content": snippet},
                    ],
                })
                response.raise_for_status()
                data = Keywords.model_validate_json(response.json()["message"]["content"])
                temporary = path.with_suffix(".tmp")
                temporary.write_text(data.model_dump_json(), encoding="utf-8")
                temporary.replace(path)
            terms = [s.strip() for s in data.terms if 2 <= len(s.strip()) <= 20 and compact(s) in compact(snippet)]
            topic.tags = list(dict.fromkeys(tag.strip() for tag in [*topic.tags, *terms] if tag.strip()))
