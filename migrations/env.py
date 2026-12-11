"""Alembic chỉ quản lý schema của AI service, không đụng tới bảng của backend."""

import asyncio
from logging.config import fileConfig

from alembic import context

from app.core.config import get_settings
from app.core.db import create_engine

if context.config.config_file_name:
    fileConfig(context.config.config_file_name)


def _run(connection, schema: str) -> None:
    # Schema do quản trị viên tạo trước (scripts/admin_setup.sql)
    context.configure(connection=connection, version_table_schema=schema)
    with context.begin_transaction():
        context.run_migrations()


async def _main() -> None:
    settings = get_settings()
    engine = create_engine(settings)
    async with engine.connect() as connection:
        await connection.run_sync(_run, settings.db_schema)
        await connection.commit()
    await engine.dispose()


asyncio.run(_main())
