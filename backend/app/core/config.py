import os
from functools import cached_property
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values

from pydantic import Field, PostgresDsn, SecretStr, computed_field
from pydantic_settings import BaseSettings, SettingsConfigDict

# backend 目录与项目根目录
BACKEND_ROOT = Path(__file__).resolve().parents[2]
PROJECT_ROOT = BACKEND_ROOT.parent
DATA_ROOT = PROJECT_ROOT / "data"


class EnvSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(BACKEND_ROOT / ".env",),
        env_file_encoding="utf-8",
        extra="ignore",
    )


class AppSettings(EnvSettings):
    name: str = Field(alias="APP_NAME", default="兰州大学科研能力匹配智能体")
    host: str = Field(alias="APP_HOST", default="127.0.0.1")
    port: int = Field(alias="APP_PORT", default=8080)
    debug: bool = Field(alias="APP_DEBUG", default=True)
    allowed_origins_raw: str = Field(
        alias="ALLOWED_ORIGINS",
        default="http://localhost:5173,http://127.0.0.1:5173",
    )
    session_ttl_hours: int = Field(alias="SESSION_TTL_HOURS", default=8)
    ask_rate_limit: int = Field(alias="ASK_RATE_LIMIT", default=30)
    ask_rate_window_seconds: int = Field(alias="ASK_RATE_WINDOW_SECONDS", default=60)
    admin_username: str = Field(alias="ADMIN_USERNAME", default="admin")
    admin_display_name: str = Field(alias="ADMIN_DISPLAY_NAME", default="管理员")
    admin_password: str = Field(alias="ADMIN_PASSWORD", default="")
    admin_ui_origin: str = Field(alias="ADMIN_UI_ORIGIN", default="")
    session_cookie_secure: bool = Field(alias="SESSION_COOKIE_SECURE", default=False)
    grafana_url: str = Field(alias="GRAFANA_URL", default="/ops")
    ask_timeout_seconds: float = Field(alias="ASK_TIMEOUT_SECONDS", default=75, gt=0)
    team_timeout_seconds: float = Field(alias="TEAM_TIMEOUT_SECONDS", default=90, gt=0)
    input_token_budget: int = Field(alias="AGENT_INPUT_TOKEN_BUDGET", default=64000, ge=8000)
    context_window: int = Field(alias="AGENT_CONTEXT_WINDOW", default=1_000_000, ge=16384)
    history_threshold: int = Field(alias="AGENT_HISTORY_THRESHOLD", default=12000, ge=1000)
    history_keep_turns: int = Field(alias="AGENT_HISTORY_KEEP_TURNS", default=4, ge=1, le=24)
    history_summary_tokens: int = Field(alias="AGENT_SUMMARY_TOKENS", default=2000, ge=256, le=4096)

    @computed_field
    @property
    def allowed_origins(self) -> list[str]:
        return [
            item.strip()
            for item in self.allowed_origins_raw.split(",")
            if item.strip()
        ]


class DatabaseSettings(EnvSettings):
    host: str = Field(alias="DB_HOST", default="127.0.0.1")
    port: int = Field(alias="DB_PORT", default=5432)
    name: str = Field(alias="DB_NAME", default="lzu_ask")
    user: str = Field(alias="DB_USER", default="insurance")
    password: str = Field(alias="DB_PASSWORD", default="")
    echo: bool = Field(alias="DB_ECHO", default=False)
    pool_size: int = Field(alias="DB_POOL_SIZE", default=5)
    max_overflow: int = Field(alias="DB_MAX_OVERFLOW", default=10)
    pool_recycle: int = Field(alias="DB_POOL_RECYCLE", default=1800)

    def build_url(self, scheme: str, db_name: str | None = None) -> str:
        return PostgresDsn.build(
            scheme=scheme,
            host=self.host,
            port=self.port,
            username=self.user,
            password=self.password,
            path=db_name or self.name,
        ).encoded_string()

    @computed_field
    @property
    def url(self) -> str:
        return self.build_url("postgresql+asyncpg")

    @computed_field
    @property
    def checkpoint_url(self) -> str:
        return self.build_url("postgresql")


