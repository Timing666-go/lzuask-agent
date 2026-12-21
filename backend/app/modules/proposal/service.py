import asyncio
from datetime import datetime, timezone
from uuid import uuid4

from anyio import CancelScope
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import AppError
from app.core.redaction import redact_fields
from app.core.logging import get_logger
from app.core.streaming import EmitEvent
from app.modules.attachment.service import AttachmentService
from app.modules.auth.service import lock_active_account
from app.modules.conversation.recovery import execution_steps
from app.modules.conversation.models import ConversationTurn
from app.modules.conversation.service import ConversationService
from app.modules.memory.context import MemorySelection
from app.modules.memory.extraction import skip_profile
from app.modules.memory.retrieval import retrieve_workflow_profile
from app.modules.project.service import get_project
from app.modules.proposal.generator import ProposalGenerator, ProposalMaterial, check_evidence, project_evidence
from app.modules.proposal.models import PendingOutline, ProposalRevision
from app.modules.proposal.schemas import SECTION_TITLES, GenerateProposalRequest, Outline, OutlineEdit, OutlineItem, PlanRequest, ProposalContent, ProposalInput, SaveProposalRequest

logger = get_logger(__name__)


async def _current_revision(session: AsyncSession, conversation_id: str) -> int:
    return await session.scalar(select(func.coalesce(func.max(ProposalRevision.revision), 0)).where(
        ProposalRevision.conversation_id == conversation_id, ProposalRevision.became_current.is_(True),
    )) or 0


async def _next_revision(session: AsyncSession, conversation_id: str) -> int:
    return (await session.scalar(select(func.coalesce(func.max(ProposalRevision.revision), 0)).where(
        ProposalRevision.conversation_id == conversation_id,
    )) or 0) + 1


async def read_proposal(session: AsyncSession, user_id: str, conversation_id: str, revision: int | None = None) -> dict:
    await ConversationService(session).get_owned(user_id, conversation_id, module="proposal")
    versions = (await session.execute(select(
        ProposalRevision.revision, ProposalRevision.base_revision, ProposalRevision.kind,
        ProposalRevision.became_current, ProposalRevision.created_at,
    ).where(ProposalRevision.conversation_id == conversation_id).order_by(ProposalRevision.revision.desc()))).all()
    current = next((item.revision for item in versions if item.became_current), 0)
    selected = revision if revision is not None else current
    row = await session.get(ProposalRevision, (conversation_id, selected)) if selected else None
    if revision is not None and row is None:
        raise AppError("PROPOSAL_VERSION_NOT_FOUND", "这版文稿不存在。", 404)
    outline = _outline_data(await session.get(PendingOutline, conversation_id)) if revision is None else None
    if outline:
        # 页面刷新也能沿用该版大纲上一次生成的幂等键，不恢复其他版本的中间稿。
        resume_id = await session.scalar(select(ConversationTurn.client_turn_id).where(
            ConversationTurn.conversation_id == conversation_id,
            ConversationTurn.status.in_(("failed", "pending")),
            ConversationTurn.request_snapshot["outline_token"].astext == outline["outline_token"],
            ConversationTurn.request_snapshot["confirmed_outline"]["sections"] == outline["sections"],
        ).order_by(ConversationTurn.updated_at.desc()).limit(1))
        if resume_id:
            outline["resume_client_turn_id"] = resume_id
    content = row.content if row else {}
    if row and row.kind == "generated":
        content = redact_fields("proposal", content)
    return {
        "conversation_id": conversation_id,
        "current_revision": current,
        "outline": outline,
        "versions": [dict(item._mapping) for item in versions],
        "draft": {
            "revision": row.revision, "inputs": row.inputs, "sources": redact_fields("proposal", row.sources),
            "attachments": row.attachments, **content,
            "sections": [{**part, "heading": part.get("heading") or SECTION_TITLES.get(part["section_id"], part["section_id"])}
                         for part in content["sections"]],
        } if row else None,
    }


