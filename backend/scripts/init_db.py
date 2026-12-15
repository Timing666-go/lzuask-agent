"""初始化 PostgreSQL 数据库 lzu_ask、全部业务表及默认管理员账号"""

import asyncio

from app.core.config import settings
from app.core.logging import configure_logging, get_logger
from app.infra.database import (
    AsyncSessionFactory,
    close_database,
    engine,
    ensure_database_exists,
)
from app.infra.schema import ensure_schema
from app.modules.auth.service import AuthService

configure_logging(settings.logging.level)
logger = get_logger(__name__)


async def main() -> None:
    try:
        await ensure_database_exists()
        await ensure_schema(engine)
        logger.info("PostgreSQL 全部业务表初始化完成~✅️")

        async with AsyncSessionFactory() as session:
            await AuthService(session).ensure_default_admin()
    finally:
        await close_database()


if __name__ == "__main__":
    asyncio.run(main())
