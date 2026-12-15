import re
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.responses import ok_response
from app.core.exceptions import AppError
from app.infra.database import get_session
from app.modules.auth.deps import require_current_user
from app.modules.auth.models import User
from app.modules.project.guides import GUIDE_ROOT
from app.modules.project.planner import ProjectPlan, plan_query
from app.modules.project.schemas import ProjectKind, ProjectSearchRequest
from app.modules.project.service import get_project, project_detail, record_project_search, search_projects, set_bookmark

router = APIRouter(prefix="/api/v1/projects", tags=["接项目"])


def _store(request: Request):
    return getattr(getattr(request.app.state, "rag", None), "project_store", None)


@router.get("")
async def list_projects(
    request: Request,
    q: Annotated[str, Query(max_length=120)] = "",
    kind: ProjectKind | None = None,
    saved_only: bool = False,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    user: User = Depends(require_current_user),
    session: AsyncSession = Depends(get_session),
):
    return ok_response(request, await search_projects(
        session, user.user_id, query=q, kind=kind, saved_only=saved_only, limit=limit, offset=offset,
        store=_store(request),
    ))


@router.post("/search")
async def submit_search(
    request: Request, body: ProjectSearchRequest,
    user: User = Depends(require_current_user), session: AsyncSession = Depends(get_session),
):
    user_id = user.user_id
    allowed, retry_after = request.app.state.ask_limiter.check(user_id)
    if not allowed:
        raise AppError("RATE_LIMITED", "查询过于频繁，请稍后再试。", 429, retry_after=retry_after)
    observed_at = datetime.now(timezone.utc)
    # 已能直接命中库中原文的短关键词不额外调用规划模型。自然语言问题再交给模型。
    simple = len(body.q) <= 10 and not re.search(
        r"我的|本人|申报|截止|按照|按我|推荐|只看|仅限|牵头|万元|意见稿|正式|国家级.+", body.q,
    )
    plan = ProjectPlan(terms=[body.q]) if simple else None
    result = None
    if plan:
        result = await search_projects(
            session, user_id, query=body.q, kind=body.kind, saved_only=body.saved_only, limit=20, offset=0, plan=plan,
            store=_store(request),
        )
    if result is None or not result.total:
        # 先释放认证查询占用的连接，网络等待期间不占用数据库连接池。
        await session.rollback()
        plan = await plan_query(body.q)
        result = await search_projects(
            session, user_id, query=body.q, kind=body.kind, saved_only=body.saved_only, limit=20, offset=0, plan=plan,
            store=_store(request),
        )
    await record_project_search(
        session, user_id, query=body.q, client_turn_id=str(body.client_turn_id), observed_at=observed_at, total=result.total, plan=plan,
    )
    return ok_response(request, result)


@router.get("/{project_id}/source")
async def guide_source(
    project_id: str, revision: str, user: User = Depends(require_current_user),
    session: AsyncSession = Depends(get_session),
):
    project = await get_project(session, user.user_id, project_id)
    if not re.fullmatch("[a-f0-9]{64}", revision) or project.document_id != revision:
        raise AppError("SOURCE_NOT_FOUND", "该版本指南不可用。", 404)
    folder = GUIDE_ROOT / revision
    for name in ("original.pdf", "original.docx"):
        path = folder / name
        if path.is_file():
            return FileResponse(path, filename=name, content_disposition_type="inline",
                                headers={"Cache-Control": "private, no-store"})
    raise AppError("SOURCE_NOT_FOUND", "本机缺少该版本指南原件。", 404)


@router.get("/{project_id}")
async def detail(
    request: Request, project_id: str, user: User = Depends(require_current_user),
    session: AsyncSession = Depends(get_session),
):
    return ok_response(request, await project_detail(session, user.user_id, project_id))


@router.put("/{project_id}/bookmark", status_code=204)
async def bookmark(project_id: str, user: User = Depends(require_current_user), session: AsyncSession = Depends(get_session)):
    await set_bookmark(session, user.user_id, project_id, True)
    return Response(status_code=204)


@router.delete("/{project_id}/bookmark", status_code=204)
async def unbookmark(project_id: str, user: User = Depends(require_current_user), session: AsyncSession = Depends(get_session)):
    await set_bookmark(session, user.user_id, project_id, False)
    return Response(status_code=204)
