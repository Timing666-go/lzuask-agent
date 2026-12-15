import asyncio
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.infra.schema import ensure_schema
from app.modules.auth.models import User, UserSession


@pytest.fixture
def run_postgres():
    url = os.environ.get("LZU_TEST_DATABASE_URL") or os.environ.get("LZU_ADMIN_TEST_DATABASE_URL")
    if not url:
        pytest.skip("set LZU_TEST_DATABASE_URL to a disposable PostgreSQL database")
    parsed = make_url(url)
    if not parsed.database or not parsed.database.startswith("lzuask_test"):
        pytest.fail("tests require a database named lzuask_test*")

    def run(check):
        async def scenario():
            schema = f"lzu_test_{uuid4().hex}"
            control = create_async_engine(url)
            try:
                async with control.begin() as conn:
                    await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
                engine = create_async_engine(
                    url, connect_args={"server_settings": {"search_path": schema}},
                    pool_size=1, max_overflow=0, pool_timeout=2.0,
                )
                factory = async_sessionmaker(engine, expire_on_commit=False)
                try:
                    await ensure_schema(engine)
                    async with factory.begin() as session:
                        session.add(User(
                            user_id="test-user", username="test-user", display_name="测试账号", password_hash="unused",
                        ))
                        await session.flush()
                        session.add(UserSession(
                            user_id="test-user", token="test-session",
                            expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
                        ))
                    await check(engine, factory)
                finally:
                    await engine.dispose()
                    async with control.begin() as conn:
                        await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            finally:
                await control.dispose()

        asyncio.run(scenario())

    return run
