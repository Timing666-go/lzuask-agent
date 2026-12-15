"""List or clean ephemeral Ask checkpoints created by earlier versions."""

import argparse
import asyncio
from datetime import datetime, timedelta, timezone

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from app.infra.checkpointer import checkpoint_pool, close_checkpointer


async def prune(apply: bool, older_than_hours: int) -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=older_than_hours)
    try:
        await checkpoint_pool.open()
        await checkpoint_pool.wait()
        async with checkpoint_pool.connection() as conn:
            result = await conn.execute(
                """
                SELECT thread_id
                FROM checkpoints
                WHERE thread_id ~ %s
                GROUP BY thread_id
                HAVING max((checkpoint ->> 'ts')::timestamptz) < %s
                """,
                (r"^ephemeral_[0-9a-f]{32}$", cutoff),
            )
            threads = [row["thread_id"] for row in await result.fetchall()]

        if apply:
            saver = AsyncPostgresSaver(checkpoint_pool)
            for thread_id in threads:
                await saver.adelete_thread(thread_id)
            print(f"Deleted {len(threads)} ephemeral threads.")
        else:
            print(f"Dry run: {len(threads)} ephemeral threads eligible for deletion.")
    finally:
        await close_checkpointer()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--older-than-hours", type=int, default=24)
    args = parser.parse_args()
    if args.older_than_hours < 1:
        parser.error("--older-than-hours must be at least 1")
    asyncio.run(prune(args.apply, args.older_than_hours))
