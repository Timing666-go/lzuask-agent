"""增量导入校内指南。仅发布成功完成解析、校验和建索引的整份文件。"""
import argparse
import asyncio
import hashlib
import re
from pathlib import Path

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.infra.database import AsyncSessionFactory, close_database, engine
from app.infra.schema import ensure_schema
from app.modules.project.enrichment import enrich
from app.modules.project.guides import GUIDE_ROOT, Guide, Topic, compact, parse_guide, split_guide
from app.modules.project.index import index_chunks
from app.modules.project.models import ProjectDocument, ProjectOpportunity, ProjectParentChunk
from app.rag.runtime import open_vector_store


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def project_row(source: Path, document_id: str, guide: Guide, topic: Topic) -> dict:
    key = digest(f"{source.stem}/{guide.year}/{guide.status}/{topic.code}")
    project_id = "guide-" + key[:32]
    body = compact(topic.content)
    parts = re.split(r"考核指标:|预期标志性成果:", body, maxsplit=1)
    research = re.split("研究内容:|拟解决的关键问题:|项目说明:", parts[0])[-1]
    if compact(topic.title) in research[:90]:
        research = research.split(compact(topic.title), 1)[1].lstrip("。")
    metrics = re.split(r"关键词:|实施期限:", parts[1])[0] if len(parts) == 2 else ""
    fields = {"research_content": research, "assessment_metrics": metrics}
    for condition in topic.conditions:
        if condition.startswith(("实施期限", "项目执行期")):
            fields["duration"] = condition
        if condition.startswith(("经费比例", "财政资金")):
            fields["funding"] = condition
            amount = re.search(r"单项资助额度:(\d+)万?[-–至](\d+)万元", condition)
            if amount:
                fields["funding_floor_wan"] = int(amount[1])
                fields["funding_ceiling_wan"] = int(amount[2])
        if "牵头" in condition:
            fields["lead_requirement"] = next(s for s in condition.split("。") if "牵头" in s)
    conditions = topic.conditions.copy()
    if guide.status == "draft":
        conditions.insert(0, "征求意见稿，仅作研究方向参考，申报以正式通知为准。")
    if not conditions:
        conditions.append("申报窗口和资格请核对正式通知。")
    summary = research[:145] + ("…" if len(research) > 145 else "")
    return dict(
        project_id=project_id, document_id=document_id, kind="program_guide",
        year=guide.year, project_level=guide.level, guide_status=guide.status,
        project_code=topic.code, title=topic.title, organization=guide.organization,
        summary=summary, tags=topic.tags, conditions=conditions, guide_fields=fields,
        page_start=topic.start, page_end=topic.end,
        source_title=f"{source.stem} · {topic.code} · PDF 第 {topic.start}–{topic.end} 页",
        source_url=f"/api/v1/projects/{project_id}/source?revision={document_id}#page={topic.start}",
        source_excerpt=topic.content[:360], published=True,
    )


async def ingest(source: Path, store, model: str, reindex: bool) -> None:
    raw = source.read_bytes()
    document_id = hashlib.sha256(raw).hexdigest()
    folder = GUIDE_ROOT / document_id
    folder.mkdir(parents=True, exist_ok=True)
    archived = folder / ("original" + source.suffix.lower())
    if not archived.exists() or archived.read_bytes() != raw:
        archived.write_bytes(raw)
    async with AsyncSessionFactory() as session:
        previous = await session.get(ProjectDocument, document_id)
        if previous and not reindex:
            print(f"跳过已导入文件 {source.name}")
            return
        if previous and previous.filename != source.name:
            raise ValueError("重建索引时请使用原始文件名")
    pages, parser = parse_guide(archived, folder)
    guide = split_guide(source, pages)
    (folder / "guide.md").write_text(
        "\n\n".join(f"## 第 {i} 页\n\n{page}" for i, page in enumerate(pages, 1)), encoding="utf-8",
    )
    await enrich(guide.topics, folder, model)
    rows = [project_row(source, document_id, guide, t) for t in guide.topics]
    parents = [ProjectParentChunk(
        parent_id=digest(document_id + row["project_id"] + topic.content),
        project_id=row["project_id"], content=topic.content,
    ) for row, topic in zip(rows, guide.topics)]
    titles = {r["project_id"]: r["title"] for r in rows}
    async with AsyncSessionFactory.begin() as session:
        await session.execute(text("SELECT pg_advisory_xact_lock(37017050)"))
        if not reindex and await session.get(ProjectDocument, document_id):
            return
        previous_ids = select(ProjectDocument.document_id).where(
            ProjectDocument.filename == source.name, ProjectDocument.document_id != document_id,
        )
        existing = await session.scalar(select(ProjectOpportunity.project_id).where(
            ProjectOpportunity.document_id.in_(previous_ids), ProjectOpportunity.published,
        ))
        if previous and existing:
            raise ValueError("已有较新同名版本，拒绝用旧版本覆盖")
        await session.execute(insert(ProjectDocument).values(
            document_id=document_id, filename=source.name, status=guide.status,
            page_count=len(pages), parser=parser,
        ).on_conflict_do_nothing())
        if rows:
            await session.execute(update(ProjectOpportunity).where(
                ProjectOpportunity.document_id.in_(previous_ids), ProjectOpportunity.project_id.not_in(titles),
            ).values(published=False))
            stmt = insert(ProjectOpportunity).values(rows)
            updates = {k: stmt.excluded[k] for k in rows[0] if k != "project_id"}
            updates["source_revision"] = ProjectOpportunity.source_revision + 1
            await session.execute(stmt.on_conflict_do_update(
                index_elements=["project_id"], set_=updates,
                where=(ProjectOpportunity.document_id.is_distinct_from(stmt.excluded.document_id)
                       | ProjectOpportunity.guide_fields.is_distinct_from(stmt.excluded.guide_fields)),
            ))
            chunks = insert(ProjectParentChunk).values([
                dict(parent_id=p.parent_id, project_id=p.project_id, content=p.content) for p in parents
            ])
            await session.execute(chunks.on_conflict_do_update(index_elements=["project_id"], set_={
                "parent_id": chunks.excluded.parent_id, "content": chunks.excluded.content,
            }))
        # 未提交的版本不在 SQL 白名单中，写入中断时可用相同的子块主键重试。
        count = await index_chunks(store, parents, titles)
    print(f"{source.name} {parser} {guide.status} 方向 {len(rows)} 子块 {count}", flush=True)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--model", default="lzu-guide-qwen:1.5b", help="本地 Ollama 模型")
    parser.add_argument("--reindex", action="store_true", help="重建已导入指南的向量")
    args = parser.parse_args()
    paths = sorted(p for p in args.folder.iterdir() if p.is_file() and
                   p.suffix.lower() in {".pdf", ".docx"} and not p.name.startswith("~$"))
    if not paths:
        parser.error("目录下没有 PDF 或 DOCX")
    rag = settings.rag
    if rag.project_collection in {rag.teacher_collection, rag.attachment_collection, rag.memory_collection}:
        parser.error("项目索引必须使用独立集合")
    try:
        await ensure_schema(engine)
        async with open_vector_store(rag.project_collection, auto_id=False) as store:
            for source in paths:
                await ingest(source, store, args.model, args.reindex)
    finally:
        await close_database()


if __name__ == "__main__":
    asyncio.run(main())
