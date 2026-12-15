"""按兰州大学机构、作者姓名与研究主题查证 OpenAlex 论文。"""

import re
from typing import Any

import httpx

from app.core.config import settings

OPENALEX_BASE_URL = "https://api.openalex.org"
# 兰州大学 OpenAlex 机构唯一 ID（区别于兰州理工大学 I22716506）
LZU_INSTITUTION_ID = "I76214153"


def _name_tokens(name: str) -> list[str]:
    return re.findall(r"[a-z]+", name.casefold())


def _short_id(openalex_url_or_id: str) -> str:
    return openalex_url_or_id.rstrip("/").split("/")[-1]


def _score_author_candidate(
    author: dict[str, Any],
    romanized_forms: set[str],
    research_hints: list[str],
    official_name: str | None,
) -> float | None:
    all_names = [author.get("display_name") or ""] + list(
        author.get("display_name_alternatives") or []
    )
    native_match = official_name and any("".join(name.split()) == official_name for name in all_names)
    romanized_match = any("".join(_name_tokens(name)) in romanized_forms for name in all_names)
    if not (native_match or romanized_match):
        return None
    score = 100.0 if native_match else 0.0

    if research_hints:
        topic_text = " ".join(
            [
                (t.get("display_name") or "")
                + " "
                + ((t.get("subfield") or {}).get("display_name") or "")
                + " "
                + ((t.get("field") or {}).get("display_name") or "")
                for t in (author.get("topics") or [])[:10]
            ]
        ).lower()
        for hint in research_hints:
            if re.search(rf"(?<!\w){re.escape(hint)}(?!\w)", topic_text):
                score += 18.0

    return score


async def search_lzu_author_and_papers(
    author_name_en: str,
    research_hints: list[str] | None = None,
    sort_by: str = "latest",
    year_from: int | None = None,
    limit: int = 8,
    *,
    official_name: str | None = None,
) -> dict[str, Any]:
    """在 OpenAlex 中按“兰州大学 + 作者英文拼音”检索作者并拉取其发表论文列表"""
    name_clean = " ".join(author_name_en.strip().split())
    if not name_clean:
        return {"found": False, "error": "缺少教师英文拼音姓名。"}

    query_tokens = _name_tokens(name_clean)
    romanized_forms = {"".join(query_tokens), "".join(reversed(query_tokens))} - {""}
    official_name = "".join(official_name.split()) if official_name else None
    hints = list(dict.fromkeys(
        " ".join(h.casefold().split()) for h in (research_hints or []) if 2 <= len(h.strip()) <= 100
    ))[:3]
    limit = max(1, min(limit, 15))

    headers = {"User-Agent": "LzuResearchAgent/1.0"}
    api_key = settings.openalex.api_key.get_secret_value().strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    async with httpx.AsyncClient(
        base_url=OPENALEX_BASE_URL,
        timeout=15.0,
        headers=headers,
    ) as client:
        # 1. 在兰州大学范围内检索作者
        async def _query_authors(q_name: str) -> list[dict[str, Any]]:
            resp = await client.get(
                "/authors",
                params={
                    "search": q_name,
                    "filter": f"affiliations.institution.id:{LZU_INSTITUTION_ID}",
                    "per-page": 10,
                },
            )
            resp.raise_for_status()
            return resp.json().get("results") or []

        candidates = await _query_authors(name_clean)
        if official_name and official_name != name_clean:
            candidates += await _query_authors(official_name)

        if not candidates:
            return {
                "found": False,
                "query_name": name_clean,
                "message": f"在 OpenAlex 兰州大学（{LZU_INSTITUTION_ID}）机构下未找到作者 {name_clean} 的记录。",
            }

        distinct = {candidate["id"]: candidate for candidate in candidates if candidate.get("id")}
        scored = [
            (score, candidate) for candidate in distinct.values()
            if (score := _score_author_candidate(candidate, romanized_forms, hints, official_name)) is not None
        ]
        scored.sort(key=lambda item: item[0], reverse=True)

        if not scored:
            return {
                "found": False,
                "query_name": name_clean,
                "message": f"未在兰州大学匹配到姓名高度一致的作者 {name_clean}。",
            }
        best_score, best_author = scored[0]
        if len(scored) > 1 and best_score == scored[1][0]:
            return {"found": False, "message": f"OpenAlex 有多位同名作者，暂时无法确认 {official_name or name_clean} 的论文归属。"}

        author_short_id = _short_id(best_author["id"])

        # 2. 拉取该作者发表的论文列表
        works_filter = f"authorships.author.id:{author_short_id}"
        if year_from and 1980 <= year_from <= 2030:
            works_filter += f",from_publication_date:{year_from}-01-01"

        sort_param = (
            "cited_by_count:desc" if sort_by == "cited" else "publication_date:desc"
        )
        works_resp = await client.get(
            "/works",
            params={
                "filter": works_filter,
                "sort": sort_param,
                "per-page": limit,
                "select": "id,doi,title,publication_year,publication_date,cited_by_count,primary_location,open_access,topics,authorships",
            },
        )
        works_resp.raise_for_status()
        raw_works = works_resp.json().get("results") or []

        papers: list[dict[str, Any]] = []
        for w in raw_works:
            source = (w.get("primary_location") or {}).get("source") or {}
            venue = source.get("display_name") or "未注明期刊/会议"
            doi = w.get("doi") or w.get("id") or ""
            oa_url = (w.get("open_access") or {}).get("oa_url") or ""
            topics = [
                t.get("display_name")
                for t in (w.get("topics") or [])[:3]
                if t.get("display_name")
            ]
            authors = [
                (a.get("author") or {}).get("display_name")
                for a in (w.get("authorships") or [])[:5]
                if (a.get("author") or {}).get("display_name")
            ]
            papers.append(
                {
                    "title": w.get("title") or "无标题",
                    "year": w.get("publication_year"),
                    "date": w.get("publication_date") or "",
                    "venue": venue,
                    "cited_by_count": int(w.get("cited_by_count") or 0),
                    "doi_url": doi,
                    "oa_url": oa_url,
                    "topics": topics,
                    "authors": authors,
                }
            )

        return {
            "found": True,
            "author": {
                "display_name": best_author.get("display_name"),
                "openalex_id": author_short_id,
                "orcid": best_author.get("orcid") or "",
                "works_count": int(best_author.get("works_count") or 0),
                "cited_by_count": int(best_author.get("cited_by_count") or 0),
                "h_index": (best_author.get("summary_stats") or {}).get("h_index"),
                "top_topics": [
                    t.get("display_name")
                    for t in (best_author.get("topics") or [])[:5]
                    if t.get("display_name")
                ],
            },
            "sort_by": sort_by,
            "papers": papers,
        }
