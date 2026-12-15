import sqlite3
from pathlib import Path
from typing import Any

from app.core.config import DATA_ROOT


class FacultyRepository:
    """1207 位兰州大学教师档案只读 SQLite 仓储"""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or (DATA_ROOT / "faculty.sqlite3")
        if not self.db_path.is_file():
            raise FileNotFoundError(f"教师档案库不存在: {self.db_path}")

    def _connect(self) -> sqlite3.Connection:
        uri = f"file:{self.db_path.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _row_to_teacher(row: sqlite3.Row) -> dict[str, Any]:
        profile_url = (row["profile_url"] or "").strip() or None
        source_url = (row["source_url"] or "").strip() or (profile_url or "")
        source_level = (row["source_level"] or "homepage").strip()
        if source_level not in ("homepage", "list_only"):
            source_level = "homepage" if profile_url else "list_only"

        def _opt(val: str | None) -> str | None:
            if val is None:
                return None
            cleaned = val.strip()
            return cleaned if cleaned else None

        return {
            "teacher_id": row["teacher_id"],
            "name": row["name"],
            "college": row["college"],
            "title": _opt(row["title"]),
            "email": _opt(row["email"]),
            "phone": _opt(row["phone"]),
            "office": _opt(row["office"]),
            "research_interests": _opt(row["research_interests"]),
            "biography": _opt(row["biography"]),
            "profile_url": profile_url,
            "source_url": source_url,
            "source_level": source_level,
            "fetched_at": row["fetched_at"] or row["last_seen_at"] or "",
        }

    def list_colleges(self) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT college FROM teachers WHERE college != '' ORDER BY college ASC"
            ).fetchall()
            return [r["college"] for r in rows]

    def list_teachers(
        self,
        q: str | None = None,
        college: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        conditions: list[str] = []
        params: list[Any] = []
        if college and college.strip():
            conditions.append("t.college = ?")
            params.append(college.strip())
        if q and q.strip():
            like = f"%{q.strip()}%"
            conditions.append(
                "(t.name LIKE ? OR t.title LIKE ? OR t.research_interests LIKE ? OR t.biography LIKE ? OR t.college LIKE ?)"
            )
            params.extend([like, like, like, like, like])

        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        offset = (max(1, page) - 1) * page_size

        with self._connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM teachers t {where_sql}",
                params,
            ).fetchone()["cnt"]
            rows = conn.execute(
                f"""
                SELECT
                    t.*,
                    COALESCE(
                        (SELECT MAX(s.fetched_at) FROM sources s WHERE s.teacher_id = t.teacher_id),
                        t.last_seen_at
                    ) AS fetched_at
                FROM teachers t
                {where_sql}
                ORDER BY t.college ASC, t.name ASC
                LIMIT ? OFFSET ?
                """,
                [*params, page_size, offset],
            ).fetchall()
            return [self._row_to_teacher(r) for r in rows], int(total)

    def get_teacher(self, teacher_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    t.*,
                    COALESCE(
                        (SELECT MAX(s.fetched_at) FROM sources s WHERE s.teacher_id = t.teacher_id),
                        t.last_seen_at
                    ) AS fetched_at
                FROM teachers t
                WHERE t.teacher_id = ?
                """,
                (teacher_id,),
            ).fetchone()
            return self._row_to_teacher(row) if row else None

    def get_teachers_by_ids(self, teacher_ids: list[str]) -> dict[str, dict[str, Any]]:
        if not teacher_ids:
            return {}
        placeholders = ",".join("?" for _ in teacher_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    t.*,
                    COALESCE(
                        (SELECT MAX(s.fetched_at) FROM sources s WHERE s.teacher_id = t.teacher_id),
                        t.last_seen_at
                    ) AS fetched_at
                FROM teachers t
                WHERE t.teacher_id IN ({placeholders})
                """,
                teacher_ids,
            ).fetchall()
            return {r["teacher_id"]: self._row_to_teacher(r) for r in rows}

    def search_teachers(
        self,
        college: str | None = None,
        name: str | None = None,
        title: str | None = None,
        keyword: str | None = None,
        limit: int = 12,
        *,
        teacher_ids: tuple[str, ...] = (),
        exclude_teacher_ids: tuple[str, ...] = (),
        exact_name: bool = False,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """供 Agent 工具调用的结构化 SQL 精准筛选；稳定排序支持偏移分页。"""
        conditions: list[str] = []
        params: list[Any] = []
        if college and college.strip():
            conditions.append("t.college = ?")
            params.append(college.strip())
        if teacher_ids:
            placeholders = ", ".join("?" for _ in teacher_ids)
            conditions.append(f"t.teacher_id IN ({placeholders})")
            params.extend(teacher_ids)
        if exclude_teacher_ids:
            placeholders = ", ".join("?" for _ in exclude_teacher_ids)
            conditions.append(f"t.teacher_id NOT IN ({placeholders})")
            params.extend(exclude_teacher_ids)
        if name and name.strip():
            conditions.append("t.name = ?" if exact_name else "t.name LIKE ?")
            params.append(name.strip() if exact_name else f"%{name.strip()}%")
        if title and title.strip():
            conditions.append("t.title LIKE ?")
            params.append(f"%{title.strip()}%")
        if keyword and keyword.strip():
            kw = f"%{keyword.strip()}%"
            conditions.append(
                "(t.research_interests LIKE ? OR t.biography LIKE ? OR t.name LIKE ?)"
            )
            params.extend([kw, kw, kw])

        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        limit = max(1, min(limit, 30))
        offset = max(0, offset)

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    t.*,
                    COALESCE(
                        (SELECT MAX(s.fetched_at) FROM sources s WHERE s.teacher_id = t.teacher_id),
                        t.last_seen_at
                    ) AS fetched_at
                FROM teachers t
                {where_sql}
                ORDER BY
                    CASE WHEN t.source_level = 'homepage' THEN 0 ELSE 1 END,
                    t.college ASC,
                    t.name ASC,
                    t.teacher_id ASC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
            return [self._row_to_teacher(r) for r in rows]

    def list_all_teachers(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    t.*,
                    COALESCE(
                        (SELECT MAX(s.fetched_at) FROM sources s WHERE s.teacher_id = t.teacher_id),
                        t.last_seen_at
                    ) AS fetched_at
                FROM teachers t
                ORDER BY t.teacher_id ASC
                """
            ).fetchall()
            return [self._row_to_teacher(r) for r in rows]


faculty_repo = FacultyRepository()
