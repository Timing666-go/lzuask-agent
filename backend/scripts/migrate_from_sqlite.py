"""把旧 Go 后端（LZU_ASK_ragflow）的 SQLite 数据迁移到新后端的 PostgreSQL。

迁移对象（旧库 /opt/lzuask/repo/data/app.sqlite3）：

    users           -> users                （账号，bcrypt 哈希原样搬过去）
    conversations   -> conversations        （会话）
    turns           -> conversation_turns   （历史问答，一轮一行）
    attachments     -> attachments          （附件元数据，标成 archived）
    images          -> uploaded_images      （图片元数据）+ 原文件
    附件/图片原文件 -> data/uploads/...

明确不迁移的：
    * 旧登录会话（原本就只存在 Go 进程内存里，重启即失效）—— 所有人重新登录一次；
    * 旧 RAGFlow 侧的附件解析块（chunks_json / dataset_id / document_id）—— 新检索是自研
      Milvus 管线，历史附件无法复用，一律标成 archived，让前端提示"请重新上传"；
    * 教师库（faculty.sqlite3）—— 由 scripts/ingest_teachers.py 单独重建。

用法（在 backend 目录下执行，需要目标 PostgreSQL 已启动）：

    uv run python -m scripts.migrate_from_sqlite \
        --src-dir /opt/lzuask/repo/data

    # 只看统计不写库
    uv run python -m scripts.migrate_from_sqlite --src-dir /opt/lzuask/repo/data --dry-run

    # 不搬附件/图片原文件
    uv run python -m scripts.migrate_from_sqlite --src-dir /opt/lzuask/repo/data --skip-files

脚本是幂等的：重复执行只会把已有行覆盖成同样的值，不会产生重复数据。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import text  # noqa: E402

from app.core.config import DATA_ROOT  # noqa: E402
from app.infra.database import (  # noqa: E402
    close_database,
    engine,
    ensure_database_exists,
)

from app.infra.schema import ensure_schema  # noqa: E402

IMAGE_EXT_BY_CONTENT_TYPE = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}

ARCHIVED_MESSAGE = (
    "该附件来自旧版服务，原始解析结果未能迁移。"
    "如需继续基于它提问，请重新上传。"
)

_FRACTION_RE = re.compile(r"(\.\d{6})\d+")


# --------------------------------------------------------------------------- #
# 基础读取工具
# --------------------------------------------------------------------------- #
def open_sqlite(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise FileNotFoundError(f"找不到 SQLite 文件：{path}")
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def parse_ts(raw: Any, fallback: datetime) -> datetime:
    """解析旧库里的 RFC3339Nano 时间戳（纳秒会被截到微秒）。"""
    if not raw:
        return fallback
    value = str(raw).strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    value = _FRACTION_RE.sub(r"\1", value)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return fallback
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def load_json(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def count(conn: sqlite3.Connection, table: str) -> int:
    try:
        return int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
    except sqlite3.Error:
        return 0


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


# --------------------------------------------------------------------------- #
# 原文件搬运
# --------------------------------------------------------------------------- #
def copy_attachment_file(
    src_dir: Path,
    dst_dir: Path,
    attachment_id: str,
    filename: str,
) -> Path | None:
    """旧库把附件原文存成 <att_id>.bin，新库按 <att_id><ext> 存。"""
    source = src_dir / f"{attachment_id}.bin"
    if not source.is_file():
        return None
    ext = Path(filename or "").suffix.lower() or ".bin"
    if len(ext) > 10 or not re.fullmatch(r"\.[A-Za-z0-9]+", ext):
        ext = ".bin"
    destination = dst_dir / f"{attachment_id}{ext}"
    shutil.copy2(source, destination)
    return destination


def copy_image_file(
    src_dir: Path,
    dst_dir: Path,
    image_id: str,
    content_type: str,
    filename: str,
) -> Path | None:
    ext = IMAGE_EXT_BY_CONTENT_TYPE.get(content_type or "")
    if ext is None:
        ext = Path(filename or "").suffix.lower() or ".bin"
    source = src_dir / f"{image_id}{ext}"
    if not source.is_file():
        return None
    destination = dst_dir / f"{image_id}{ext}"
    shutil.copy2(source, destination)
    return destination


# --------------------------------------------------------------------------- #
# 逐表迁移
# --------------------------------------------------------------------------- #
async def migrate_users(conn: sqlite3.Connection, dry_run: bool) -> tuple[int, int]:
    rows = conn.execute(
        "SELECT user_id, username, display_name, password_hash,"
        " must_change_password, created_at, updated_at FROM users"
    ).fetchall()
    now = datetime.now(timezone.utc)

    if dry_run:
        return len(rows), len(rows)

    async with engine.begin() as tx:
        for row in rows:
            created = parse_ts(row["created_at"], now)
            # 新库可能在空库时自动建过 admin，同名不同 id 会撞 username 唯一索引
            await tx.execute(
                text(
                    "DELETE FROM users WHERE username = :username AND user_id <> :user_id"
                ),
                {"username": row["username"], "user_id": row["user_id"]},
            )
            await tx.execute(
                text(
                    """
                    INSERT INTO users (user_id, username, display_name, password_hash,
                                       must_change_password, created_at, updated_at)
                    VALUES (:user_id, :username, :display_name, :password_hash,
                            :must_change_password, :created_at, :updated_at)
                    ON CONFLICT (user_id) DO UPDATE SET
                        username = EXCLUDED.username,
                        display_name = EXCLUDED.display_name,
                        password_hash = EXCLUDED.password_hash,
                        must_change_password = EXCLUDED.must_change_password,
                        updated_at = EXCLUDED.updated_at
                    """
                ),
                {
                    "user_id": row["user_id"],
                    "username": row["username"],
                    "display_name": row["display_name"] or row["username"],
                    "password_hash": row["password_hash"],
                    "must_change_password": bool(row["must_change_password"]),
                    "created_at": created,
                    "updated_at": parse_ts(row["updated_at"], created),
                },
            )
    return len(rows), len(rows)


async def migrate_conversations(
    conn: sqlite3.Connection, dry_run: bool
) -> tuple[int, int]:
    if not table_exists(conn, "conversations"):
        return 0, 0
    rows = conn.execute(
        "SELECT conversation_id, user_id, title, created_at, updated_at FROM conversations"
    ).fetchall()
    now = datetime.now(timezone.utc)
    if dry_run:
        return len(rows), len(rows)

    async with engine.begin() as tx:
        for row in rows:
            created = parse_ts(row["created_at"], now)
            await tx.execute(
                text(
                    """
                    INSERT INTO conversations (conversation_id, user_id, title,
                                               created_at, updated_at)
                    VALUES (:conversation_id, :user_id, :title, :created_at, :updated_at)
                    ON CONFLICT (conversation_id) DO UPDATE SET
                        user_id = EXCLUDED.user_id,
                        title = EXCLUDED.title,
                        updated_at = EXCLUDED.updated_at
                    """
                ),
                {
                    "conversation_id": row["conversation_id"],
                    "user_id": row["user_id"],
                    "title": (row["title"] or "")[:200],
                    "created_at": created,
                    "updated_at": parse_ts(row["updated_at"], created),
                },
            )
    return len(rows), len(rows)


async def migrate_turns(conn: sqlite3.Connection, dry_run: bool) -> tuple[int, int]:
    """turns -> conversation_turns。

    字段对应关系（容易踩的三处）：
        answer      -> answer_text
        images      -> image_urls（旧库存的是 image_id，新库要可直接放进 <img src> 的地址）
        attachments -> attachments（快照，含 attachment_id + filename）
    """
    if not table_exists(conn, "turns"):
        return 0, 0

    columns = {row[1] for row in conn.execute("PRAGMA table_info(turns)")}
    has_attachments = "attachments" in columns
    select_columns = (
        "SELECT turn_id, conversation_id, turn_index, question, college, answer,"
        " route, status, teacher_ids, citations, images, error, request_id, created_at"
        + (", attachments" if has_attachments else ", '[]' AS attachments")
        + " FROM turns ORDER BY conversation_id, turn_index"
    )

    rows = conn.execute(select_columns).fetchall()
    now = datetime.now(timezone.utc)
    if dry_run:
        return len(rows), len(rows)

    async with engine.begin() as tx:
        for row in rows:
            created = parse_ts(row["created_at"], now)
            status = (row["status"] or "").strip() or "failed"
            image_urls = [
                f"/api/v1/images/{image_id}"
                for image_id in load_json(row["images"], [])
                if isinstance(image_id, str) and image_id
            ]
            teacher_ids = [
                tid for tid in load_json(row["teacher_ids"], []) if isinstance(tid, str)
            ]
            citations = [
                item
                for item in load_json(row["citations"], [])
                if isinstance(item, dict)
            ]
            attachments = [
                {
                    "attachment_id": str(item.get("attachment_id") or ""),
                    "filename": str(item.get("filename") or ""),
                }
                for item in load_json(row["attachments"], [])
                if isinstance(item, dict)
            ]
            await tx.execute(
                text(
                    """
                    INSERT INTO conversation_turns (
                        conversation_id, turn_index, question, college, status, route,
                        answer_text, teacher_ids, citations, error, image_urls,
                        attachments, created_at, updated_at)
                    VALUES (
                        :conversation_id, :turn_index, :question, :college, :status, :route,
                        :answer_text, CAST(:teacher_ids AS JSONB), CAST(:citations AS JSONB),
                        :error, CAST(:image_urls AS JSONB), CAST(:attachments AS JSONB),
                        :created_at, :updated_at)
                    ON CONFLICT (conversation_id, turn_index) DO UPDATE SET
                        question = EXCLUDED.question,
                        college = EXCLUDED.college,
                        status = EXCLUDED.status,
                        route = EXCLUDED.route,
                        answer_text = EXCLUDED.answer_text,
                        teacher_ids = EXCLUDED.teacher_ids,
                        citations = EXCLUDED.citations,
                        error = EXCLUDED.error,
                        image_urls = EXCLUDED.image_urls,
                        attachments = EXCLUDED.attachments
                    """
                ),
                {
                    "conversation_id": row["conversation_id"],
                    "turn_index": int(row["turn_index"]),
                    "question": row["question"] or "",
                    "college": row["college"] or "",
                    "status": status,
                    "route": row["route"] or "",
                    "answer_text": row["answer"] or "",
                    "teacher_ids": json.dumps(teacher_ids, ensure_ascii=False),
                    "citations": json.dumps(citations, ensure_ascii=False),
                    "error": (row["error"] or None),
                    "image_urls": json.dumps(image_urls, ensure_ascii=False),
                    "attachments": json.dumps(attachments, ensure_ascii=False),
                    "created_at": created,
                    "updated_at": created,
                },
            )
    return len(rows), len(rows)


async def migrate_attachments(
    conn: sqlite3.Connection,
    src_dir: Path,
    dry_run: bool,
    skip_files: bool,
) -> tuple[int, int]:
    """旧附件一律迁成 archived（is_active=false、已过期、状态 failed）。

    理由：新检索是自研 Milvus 管线，旧 RAGFlow 的 chunks 无法复用；如果把 status
    标成 ready 而不带向量，用户"选中附件提问"会静默检索不到任何东西 —— 比明确
    提示重新上传更糟。
    """
    if not table_exists(conn, "attachments"):
        return 0, 0

    rows = conn.execute(
        "SELECT attachment_id, user_id, conversation_id, filename, status, message,"
        " active, created_at FROM attachments"
    ).fetchall()
    now = datetime.now(timezone.utc)
    if dry_run:
        return len(rows), len(rows)

    old_dir = src_dir / "attachments"
    new_dir = DATA_ROOT / "uploads" / "attachments"
    if not skip_files:
        new_dir.mkdir(parents=True, exist_ok=True)

    copied = 0
    async with engine.begin() as tx:
        for row in rows:
            created = parse_ts(row["created_at"], now)
            file_path = ""
            if not skip_files:
                destination = copy_attachment_file(
                    old_dir, new_dir, row["attachment_id"], row["filename"] or ""
                )
                if destination is not None:
                    file_path = str(destination)
                    copied += 1
            await tx.execute(
                text(
                    """
                    INSERT INTO attachments (
                        attachment_id, user_id, conversation_id, filename, file_path,
                        status, error_message, full_text, is_active, expires_at,
                        created_at, updated_at)
                    VALUES (
                        :attachment_id, :user_id, :conversation_id, :filename, :file_path,
                        'failed', :error_message, NULL, false,
                        :expires_at, :created_at, :updated_at)
                    ON CONFLICT (attachment_id) DO UPDATE SET
                        file_path = CASE WHEN EXCLUDED.file_path <> ''
                                         THEN EXCLUDED.file_path
                                         ELSE attachments.file_path END,
                        error_message = EXCLUDED.error_message,
                        is_active = false,
                        expires_at = EXCLUDED.expires_at
                    """
                ),
                {
                    "attachment_id": row["attachment_id"],
                    "user_id": row["user_id"],
                    "conversation_id": (row["conversation_id"] or None),
                    "filename": row["filename"] or "",
                    "file_path": file_path,
                    "error_message": (row["message"] or "").strip()
                    or ARCHIVED_MESSAGE,
                    "expires_at": created + timedelta(hours=24),
                    "created_at": created,
                    "updated_at": created,
                },
            )
    print(f"  附件原文件已复制 {copied} 个 -> {new_dir}")
    return len(rows), len(rows)


async def migrate_images(
    conn: sqlite3.Connection,
    src_dir: Path,
    dry_run: bool,
    skip_files: bool,
) -> tuple[int, int]:
    if not table_exists(conn, "images"):
        return 0, 0

    rows = conn.execute(
        "SELECT image_id, user_id, filename, content_type, bytes, created_at FROM images"
    ).fetchall()
    now = datetime.now(timezone.utc)
    if dry_run:
        return len(rows), len(rows)

    old_dir = src_dir / "images"
    new_dir = DATA_ROOT / "uploads" / "images"
    if not skip_files:
        new_dir.mkdir(parents=True, exist_ok=True)

    copied = 0
    async with engine.begin() as tx:
        for row in rows:
            created = parse_ts(row["created_at"], now)
            file_path = ""
            if not skip_files:
                destination = copy_image_file(
                    old_dir,
                    new_dir,
                    row["image_id"],
                    row["content_type"] or "",
                    row["filename"] or "",
                )
                if destination is not None:
                    file_path = str(destination)
                    copied += 1
            await tx.execute(
                text(
                    """
                    INSERT INTO uploaded_images (image_id, user_id, filename,
                                                 content_type, bytes_size, file_path,
                                                 created_at)
                    VALUES (:image_id, :user_id, :filename, :content_type,
                            :bytes_size, :file_path, :created_at)
                    ON CONFLICT (image_id) DO UPDATE SET
                        filename = EXCLUDED.filename,
                        content_type = EXCLUDED.content_type,
                        bytes_size = EXCLUDED.bytes_size,
                        file_path = CASE WHEN EXCLUDED.file_path <> ''
                                         THEN EXCLUDED.file_path
                                         ELSE uploaded_images.file_path END
                    """
                ),
                {
                    "image_id": row["image_id"],
                    "user_id": row["user_id"],
                    "filename": row["filename"] or row["image_id"],
                    "content_type": row["content_type"] or "application/octet-stream",
                    "bytes_size": int(row["bytes"] or 0),
                    "file_path": file_path,
                    "created_at": created,
                },
            )
    print(f"  图片原文件已复制 {copied} 个 -> {new_dir}")
    return len(rows), len(rows)


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
async def run(args: argparse.Namespace) -> int:
    src_dir = Path(args.src_dir).expanduser().resolve()
    app_db = Path(args.app_db).expanduser().resolve() if args.app_db else src_dir / "app.sqlite3"
    print(f"源目录   : {src_dir}")
    print(f"源数据库 : {app_db}")
    print(f"目标库   : {args.db_hint}")
    print(f"数据根   : {DATA_ROOT}")
    print(f"模式     : {'DRY-RUN（不写库）' if args.dry_run else '实际写入'}\n")

    conn = open_sqlite(app_db)
    try:
        if not args.dry_run:
            await ensure_database_exists()
            await ensure_schema(engine)

        results: list[tuple[str, int, int]] = []
        results.append(("users", *await migrate_users(conn, args.dry_run)))
        results.append(
            ("conversations", *await migrate_conversations(conn, args.dry_run))
        )
        results.append(("turns", *await migrate_turns(conn, args.dry_run)))
        results.append(
            (
                "attachments",
                *await migrate_attachments(conn, src_dir, args.dry_run, args.skip_files),
            )
        )
        results.append(
            ("images", *await migrate_images(conn, src_dir, args.dry_run, args.skip_files))
        )
    finally:
        conn.close()

    summary = "源 -> 预计迁移行数" if args.dry_run else "源 -> 目标写入行数"
    print(f"\n迁移结果（{summary}）：")
    for name, source_rows, written in results:
        print(f"  {name:<14} {source_rows:>7} -> {written:>7}")

    if not args.dry_run:
        # 迁移完再核对一遍目标库真实行数，避免"写进去但没提交"这类误判
        async with engine.connect() as db:
            print("\n目标库实际行数：")
            for table in (
                "users",
                "conversations",
                "conversation_turns",
                "attachments",
                "uploaded_images",
            ):
                total = await db.scalar(text(f"SELECT COUNT(*) FROM {table}"))
                print(f"  {table:<20} {total}")

    await close_database()
    print("\n完成。下一步：确认管理员账号能登录，再启动后端服务。")
    return 0


def main(argv: list[str] | None = None) -> int:
    from app.core.config import settings

    parser = argparse.ArgumentParser(
        description="旧 Go 后端 SQLite -> 新后端 PostgreSQL 数据迁移"
    )
    parser.add_argument(
        "--src-dir",
        default="/opt/lzuask/repo/data",
        help="旧数据目录（含 app.sqlite3 / attachments / images）",
    )
    parser.add_argument("--app-db", default=None, help="指定 app.sqlite3 路径")
    parser.add_argument(
        "--skip-files", action="store_true", help="只迁元数据，不复制附件与图片原文件"
    )
    parser.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    args = parser.parse_args(argv)
    args.db_hint = f"{settings.db.host}:{settings.db.port}/{settings.db.name}"
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
