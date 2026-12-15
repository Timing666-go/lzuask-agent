from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import main


@pytest.mark.parametrize(("exists", "rows", "expected"), [(False, 0, 503), (True, 0, 503), (True, 2, 200)])
def test_readiness_requires_populated_teacher_index(run_postgres, monkeypatch, exists, rows, expected):
    async def check(engine, _factory):
        monkeypatch.setattr(main, "engine", engine)
        client = SimpleNamespace(has_collection=AsyncMock(return_value=exists),
                                 get_collection_stats=AsyncMock(return_value={"row_count": rows}))
        store = SimpleNamespace(aclient=client)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(rag=SimpleNamespace(teacher_store=store))))
        response = SimpleNamespace(raise_for_status=lambda: None)
        monkeypatch.setattr(main.httpx.AsyncClient, "get", AsyncMock(return_value=response))
        assert (await main.readyz(request)).status_code == expected
    run_postgres(check)
