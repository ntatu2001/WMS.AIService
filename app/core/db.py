from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.config import Settings

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def create_engine(settings: Settings) -> AsyncEngine:
    connect_args: dict = {
        # pgvector lives in the `extensions` schema on Supabase
        "server_settings": {"search_path": f"{settings.db_schema},public,extensions"}
    }
    if make_url(settings.database_url).host not in _LOCAL_HOSTS:
        connect_args["ssl"] = "require"
    return create_async_engine(
        settings.database_url,
        connect_args=connect_args,
        pool_size=5,
        max_overflow=5,
        pool_pre_ping=True,
    )
