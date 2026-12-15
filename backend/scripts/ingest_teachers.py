"""批量将 1207 位兰州大学教师档案写入 PostgreSQL (teacher_parent_chunks) 与 Milvus (lzu_teachers)"""

import asyncio

from app.common.models import Base
from app.core.config import settings
from app.core.logging import configure_logging, get_logger
from app.infra.database import close_database, engine, ensure_database_exists
from app.infra.faculty_db import faculty_repo
from app.modules.teacher.profiles import teacher_markdown_path
from app.rag import models as _rag_models  # noqa: F401
from app.rag.pipeline import TeacherRAGPipeline
from app.rag.runtime import open_vector_store

configure_logging(settings.logging.level)
logger = get_logger(__name__)


async def main() -> None:
    try:
        await ensure_database_exists()
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        teachers = faculty_repo.list_all_teachers()
        teachers_with_md = [
            (teacher, teacher_markdown_path(teacher["teacher_id"])) for teacher in teachers
        ]
        logger.info(f"准备导入 {len(teachers_with_md)} 位教师档案到 PostgreSQL + Milvus...")

        async with open_vector_store(settings.rag.teacher_collection) as vector_store:
            total_parents, total_children = await TeacherRAGPipeline(vector_store).ingest_batch(
                teachers_with_md,
                reset_collection=True,
                batch_size=40,
            )
        logger.info(
            f"全部教师档案入库完成✅️ 共 {len(teachers_with_md)} 位教师，"
            f"{total_parents} 个父块，{total_children} 个子向量块！"
        )
    finally:
        await close_database()


if __name__ == "__main__":
    asyncio.run(main())