async def save_proposal(session: AsyncSession, user_id: str, conversation_id: str, body: SaveProposalRequest) -> dict:
    await lock_active_account(session, user_id)
    conversations = ConversationService(session)
    conv = await conversations.get_owned(user_id, conversation_id, module="proposal", for_update=True)
    if await _current_revision(session, conversation_id) != body.base_revision:
        raise AppError("PROPOSAL_REVISION_CHANGED", "文稿已有更新，请回看最新版本后再保存。", 409)
    base = await session.get(ProposalRevision, (conversation_id, body.base_revision))
    if base is None:
        raise AppError("PROPOSAL_NOT_FOUND", "尚无可编辑的文稿。", 409)
    if [p.section_id for p in body.sections] != [p["section_id"] for p in base.content["sections"]]:
        raise AppError("OUTLINE_CHANGED", "编辑正文不能修改确认过的章节结构。", 409)
    for part, old in zip(body.sections, base.content["sections"], strict=True):
        part.heading = old.get("heading") or SECTION_TITLES.get(part.section_id, part.section_id)
    content = ProposalContent(title=body.title, sections=body.sections)
    check_evidence(content, {item["evidence_id"] for item in base.sources})
    revision = await _next_revision(session, conversation_id)
    session.add(ProposalRevision(
        conversation_id=conversation_id, revision=revision, base_revision=body.base_revision,
        kind="edited", became_current=True, content=content.model_dump(mode="json"),
        inputs=base.inputs, sources=base.sources, attachments=base.attachments,
    ))
    conv.updated_at = datetime.now(timezone.utc)
    await session.commit()
    return await read_proposal(session, user_id, conversation_id, revision)


def _outline_data(row):
    if row is None:
        return None
    return {"outline_token": row.token, "base_revision": row.base_revision, "inputs": row.inputs,
            "sections": row.sections, "attachments": row.attachments}


async def _sources(session, user_id, conversation_id, body):
    project = None
    authored_brief = body.brief
    if body.project_id:
        row = await get_project(session, user_id, body.project_id)
        if row.source_revision != body.project_revision:
            raise AppError("PROJECT_UPDATED", "项目资料已有更新，请重新选择项目。", 409)
        project = project_evidence(row)
        # 从带入的文稿开场中移除系统填入的项目标题，执行后台抽取时只取作者填写的文字。
        authored_brief = authored_brief.removeprefix(f"围绕「{row.title}」起草一份科研合作对接方案。").strip()

    documents = await AttachmentService(session).resolve_attachments(
        user_id, body.attachment_ids, conversation_id=conversation_id,
    )
    materials = [ProposalMaterial(
        item.attachment_id, item.filename, item.index_key or item.attachment_id, item.full_text or "",
    ) for item in documents]
    attachment_refs = [{"attachment_id": item.attachment_id, "filename": item.filename} for item in documents]
    profile_input = "\n".join(part for part in (authored_brief, body.writing_requirements) if part)
    ignore_profile = skip_profile(authored_brief) or skip_profile(body.writing_requirements)
    profile = MemorySelection() if ignore_profile else await retrieve_workflow_profile(session, user_id, profile_input, module="proposal")
    return project, materials, attachment_refs, profile_input, ignore_profile, profile


async def prepare_outline(session, user_id, conversation_id, body: PlanRequest, generator):
    conversations = ConversationService(session)
    await conversations.get_owned(user_id, conversation_id, module="proposal")
    project, materials, refs, _, _, profile = await _sources(session, user_id, conversation_id, body)
    inputs = ProposalInput.model_validate(body.model_dump(include=set(ProposalInput.model_fields)))
    await session.rollback()
    if body.requested_titles:
        outline = Outline(sections=[OutlineItem(title=t) for t in body.requested_titles])
    else:
        outline = await generator.plan(user_id, inputs, project, materials, profile=profile)
        outline = Outline.model_validate(redact_fields("proposal", outline.model_dump()))

    conv = await conversations.get_owned(user_id, conversation_id, module="proposal", for_update=True)
    row = await session.get(PendingOutline, conversation_id)
    if (row.token if row else None) != (str(body.previous_token) if body.previous_token else None):
        raise AppError("OUTLINE_CHANGED", "大纲已在另一窗口更新，请从历史重新打开。", 409)
    if await _current_revision(session, conversation_id) != body.base_revision:
        raise AppError("PROPOSAL_REVISION_CHANGED", "文稿版本已变更，请重新打开。", 409)
    if row is None:
        row = PendingOutline(conversation_id=conversation_id)
        session.add(row)
    row.token, row.base_revision = str(uuid4()), body.base_revision
    row.inputs, row.sections, row.attachments = inputs.model_dump(mode="json"), outline.model_dump()["sections"], refs
    conv.updated_at = datetime.now(timezone.utc)
    if not conv.title:
        conv.title = inputs.brief[:80]
    result = _outline_data(row)
    await session.commit()
    return result


async def save_outline(session, user_id, conversation_id, body: OutlineEdit):
    await ConversationService(session).get_owned(user_id, conversation_id, module="proposal", for_update=True)
    row = await session.get(PendingOutline, conversation_id)
    if not row or row.token != str(body.outline_token):
        raise AppError("OUTLINE_CHANGED", "大纲版本已变化，请从历史重新打开。", 409)
    row.sections = [x.model_dump() for x in body.sections]
    row.token = str(uuid4())
    result = _outline_data(row)
    await session.commit()
    return result


