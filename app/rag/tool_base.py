"""Shared building blocks of the tools: context, registry entry, SQL and backend API access."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.security import ADMIN, MANAGER, User
from app.rag.retriever import Retriever

MAX_ROWS = 50
MAX_STATISTIC_ROWS = 200
STATEMENT_TIMEOUT = "5s"
# The backend on a free plan may be asleep
API_TIMEOUT = httpx.Timeout(90.0, connect=30.0)

PRIVILEGED = (MANAGER, ADMIN)

# Units are stored in MaterialProperties
UNITS = (
    '(SELECT "MaterialId", max(NULLIF(trim("PropertyValue"), \'None\')) AS unit '
    'FROM "MaterialProperties" WHERE "PropertyName" = \'Unit\' GROUP BY "MaterialId")'
)


class ToolError(Exception):
    """Error whose message is safe to show the model."""


@dataclass
class ToolContext:
    user: User
    engine: AsyncEngine
    retriever: Retriever
    http: httpx.AsyncClient
    # UI actions queued by tools during one round; the graph streams them to the browser
    ui_actions: list[dict] = field(default_factory=list)
    # True once document text is part of this turn; such text must never lead to a write action
    documents_read: bool = False


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args: type[Args]
    handler: Callable[[ToolContext, Any], Awaitable[Any]]
    roles: tuple[str, ...] | None = None  # None = any signed-in user


def like(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def where(conditions: list[str]) -> str:
    return f"WHERE {' AND '.join(conditions)} " if conditions else ""


async def query(ctx: ToolContext, *statements: tuple[str, dict]) -> list[list[dict]]:
    """Run the statements in one read-only transaction."""
    async with ctx.engine.begin() as conn:
        await conn.execute(text("SET TRANSACTION READ ONLY"))
        await conn.execute(text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'"))
        results = []
        for sql, params in statements:
            rows = await conn.execute(text(sql), params)
            results.append([dict(row._mapping) for row in rows])
        return results


def page(rows: list, limit: int) -> dict:
    return {"rows": rows[:limit], "truncated": len(rows) > limit}


async def api_get(ctx: ToolContext, path: str) -> Any:
    try:
        response = await ctx.http.get(
            path, headers={"Authorization": f"Bearer {ctx.user.token}"}, timeout=API_TIMEOUT
        )
    except httpx.HTTPError as exc:
        raise ToolError("Cannot connect to the warehouse system.") from exc
    if response.is_error:
        raise ToolError(
            f"The warehouse system returned error {response.status_code}: "
            f"{response.text[:300] or 'unknown'}"
        )
    try:
        return response.json()
    except ValueError:
        return response.text


def cap(data: Any) -> dict:
    if isinstance(data, list):
        return page(data, MAX_ROWS)
    return {"data": data}


def segment(value: str) -> str:
    """Escape a model-supplied value used as one URL path segment."""
    if value in (".", ".."):
        raise ToolError("Invalid ID.")
    return quote(value, safe="")


def queue_action(
    ctx: ToolContext, type: str, params: dict, summary: str, *, confirm: bool = False
) -> dict:
    """Queue a UI action for the browser; the server builds the summary from validated params."""
    action = {
        "id": str(uuid4()),
        "type": type,
        "version": 1,
        "params": params,
        "requiresConfirmation": confirm,
        "summary": summary,
    }
    ctx.ui_actions.append(action)
    return action
