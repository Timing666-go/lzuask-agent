import re
from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid5

from langchain_milvus import Milvus
from sqlalchemy import Text, case, cast, delete, func, literal, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.context_budget import budgeted
from app.core.exceptions import AppError
from app.core.redaction import redact_fields
from app.modules.auth.service import lock_active_account
from app.modules.conversation.models import Conversation, ConversationTurn
from app.modules.memory.extraction import skip_profile, value_key
from app.modules.memory.models import UserMemoryJob
from app.modules.memory.retrieval import retrieve_workflow_profile
from app.modules.project.index import recall
from app.modules.project.models import ProjectBookmark, ProjectOpportunity, ProjectParentChunk
from app.modules.project.planner import ProjectPlan
from app.modules.memory.context import MemorySelection
from app.modules.project.schemas import ProjectCard, ProjectKind, ProjectSearchResult

PROJECT_CODE = re.compile(r"(?:项目\s*)?(\d+(?:[.-]\d+)+)")
_PROJECT_KIND_TERMS: dict[str, ProjectKind] = {
    "科技计划": "program_guide",
    "合作框架": "framework_agreement",
    "揭榜挂帅": "enterprise_challenge",
}


def _visible(user_id: str):
    return (
        ProjectOpportunity.published.is_(True),
        or_(ProjectOpportunity.owner_user_id.is_(None), ProjectOpportunity.owner_user_id == user_id),
    )


def _project_match(term: str):
    pattern = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    title = ProjectOpportunity.title.ilike(pattern, escape="\\")
    tags = cast(ProjectOpportunity.tags, Text).ilike(pattern, escape="\\")
    other = or_(ProjectOpportunity.summary.ilike(pattern, escape="\\"),
                ProjectOpportunity.source_title.ilike(pattern, escape="\\"),
                ProjectOpportunity.project_code == term,
                ProjectOpportunity.project_id.in_(select(ProjectParentChunk.project_id).where(
                    ProjectParentChunk.content.ilike(pattern, escape="\\"),
                )),
                ProjectOpportunity.organization.ilike(pattern, escape="\\"))
    return or_(title, tags, other), case((title, 4), (tags, 3), (other, 1), else_=0)


def _card(project: ProjectOpportunity, saved: bool, terms: list[str], *, semantic: bool = False) -> ProjectCard:
    now = datetime.now(timezone.utc)
    status = "cooperation" if project.kind == "framework_agreement" else "review"
    if project.closes_at is not None:
        status = "open" if project.closes_at > now else "closed"
    searchable = " ".join((project.title, project.summary, *project.tags, project.organization,
                           project.source_title, project.source_excerpt)).casefold()
    fields = dict(
        project_id=project.project_id, kind=project.kind, title=project.title, organization=project.organization,
        project_code=project.project_code, project_level=project.project_level, year=project.year,
        guide_status=project.guide_status, page_start=project.page_start, page_end=project.page_end,
        guide_fields=project.guide_fields, semantic_match=semantic,
        summary=project.summary, tags=project.tags, conditions=project.conditions,
        source_title=project.source_title, source_url=project.source_url, source_excerpt=project.source_excerpt,
        source_revision=project.source_revision, published_at=project.published_at, closes_at=project.closes_at,
        status=status, saved=saved, matched_terms=[term for term in terms if term.casefold() in searchable],
    )
    return ProjectCard.model_validate(redact_fields("project", fields))


async def get_project(session: AsyncSession, user_id: str, project_id: str) -> ProjectOpportunity:
    project = await session.scalar(select(ProjectOpportunity).where(
        ProjectOpportunity.project_id == project_id, *_visible(user_id),
    ))
    if project is None:
        raise AppError("PROJECT_NOT_FOUND", "项目资料不存在或无权访问。", 404)
    return project


async def project_detail(session: AsyncSession, user_id: str, project_id: str) -> ProjectCard:
    project = await get_project(session, user_id, project_id)
    saved = await session.get(ProjectBookmark, (user_id, project_id))
    return _card(project, saved is not None, [])


