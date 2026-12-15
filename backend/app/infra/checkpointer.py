from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

checkpoint_pool = AsyncConnectionPool(
    conninfo=settings.db.checkpoint_url,
    min_size=1,
    max_size=5,
    kwargs={
        "autocommit": True,
        "prepare_threshold": 0,
        "row_factory": dict_row,
    },
    open=False,
)


def ask_thread_id(conversation_id: str) -> str:
    return f"ask:{conversation_id}"


async def init_checkpointer() -> AsyncPostgresSaver:
    await checkpoint_pool.open()
    await checkpoint_pool.wait()
    checkpointer = AsyncPostgresSaver(checkpoint_pool)
    await checkpointer.setup()
    logger.info("LangGraph Checkpointer 初始化成功~✅️")
    return checkpointer


async def close_checkpointer() -> None:
    await checkpoint_pool.close()
    logger.info("LangGraph Checkpointer 连接池已关闭")
