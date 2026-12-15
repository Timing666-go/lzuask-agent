import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.modules.project.guides import read_pages, split_guide
from app.modules.project.index import recall
from app.modules.project.models import ProjectOpportunity, ProjectParentChunk
from app.modules.project.planner import ProjectPlan
from app.modules.project.service import search_projects


def test_guide_keeps_pages_and_excludes_contents_and_next_topic():
    def block(kind, content):
        return {"type": kind, "content": [{"type": "text", "content": content}]}

    pages = read_pages({"pages": [
        {"page_idx": 0, "blocks": [block("doc_title", "国家科技重大专项2027年度项目指南"),
                                    block("index", "项目1-1：测试目录")]},
        {"page_idx": 1, "blocks": [block("text", "项目1-1：网络智能体\n研究内容：" + "网络状态感知" * 10)]},
        {"page_idx": 2, "blocks": [block("text", "申报方式：公开竞争。项目1-2：边缘计算\n" + "算力调度" * 20)]},
    ]})
    guide = split_guide(Path("公开竞争.pdf"), pages)
    assert guide.level == "国家级" and guide.year == 2027
    first, second = guide.topics
    assert (first.start, first.end, second.start) == (2, 3, 3)
    assert first.conditions == ["申报方式:公开竞争。"]
    assert "边缘计算" not in first.content
    with pytest.raises(ValueError, match="编号跳跃"):
        split_guide(Path("公开竞争.pdf"), [page.replace("1-2", "1-3") for page in pages])


def test_notice_is_archived_without_inventing_opportunities():
    doc = split_guide(Path("2026年征求意见的通知.docx"), ["2026年征求意见的通知\n附件:指南建议"])
    assert doc.status == "notice" and not doc.topics


def test_hybrid_uses_allowed_parents_and_counts_one_vote_per_direction():
    async def embed(_query):
        return [0.1]

    async def search(name, **kwargs):
        assert 'private' not in kwargs["filter"]
        keys = ["a", "a", "b", "private"] if kwargs["anns_field"] == "dense" else ["b", "private"]
        return [[{"entity": {"parent_id": key}, "distance": 0.8} for key in keys]]

    store = SimpleNamespace(collection_name="test", aclient=SimpleNamespace(search=search),
                            embedding_func=SimpleNamespace(aembed_query=embed))
    ranks, semantic, degraded = asyncio.run(recall(store, "测试", {"a": "A", "b": "B"}))
    assert not degraded and semantic == {"A", "B"}
    assert ranks["B"] > ranks["A"] == 1 / 61


def test_guide_visibility_filters_precede_vector_search(run_postgres):
    async def check(_engine, factory):
        async with factory.begin() as session:
            for key in ("guide", "draft", "hidden"):
                session.add(ProjectOpportunity(
                    project_id=key, kind="program_guide", title="测试方向", organization="测试单位",
                    summary="测试", tags=[], conditions=[], source_title="测试指南", source_url="",
                    source_excerpt="原文", published=key != "hidden", year=2027, project_level="国家级",
                    guide_status=key, guide_fields={"funding_floor_wan": 50},
                ))
                await session.flush()
                session.add(ProjectParentChunk(parent_id=key, project_id=key, content="原文"))
            await session.flush()

            async def embed(_query):
                return [1.0]

            filters = []

            async def search(name, **kwargs):
                filters.append(kwargs["filter"])
                return [[{"entity": {"parent_id": "guide"}, "distance": 0.4}]]

            store = SimpleNamespace(aclient=SimpleNamespace(search=search), collection_name="test",
                                    embedding_func=SimpleNamespace(aembed_query=embed))
            result = await search_projects(
                session, "test-user", query="2027年机器人", kind=None, saved_only=False, offset=0, limit=20,
                plan=ProjectPlan(terms=["机器人"], national_only=True, guide_status="guide", minimum_funding_wan=50),
                store=store,
            )
            assert filters == ['parent_id in ["guide"]'] * 2
            assert result.total == 1 and result.items[0].semantic_match
            assert result.items[0].project_id == "guide"

    run_postgres(check)
