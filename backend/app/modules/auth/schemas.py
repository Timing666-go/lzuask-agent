from pydantic import BaseModel, Field


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=200)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=200)
    new_password: str = Field(min_length=6, max_length=200)


class UserResponse(BaseModel):
    user_id: str
    display_name: str
    must_change_password: bool = False
    role: str = "user"


class AuthMethodsResponse(BaseModel):
    password: bool = True
    cas: bool = False