async def generate_proposal(
    session: AsyncSession, user_id: str, conversation_id: str,
    body: GenerateProposalRequest, generator: ProposalGenerator, *, emit: EmitEvent | None = None,
) -> dict:
    conversations = ConversationService(session)
    client_turn_id = str(body.client_turn_id)
    conv, prior = await conversations.lock_turn(
        user_id, conversation_id, client_turn_id=client_turn_id, turn_id=None, turn_index=None, module="proposal",
    )
    if prior is not None and prior.workflow_result:
        return await read_proposal(session, user_id, conversation_id, prior.workflow_result["revision"])

    row = await session.get(PendingOutline, conversation_id)
    if not row or row.token != str(body.outline_token):
        raise AppError("OUTLINE_CHANGED", "请先打开并确认最新的大纲。", 409)
    inputs = ProposalInput.model_validate(row.inputs)
    base_revision = row.base_revision
    if await _current_revision(session, conversation_id) != base_revision:
        raise AppError("PROPOSAL_REVISION_CHANGED", "文稿已有更新，请重新拟定大纲。", 409)
    token = row.token
    outline = Outline(sections=body.sections)
    row.sections = outline.model_dump()["sections"]
    input_snapshot = inputs.model_dump(mode="json")
    project, materials, attachment_refs, profile_input, ignore_profile, profile = await _sources(
        session, user_id, conversation_id, inputs,
    )
    turn = await conversations.start_turn(
        conv, prior, client_turn_id=client_turn_id, insertion_index=None, question=inputs.brief,
        college=inputs.college[:120], image_urls=[], attachments=attachment_refs,
        snapshot={"confirmed_outline": outline.model_dump(), "outline_token": token,
                  "workflow_input": input_snapshot, "base_revision": base_revision, "profile_input": profile_input},
    )
    assert turn.attempt_id is not None
    attempt = (conversation_id, turn.id, turn.attempt_id)

    async def settle_failed(message: str) -> None:
        with CancelScope(shield=True):
            try:
                await session.rollback()
                await conversations.finish_turn(*attempt, status="failed", error=message)
            except Exception:
                logger.exception("proposal_turn_finish_failed", conversation_id=conversation_id)

    try:
        # start_turn 已提交事务。取证和模型生成期间，数据库连接可供其他请求使用。
        async with asyncio.timeout(settings.app.ask_timeout_seconds), execution_steps(
            session, attempt, "proposal", token, base_revision, input_snapshot, outline, project,
            [(m.attachment_id, m.index_key) for m in materials], profile.references,
        ):
            content, evidence = await generator.generate(
                user_id, inputs, project, materials, outline=outline, profile=profile, **({"emit": emit} if emit else {}),
            )
        expected = [(f"s{i}", part.title) for i, part in enumerate(outline.sections, 1)]
        if [(part.section_id, part.heading) for part in content.sections] != expected:
            raise AppError("OUTLINE_MISMATCH", "文稿结构与确认的大纲不一致，本次结果未保存。", 502)
        check_evidence(content, {item.evidence_id for item in evidence})
        draft = redact_fields("proposal", content.model_dump(mode="json"))
        sources = redact_fields("proposal", [item.model_dump(mode="json") for item in evidence])
        await conversations.get_owned(user_id, conversation_id, module="proposal", for_update=True)
        current = await _current_revision(session, conversation_id)
        revision = await _next_revision(session, conversation_id)
        session.add(ProposalRevision(
            conversation_id=conversation_id, revision=revision, base_revision=base_revision,
            kind="generated", became_current=current == base_revision,
            content=draft, inputs=input_snapshot, sources=sources, attachments=attachment_refs,
        ))
        pending = await session.get(PendingOutline, conversation_id, populate_existing=True)
        if pending and pending.token == token:
            await session.delete(pending)
        # 文稿版本和受 attempt_id 保护的轮次结果在同一事务提交。
        saved = await conversations.finish_turn(*attempt, status="answered", answer_text=draft["title"],
                                               workflow_result={"revision": revision},
                                               learn_user_memory=bool(profile_input) and not ignore_profile)
        if not saved:
            raise AppError("TURN_EXPIRED", "本次生成已结束，请重新提交。", 409)
    except TimeoutError as exc:
        message = "方案生成超时，请缩短需求或减少参考材料后重试。"
        await settle_failed(message)
        raise AppError("PROPOSAL_TIMEOUT", message, 504) from exc
    except (Exception, asyncio.CancelledError) as exc:
        await settle_failed(exc.message if isinstance(exc, AppError) else "本次方案生成未完成，请重试。")
        raise
    return await read_proposal(session, user_id, conversation_id, revision)
