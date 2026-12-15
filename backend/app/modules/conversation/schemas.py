from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator


ConversationModule = Literal["ask", "team", "channel", "project", "proposal"]


class CreateConversationRequest(BaseModel):
    title: str = Field(default="", max_length=200)
    module: ConversationModule = "ask"


class RenameConversationRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)


class WorkflowRequest(BaseModel):
    conversation_id: str | None = Field(default=None, min_length=1, max_length=64)
    client_turn_id: UUID | None = None
    attachment_ids: list[str] = Field(default_factory=list, max_length=1)
    image_ids: list[str] = Field(default_factory=list, max_length=4)

    @model_validator(mode="after")
    def check_workflow_context(self) -> "WorkflowRequest":
        if not self.conversation_id and (self.client_turn_id or self.attachment_ids or self.image_ids):
            raise ValueError("提交附件或轮次标识时必须指定会话。")
        return self
