from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator


class AskFilters(BaseModel):
    college: str | None = Field(default=None, max_length=160)
    teacher_ids: list[str] = Field(default_factory=list, max_length=64)


class AskHistoryTurn(BaseModel):
    question: str = ""
    answer: str = ""
    route: Literal["general", "rag", "mixed"] = "rag"
    teacher_ids: list[str] = Field(default_factory=list)


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    mode: Literal["auto", "general", "rag", "mixed"] = "auto"
    filters: AskFilters | None = None
    history: list[AskHistoryTurn] = Field(default_factory=list)
    conversation_id: str | None = None
    client_turn_id: UUID | None = None
    before_client_turn_id: UUID | None = None
    turn_id: int | None = Field(default=None, gt=0)
    turn_index: int | None = Field(default=None, ge=0)
    attachment_ids: list[str] = Field(default_factory=list)
    image_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_turn_selector(self) -> "AskRequest":
        selectors = (self.client_turn_id, self.turn_id, self.turn_index)
        if sum(value is not None for value in selectors) > 1:
            raise ValueError("单次请求只能指定一种轮次标识。")
        if any(value is not None for value in selectors) and not self.conversation_id:
            raise ValueError("使用轮次标识时必须指定会话。")
        if self.before_client_turn_id is not None and (
            self.client_turn_id is None or self.client_turn_id == self.before_client_turn_id
        ):
            raise ValueError("指定插入位置时必须使用不同的客户端轮次 ID。")
        return self