@budgeted("project")
async def search_projects(
    session: AsyncSession, user_id: str, *, query: str, kind: ProjectKind | None, saved_only: bool,
    limit: int, offset: int, plan: ProjectPlan | None = None,
    store: Milvus | None = None,
) -> ProjectSearchResult:
    if query and plan is None and not skip_profile(query):
        # GET 只读。重放搜索计划时重新按当前账号读取有效方向，不从旧会话恢复过期画像。
        snapshot = await session.scalar(select(ConversationTurn.request_snapshot)
            .join(Conversation, Conversation.conversation_id == ConversationTurn.conversation_id)
            .where(Conversation.user_id == user_id, Conversation.module == "project",
                   ConversationTurn.question == query)
            .order_by(ConversationTurn.created_at.desc()).limit(1))
        if snapshot and snapshot.get("project_plan"):
            plan = ProjectPlan.model_validate(snapshot["project_plan"])
    profile = (MemorySelection() if plan and plan.ignore_profile else
               await retrieve_workflow_profile(session, user_id, query, module="project"))
    terms = (plan.terms.copy() if plan else
             list(dict.fromkeys(filter(None, re.split(r"[\s,，、]+", query.strip().lower()))))[:12])
    notice = ""
    if plan and plan.use_topics and not terms:
        terms = [item.value for item in profile.profile if item.field == "research_topic"]
        if not terms:
            notice = "没有可用的研究方向，请直接填写本次研究主题。"
    filters = list(_visible(user_id))
    national_only = plan.national_only if plan else re.match(r"^(?:20\d\d年)?国家级", query)
    if national_only:
        filters.append(ProjectOpportunity.project_level == "国家级")
    if plan and plan.guide_status:
        filters.append(ProjectOpportunity.guide_status == plan.guide_status)
    if plan and plan.lead:
        evidence = ProjectOpportunity.guide_fields["lead_requirement"].astext
        filters.append(evidence.contains(plan.lead + "牵头"))
    if plan and plan.minimum_funding_wan:
        lower = ProjectOpportunity.guide_fields["funding_floor_wan"].as_integer()
        filters.append(lower >= plan.minimum_funding_wan)
    # 有模型计划时尊重空条件；GET 直查或规划失败时才按显式格式兜底。
    years = plan.years if plan else [int(y) for y in re.findall(r"(?<!\d)(20\d{2})(?:\s*年|$)", query)]
    if years:
        filters.append(ProjectOpportunity.year.in_(years))
    if not plan:
        terms = [re.sub(r"20\d{2}\s*年(?:度)?|国家级(?:项目|指南)?", "", term).strip() for term in terms]
        year_terms = {str(year) for year in years}
        terms = [term for term in terms if term and term not in year_terms]
    code = PROJECT_CODE.fullmatch(query.strip())
    if code:
        filters.append(ProjectOpportunity.project_code == code[1])
        terms = []
    saved = select(ProjectBookmark.project_id).where(
        ProjectBookmark.user_id == user_id, ProjectBookmark.project_id == ProjectOpportunity.project_id,
    ).exists()
    if saved_only:
        filters.append(saved)
    if kind or (plan and plan.kind):
        filters.append(ProjectOpportunity.kind == (kind or plan.kind))
    if notice:
        filters.append(literal(False))
    open_only = plan.open_only if plan else query in {"申报中", "可申报", "尚未截止"}
    if open_only:
        terms = [term for term in terms if term not in {"申报中", "可申报", "尚未截止"}]
        filters.append(ProjectOpportunity.closes_at > datetime.now(timezone.utc))
        filters.append(ProjectOpportunity.kind != "framework_agreement")
        filters.append(ProjectOpportunity.guide_status.is_distinct_from("draft"))

    async def match(keys: list[str]):
        score = literal(0)
        matches = []
        for key in keys:
            matched, weight = _project_match(key)
            matches.append(matched)
            score = score + weight
        condition = or_(*matches) if matches else literal(True)
        total = await session.scalar(select(func.count()).select_from(ProjectOpportunity).where(*filters, condition))
        return condition, score, total or 0

    condition, score, total = await match(terms)
    if not total and not notice and terms and plan and plan.terms and plan.alternatives:
        alternatives = list(dict.fromkeys(plan.alternatives))
        expanded, expanded_score, expanded_total = await match(alternatives)
        if expanded_total:
            terms = alternatives
            condition, score, total = expanded, expanded_score, expanded_total
            notice = "已按相关词补查：" + "、".join(terms)
    ranks = {}
    if store is not None and terms and not code:
        allowed = dict((await session.execute(
            select(ProjectParentChunk.parent_id, ProjectOpportunity.project_id)
            .join(ProjectOpportunity, ProjectOpportunity.project_id == ProjectParentChunk.project_id)
            .where(*filters)
        )).all())
        if allowed:
            ranks, semantic, degraded = await recall(store, " ".join(terms)[:400], allowed)
            if degraded:
                notice = (notice + " 部分检索服务不可用，已保留可用结果。").strip()
            if semantic:
                condition = or_(condition, ProjectOpportunity.project_id.in_(semantic))
                total = await session.scalar(select(func.count()).select_from(ProjectOpportunity).where(*filters, condition))
    hybrid_score = case(ranks, value=ProjectOpportunity.project_id, else_=0.0) if ranks else literal(0)
    # 个人偏好只影响同分排序，不能绕过可见范围、截止时间和用户选择的筛选条件。
    profile_score = literal(0)
    for term in dict.fromkeys(value_key(item.value) for item in profile.profile if item.value.strip()):
        _, weight = _project_match(term)
        profile_score = profile_score + weight
    preferences = [item.value for item in profile.profile if item.field == "project_preference"]
    preferred_kinds = [kind for term, kind in _PROJECT_KIND_TERMS.items() if any(term in value for value in preferences)]
    if preferred_kinds:
        profile_score = profile_score + case((ProjectOpportunity.kind.in_(preferred_kinds), 4), else_=0)
    saved_count = await session.scalar(select(func.count()).select_from(ProjectOpportunity).where(*_visible(user_id), saved)) or 0
    rows = (await session.execute(
        select(ProjectOpportunity, saved, score).where(*filters, condition)
        .order_by(score.desc(), hybrid_score.desc(), profile_score.desc(),
                  ProjectOpportunity.published_at.desc().nulls_last(), ProjectOpportunity.project_id)
        .limit(limit).offset(offset),
    )).all()
    items = [_card(row, is_saved, terms, semantic=row.project_id in ranks and not points)
             for row, is_saved, points in rows]
    if national_only and not total and not notice:
        notice = "当前条件下未找到国家级项目。可取消国家级限制后再查。"
    return ProjectSearchResult(items=items, total=total, saved_count=saved_count, notice=notice)


