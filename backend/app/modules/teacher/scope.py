from dataclasses import dataclass
from typing import Any, Iterable

from app.infra.faculty_db import faculty_repo


_COLLEGE_ALIASES = {
    "ai院": "人工智能学院",
    "ai学院": "人工智能学院",
    "信息学院": "信息科学与工程学院",
    "信院": "信息科学与工程学院",
    "资环学院": "资源环境学院",
    "地矿学院": "地质科学与矿产资源学院",
    "土木学院": "土木工程与力学学院",
    "化工学院": "化学化工学院",
    "生科院": "生命科学学院",
    "大气学院": "大气科学学院",
}


def resolve_college(raw: str | None) -> str | None:
    if not raw or not raw.strip():
        return None
    key = raw.strip().casefold()
    colleges = faculty_repo.list_colleges()
    for college in colleges:
        if college.casefold() == key:
            return college
    key = _COLLEGE_ALIASES.get(key, key)
    matches = [college for college in colleges if key in college.casefold()]
    if len(matches) != 1:
        raise ValueError("学院名称未匹配到唯一目录，请确认学院。")
    return matches[0]


@dataclass(frozen=True, slots=True)
class TeacherScope:
    college: str | None = None
    teacher_ids: tuple[str, ...] = ()

    def narrow(
        self, college: str | None = None, teacher_ids: Iterable[str] | None = None,
    ) -> "TeacherScope":
        requested_college = resolve_college(college)
        if self.college and requested_college and self.college != requested_college:
            raise ValueError("工具查询的学院超出用户指定范围。")
        requested_ids = tuple(dict.fromkeys(tid.strip() for tid in (teacher_ids or ()) if tid.strip()))
        if self.teacher_ids and requested_ids:
            requested = set(requested_ids)
            requested_ids = tuple(tid for tid in self.teacher_ids if tid in requested)
            if not requested_ids:
                raise ValueError("工具查询的教师超出用户指定范围。")
        return TeacherScope(self.college or requested_college, requested_ids or self.teacher_ids)

    def allows(self, teacher: dict[str, Any]) -> bool:
        return (
            (self.college is None or teacher["college"] == self.college)
            and (not self.teacher_ids or teacher["teacher_id"] in self.teacher_ids)
        )
