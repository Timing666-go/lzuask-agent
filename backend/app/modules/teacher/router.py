import asyncio

from fastapi import APIRouter, Depends, Query, Request

from app.common.responses import ok_response
from app.core.exceptions import AppError
from app.infra.faculty_db import faculty_repo
from app.modules.auth.deps import require_current_user
from app.modules.auth.models import User
from app.modules.teacher.scope import resolve_college

router = APIRouter(prefix="/api/v1", tags=["教师目录"])


@router.get("/colleges")
async def list_colleges(
    request: Request,
    _user: User = Depends(require_current_user),
):
    return ok_response(request, {"items": await asyncio.to_thread(faculty_repo.list_colleges)})


@router.get("/teachers")
async def list_teachers(
    request: Request,
    q: str | None = None,
    college: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    _user: User = Depends(require_current_user),
):
    try:
        college = await asyncio.to_thread(resolve_college, college)
    except ValueError as exc:
        raise AppError("INVALID_TEACHER_SCOPE", str(exc), 400) from exc
    items, total = await asyncio.to_thread(
        faculty_repo.list_teachers,
        q=q,
        college=college,
        page=page,
        page_size=page_size,
    )
    return ok_response(
        request,
        {
            "items": items,
            "page": page,
            "page_size": page_size,
            "total": total,
        },
    )


@router.get("/teachers/{teacher_id}")
async def get_teacher(
    request: Request,
    teacher_id: str,
    _user: User = Depends(require_current_user),
):
    teacher = await asyncio.to_thread(faculty_repo.get_teacher, teacher_id)
    if teacher is None:
        raise AppError(
            code="TEACHER_NOT_FOUND",
            message="未找到该教师档案。",
            status_code=404,
        )
    return ok_response(request, teacher)
