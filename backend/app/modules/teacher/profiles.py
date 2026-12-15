from pathlib import Path

from app.core.config import DATA_ROOT


def teacher_markdown_path(teacher_id: str) -> Path:
    return DATA_ROOT / "teacher_markdowns" / f"teacher_{teacher_id}.md"


def read_teacher_markdown(teacher_id: str) -> str | None:
    """读取原始教师档案，缺档时由调用方决定如何使用目录字段。"""
    try:
        return teacher_markdown_path(teacher_id).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
