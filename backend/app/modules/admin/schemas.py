from typing import Literal

from pydantic import BaseModel, Field, SecretStr, field_validator

AdminRole = Literal["user", "admin"]
UserStatus = Literal["active", "disabled", "deleted", "purging"]


class AdminUserCreate(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    display_name: str = Field(min_length=1, max_length=120)
    password: SecretStr = Field(min_length=1, max_length=200)
    role: AdminRole = "user"

    @field_validator("username", "display_name", mode="before")
    @classmethod
    def strip_fields(cls, value):
        return value.strip() if isinstance(value, str) else value


class AdminUserUpdate(BaseModel):
    username: str | None = Field(default=None, min_length=1, max_length=80)
    display_name: str | None = Field(default=None, min_length=1, max_length=120)
    role: AdminRole | None = None
    status: Literal["active", "disabled"] | None = None

    @field_validator("username", "display_name", "role", "status", mode="before")
    @classmethod
    def validate_fields(cls, value):
        if value is None:
            raise ValueError("字段不能为 null")
        return value.strip() if isinstance(value, str) else value


class AdminPasswordUpdate(BaseModel):
    new_password: SecretStr = Field(min_length=1, max_length=200)


class ConfirmPurge(BaseModel):
    confirm_username: str = Field(min_length=1, max_length=80)