class LLMSettings(EnvSettings):
    api_key: str = Field(alias="DEEPSEEK_API_KEY")
    chat_model: str = Field(alias="CHAT_MODEL", default="deepseek-v4-flash")


class DocumentSettings(EnvSettings):
    default: Literal["local", "cloud"] = Field("local", alias="DOCUMENT_PARSE_DEFAULT")
    protocol: str = Field("deepseek_ocr", alias="DOCUMENT_CLOUD_PROTOCOL")
    base_url: str = Field("https://api.deepseek.com", alias="DOCUMENT_CLOUD_BASE_URL")
    key_env: str = Field("DEEPSEEK_API_KEY", alias="DOCUMENT_CLOUD_API_KEY_ENV")

    @cached_property
    def api_key(self) -> SecretStr:
        value = os.getenv(self.key_env)
        if value is None:
            value = dotenv_values(BACKEND_ROOT / ".env").get(self.key_env)
        return SecretStr(value or "")


class RAGSettings(EnvSettings):
    milvus_host: str = Field(alias="MILVUS_HOST", default="127.0.0.1")
    milvus_port: int = Field(alias="MILVUS_PORT", default=19530)
    ollama_base_url: str = Field(
        alias="OLLAMA_BASE_URL",
        default="http://127.0.0.1:11434",
    )
    embedding_model: str = Field(
        alias="EMBEDDING_MODEL",
        default="qwen3-embedding:0.6b",
    )
    embedding_dimensions: int = Field(alias="EMBEDDING_DIMENSIONS", default=1024)
    teacher_collection: str = Field(
        alias="TEACHER_COLLECTION_NAME",
        default="lzu_teachers",
    )
    attachment_collection: str = Field(
        alias="ATTACHMENT_COLLECTION_NAME",
        default="lzu_attachments",
    )
    memory_collection: str = Field(alias="MEMORY_COLLECTION_NAME", default="lzu_memory_episodes")
    project_collection: str = Field(alias="PROJECT_COLLECTION_NAME", default="lzu_projects")
    attachment_ttl_hours: int = Field(alias="ATTACHMENT_TTL_HOURS", default=24)
    query_timeout_seconds: float = Field(alias="RAG_QUERY_TIMEOUT_SECONDS", default=12, gt=0)

    @computed_field
    @property
    def milvus_url(self) -> str:
        return f"http://{self.milvus_host}:{self.milvus_port}"


class LoggingSettings(EnvSettings):
    level: str = Field(alias="LOGGING_LEVEL", default="INFO")


class OpenAlexSettings(EnvSettings):
    api_key: SecretStr = Field(alias="OPENALEX_API_KEY", default=SecretStr(""))


class ChannelSettings(EnvSettings):
    bocha_api_key: SecretStr = Field(alias="BOCHA_API_KEY", default=SecretStr(""))
    qcc_api_key: SecretStr = Field(alias="QCC_API_KEY", default=SecretStr(""))
    fetch_enabled: bool = Field(alias="CHANNEL_FETCH_ENABLED", default=True)
    rate_limit: int = Field(alias="CHANNEL_RATE_LIMIT", default=6, ge=1)
    timeout_seconds: float = Field(alias="CHANNEL_TIMEOUT_SECONDS", default=60, ge=15, le=75)


class Settings(BaseSettings):
    app: AppSettings = Field(default_factory=AppSettings)
    db: DatabaseSettings = Field(default_factory=DatabaseSettings)
    llm: LLMSettings = Field(default_factory=LLMSettings)
    documents: DocumentSettings = Field(default_factory=DocumentSettings)
    rag: RAGSettings = Field(default_factory=RAGSettings)
    openalex: OpenAlexSettings = Field(default_factory=OpenAlexSettings)
    channel: ChannelSettings = Field(default_factory=ChannelSettings)
    logging: LoggingSettings = Field(default_factory=LoggingSettings)


settings = Settings()
