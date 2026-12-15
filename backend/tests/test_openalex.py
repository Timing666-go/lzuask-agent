import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr

from app.core.exceptions import AppError
from app.infra import openalex
from app.infra.faculty_db import faculty_repo
from app.modules.ask.agent import tools
from app.modules.ask.agent.schemas import LzuAgentContext
from app.modules.teacher.scope import TeacherScope, resolve_college


def test_named_teacher_lookup_stays_within_sqlite_college_and_paper_scope(monkeypatch):
    async def check():
        ai_college = resolve_college("AI学院")
        info_college = resolve_college("信息学院")
        ai_record, = faculty_repo.search_teachers(college=ai_college, name="兰剑", exact_name=True)
        info_record, = faculty_repo.search_teachers(college=info_college, name="兰剑", exact_name=True)
        assert ai_record["teacher_id"] != info_record["teacher_id"]

        scope = TeacherScope().narrow("AI学院")
        retriever = SimpleNamespace(retrieve_teachers=AsyncMock(return_value=SimpleNamespace(chunks=[], incomplete=False)))
        context = LzuAgentContext(user_id="u", conversation_id="", teacher_scope=scope, retriever=retriever)
        runtime = SimpleNamespace(context=context)
        rows = await tools.search_teachers_sql.coroutine(runtime, name="兰剑")
        assert ai_record["teacher_id"] in rows and info_record["teacher_id"] not in rows
        with pytest.raises(ValueError, match="超出用户指定范围"):
            await tools.search_teachers_sql.coroutine(runtime, college="信院", name="兰剑")
        await tools.retrieve_teacher_kb.coroutine(["机器学习"], runtime)
        assert retriever.retrieve_teachers.await_args.kwargs["college"] == ai_college

        papers = AsyncMock(return_value={"found": False, "message": "测试样本尚无可核对的论文。"})
        monkeypatch.setattr(tools, "search_lzu_author_and_papers", papers)
        assert "符合本轮范围" in await tools.search_teacher_papers.coroutine(info_record["teacher_id"], runtime)
        papers.assert_not_called()
        await tools.search_teacher_papers.coroutine(ai_record["teacher_id"], runtime)
        assert papers.await_args.kwargs["official_name"] == "兰剑"
        assert papers.await_args.kwargs["author_name_en"] == "jian lan"

        # A name resolved by the router narrows the lookup beyond the college itself.
        context.resolved_teacher_ids = ("different-resolved-teacher",)
        assert "符合本轮范围" in await tools.search_teacher_papers.coroutine(ai_record["teacher_id"], runtime)
        assert papers.await_count == 1

    asyncio.run(check())


@pytest.mark.parametrize("hints, expected_id", [
    ([], None),
    (["computer vision", "COMPUTER VISION"], "A11"),
])
def test_openalex_tied_names_require_evidence_before_fetching_works(monkeypatch, hints, expected_id):
    http_calls = []
    authors = [
        {"id": "https://openalex.org/A11", "display_name": "Lan Jian",
         "display_name_alternatives": ["兰剑"], "topics": [{"display_name": "Computer Vision"}]},
        {"id": "https://openalex.org/A12", "display_name": "Jian Lan",
         "display_name_alternatives": ["兰剑"], "topics": [{"display_name": "Economics"}]},
        {"id": "https://openalex.org/A13", "display_name": "Jianwei Lan",
         "topics": [{"display_name": "Computer Vision"}]},
    ]

    def respond(request):
        http_calls.append(request)
        assert request.headers["Authorization"] == "Bearer fixture-key"
        assert "api_key" not in request.url.params
        if request.url.path == "/authors":
            assert request.url.params["filter"] == "affiliations.institution.id:I76214153"
            return httpx.Response(200, json={"results": authors})
        assert request.url.path == "/works"
        assert request.url.params["filter"] == "authorships.author.id:A11,from_publication_date:2022-01-01"
        assert request.url.params["sort"] == "cited_by_count:desc"
        return httpx.Response(200, json={"results": [{"title": "Fixture paper", "doi": "https://doi.org/10.0/test"}]})

    monkeypatch.setattr(openalex.settings.openalex, "api_key", SecretStr("fixture-key"))
    monkeypatch.setattr(openalex, "httpx", SimpleNamespace(
        AsyncClient=lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(respond), **kw),
    ))
    result = asyncio.run(openalex.search_lzu_author_and_papers(
        "jian lan", official_name="兰剑", research_hints=hints, year_from=2022, sort_by="cited",
    ))
    assert [call.url.params.get("search") for call in http_calls[:2]] == ["jian lan", "兰剑"]
    if expected_id is None:
        assert not result["found"] and "无法确认" in result["message"]
        assert len(http_calls) == 2
    else:
        assert result["found"] and result["author"]["openalex_id"] == expected_id
        assert result["papers"][0]["doi_url"] == "https://doi.org/10.0/test"
        assert len(http_calls) == 3


@pytest.mark.parametrize("status, code", [(429, "OPENALEX_RATE_LIMITED"), (403, "OPENALEX_AUTH_FAILED")])
def test_paper_upstream_failure_is_distinct_from_author_not_found(monkeypatch, status, code):
    async def check():
        monkeypatch.setattr(tools.faculty_repo, "get_teacher", lambda _: {
            "name": "任明", "college": "示例学院", "teacher_id": "selected",
        })
        request = httpx.Request("GET", "https://api.openalex.org/authors")
        failure = httpx.HTTPStatusError("fixture failure", request=request, response=httpx.Response(status, request=request))
        monkeypatch.setattr(tools, "search_lzu_author_and_papers", AsyncMock(side_effect=failure))
        context = LzuAgentContext(user_id="u", conversation_id="", retriever=SimpleNamespace())
        with pytest.raises(AppError) as result:
            await tools.search_teacher_papers.coroutine("selected", SimpleNamespace(context=context))
        assert result.value.code == code

    asyncio.run(check())