async def record_project_search(
    session: AsyncSession, user_id: str, *, query: str, client_turn_id: str, observed_at: datetime, total: int, plan: ProjectPlan | None = None,
) -> None:
    if skip_profile(query):
        return
    # 接项目没有对话界面。为主动提交的搜索留同一账号下的来源轮次，复用现有的记忆任务和重试。
    await lock_active_account(session, user_id)
    conversation_id = f"conv_{uuid5(NAMESPACE_URL, f'lzuask/project/{user_id}').hex}"
    conv = await session.get(Conversation, conversation_id)
    if conv is None:
        conv = Conversation(conversation_id=conversation_id, user_id=user_id, module="project", title="项目搜索")
        session.add(conv)
        await session.flush()

    turns = select(ConversationTurn).where(ConversationTurn.conversation_id == conversation_id)
    if await session.scalar(turns.where(ConversationTurn.client_turn_id == client_turn_id)) is None:
        index = await session.scalar(select(func.coalesce(func.max(ConversationTurn.turn_index) + 1, 0)).where(
            ConversationTurn.conversation_id == conversation_id,
        ))
        turn = ConversationTurn(
            conversation_id=conversation_id, turn_index=index, client_turn_id=client_turn_id,
            request_snapshot={"project_plan": plan.model_dump(mode="json") if plan else None},
            question=query, status="answered", answer_text=f"找到 {total} 份项目资料。", created_at=observed_at,
        )
        conv.updated_at = datetime.now(timezone.utc)
        session.add(turn)
        await session.flush()
        if not (plan and plan.ignore_profile):
            session.add(UserMemoryJob(turn_id=turn.id))
    await session.commit()


async def set_bookmark(session: AsyncSession, user_id: str, project_id: str, saved: bool) -> None:
    await lock_active_account(session, user_id)
    await get_project(session, user_id, project_id)
    if saved:
        await session.execute(insert(ProjectBookmark).values(user_id=user_id, project_id=project_id).on_conflict_do_nothing())
    else:
        await session.execute(delete(ProjectBookmark).where(
            ProjectBookmark.user_id == user_id, ProjectBookmark.project_id == project_id,
        ))
    await session.commit()
