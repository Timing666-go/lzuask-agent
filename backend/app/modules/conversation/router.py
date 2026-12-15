
from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.responses import ok_response
from app.infra.database import get_session
from app.modules.attachment.service import AttachmentService
from app.modules.auth.deps import require_current_user
from app.modules.auth.models import User
from app.modules.conversation.schemas import (
    ConversationModule,
    CreateConversationRequest,
    RenameConversationRequest,
)
from app.modules.conversation.service import ConversationService

router = APIRouter(prefix="/api/v1/conversations", tags=["会话管理"])


@router.get("")
async def list_conversations(
    request: Request,
    module: ConversationModule = "ask",
    user: User = Depends(require_current_user),
    session: AsyncSession = Depends(get_session),
):
    service = ConversationService(session)
    return ok_response(request, await service.list_conversations(user.user_id, module=module))


@router.post("")
async def create_conversation(
    request: Request,
    body: CreateConversationRequest,
    user: User = Depends(require_current_user),
    session: AsyncSession = Depends(get_session),
):
    service = ConversationService(session)
    return ok_response(
        request,
        await service.create_conversation(user.user_id, title=body.title, module=body.module),
    )


@router.get("/{conversation_id}")
async def get_conversation(
    request: Request,
    conversation_id: str,
    user: User = Depends(require_current_user),
    session: AsyncSession = Depends(get_session),
):
    service = ConversationService(session)
    return ok_response(
        request,
        await service.get_conversation_detail(user.user_id, conversation_id),
    )


@router.patch("/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def rename_conversation(
    conversation_id: str,
    body: RenameConversationRequest,
    user: User = Depends(require_current_user),
    session: AsyncSession = Depends(get_session),
):
    service = ConversationService(session)
    await service.rename_conversation(user.user_id, conversation_id, body.title)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_conversation(
    request: Request,
    conversation_id: str,
    user: User = Depends(require_current_user),
    session: AsyncSession = Depends(get_session),
):
    service = ConversationService(session)
    agent = getattr(request.app.state, "agent", None)
    await service.delete_conversation(user.user_id, conversation_id, agent=agent)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{conversation_id}/attachment")
async def get_active_attachment(
    request: Request,
    conversation_id: str,
    user: User = Depends(require_current_user),
    session: AsyncSession = Depends(get_session),
):
    conv_service = ConversationService(session)
    await conv_service.get_owned(user.user_id, conversation_id)
    att_service = AttachmentService(session)
    return ok_response(
        request,
        await att_service.get_active_attachment(user.user_id, conversation_id),
    )


@router.delete(
    "/{conversation_id}/attachment",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def deactivate_attachment(
    conversation_id: str,
    user: User = Depends(require_current_user),
    session: AsyncSession = Depends(get_session),
):
    conv_service = ConversationService(session)
    await conv_service.get_owned(user.user_id, conversation_id)
    att_service = AttachmentService(session)
    await att_service.deactivate_attachment(user.user_id, conversation_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
