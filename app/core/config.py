from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = Field(min_length=1)
    db_schema: str = Field(default="ai", pattern=r"^[a-z_][a-z0-9_]*$")
    anthropic_api_key: str = Field(min_length=1)
    anthropic_model: str = "claude-haiku-5-5"
    voyage_api_key: str = Field(min_length=1)
    embedding_model: str = "voyage-3-large"
    embedding_dim: int = 1024
    rerank_model: str = "rerank-2.5"
    jwt_signing_key: str = Field(min_length=1)
    jwt_issuer: str = Field(min_length=1)
    jwt_audience: str = Field(min_length=1)
    wms_api_base_url: str = Field(min_length=1)
    ingestion_webhook_key: str = ""
    cors_origins: list[str] = []
    max_upload_mb: int = 10
    chat_rate_limit_per_minute: int = 20

    @field_validator("wms_api_base_url")
    @classmethod
    def _trailing_slash(cls, value: str) -> str:
        return value if value.endswith("/") else f"{value}/"


@lru_cache
def get_settings() -> Settings:
    return Settings()
