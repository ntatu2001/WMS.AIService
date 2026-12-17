"""Question answering over Server-Sent Events."""

import json
import logging
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text

from app.agent.graph import initial_state
from app.core.security import User, current_user

logger = logging.getLogger(__name__)
router = APIRouter(tags=["chat"])

HISTORY_LIMIT = 10
VIETNAM = timezone(timedelta(hours=7))


class ChatRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    conversation_id: uuid.UUID | None = Field(None, alias="conversationId")
    message: str = Field(max_length=2000)

    @field_validator("message")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("The question must not be empty.")
        return value.strip()


class RateLimiter:
    """60-second sliding window kept in memory (enough for a single instance)."""

    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        hits = self._hits[key]
        while hits and now - hits[0] >= 60:
            hits.popleft()
        if len(hits) >= self.per_minute:
            return False
        hits.append(now)
        return True


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def build_messages(history: list[tuple[str, str]], message: str, now: datetime) -> list[dict]:
    """Past turns send text only; today's date is attached to the newest message."""
    messages = [{"role": role, "content": content} for role, content in history if content.strip()]
    while messages and messages[0]["role"] != "user":
        messages.pop(0)
    today = f"Today is {now:%Y-%m-%d} (Vietnam time)."
    messages.append(
        {
            "role": "user",
            "content": [{"type": "text", "text": today}, {"type": "text", "text": message}],
        }
    )
    return messages


async def _open_conversation(
    engine, schema: str, user_id: str, body: ChatRequest
) -> tuple[uuid.UUID, list[tuple[str, str]]]:
    """Check ownership, load history and store the question."""
    async with engine.begin() as conn:
        if body.conversation_id is None:
            conversation_id = uuid.uuid4()
            history: list[tuple[str, str]] = []
            await conn.execute(
                text(
                    f"INSERT INTO {schema}.conversations (id, user_id, title) "
                    "VALUES (:id, :user_id, :title)"
                ),
                {"id": conversation_id, "user_id": user_id, "title": body.message[:60]},
            )
        else:
            conversation_id = body.conversation_id
            owner = (
                await conn.execute(
                    text(f"SELECT user_id FROM {schema}.conversations WHERE id = :id"),
                    {"id": conversation_id},
                )
            ).scalar_one_or_none()
            if owner != user_id:
                raise HTTPException(404, "Conversation not found.")
            rows = await conn.execute(
                text(
                    f"SELECT role, content FROM {schema}.messages WHERE conversation_id = :id "
                    f"ORDER BY id DESC LIMIT {HISTORY_LIMIT}"
                ),
                {"id": conversation_id},
            )
            history = [(row.role, row.content) for row in rows][::-1]
        await conn.execute(
            text(
                f"INSERT INTO {schema}.messages (conversation_id, role, content) "
                "VALUES (:id, 'user', :content)"
            ),
            {"id": conversation_id, "content": body.message},
        )
    return conversation_id, history


async def _save_answer(
    engine, schema: str, conversation_id: uuid.UUID, content: str, sources: list, usage: dict
) -> int:
    async with engine.begin() as conn:
        return (
            await conn.execute(
                text(
                    f"INSERT INTO {schema}.messages (conversation_id, role, content, sources, "
                    "input_tokens, output_tokens) VALUES (:id, 'assistant', :content, "
                    "CAST(CAST(:sources AS text) AS jsonb), :input_tokens, :output_tokens) "
                    "RETURNING id"
                ),
                {
                    "id": conversation_id,
                    "content": content,
                    "sources": json.dumps(sources, ensure_ascii=False),
                    **usage,
                },
            )
        ).scalar_one()


async def _save_actions(
    engine, schema: str, conversation_id: uuid.UUID, message_id: int, user_id: str, actions: list
) -> None:
    """Keep what the agent proposed, so confirmed changes can be traced."""
    if not actions:
        return
    async with engine.begin() as conn:
        for action in actions:
            await conn.execute(
                text(
                    f"INSERT INTO {schema}.ui_actions (id, conversation_id, message_id, user_id, "
                    "type, params, requires_confirmation) VALUES (:id, :conversation_id, "
                    ":message_id, :user_id, :type, CAST(CAST(:params AS text) AS jsonb), :confirm)"
                ),
                {
                    "id": uuid.UUID(action["id"]),
                    "conversation_id": conversation_id,
                    "message_id": message_id,
                    "user_id": user_id,
                    "type": action["type"],
                    "params": json.dumps(action["params"], ensure_ascii=False),
                    "confirm": action["requiresConfirmation"],
                },
            )


# Shown in Swagger UI. No conversationId: a made-up id is answered with 404
CHAT_EXAMPLES = {
    "new conversation": {
        "summary": "New conversation",
        "description": "To ask a follow-up, add the conversationId returned in the `meta` event.",
        "value": {"message": "What are the steps of a stock take?"},
    }
}


@router.post("/chat")
async def chat(
    request: Request,
    body: Annotated[ChatRequest, Body(openapi_examples=CHAT_EXAMPLES)],
    user: User = Depends(current_user),
):
    state = request.app.state
    if not state.rate_limiter.allow(user.id):
        raise HTTPException(429, "Too many questions, please try again in a moment.")
    schema = state.settings.db_schema
    conversation_id, history = await _open_conversation(state.engine, schema, user.id, body)
    messages = build_messages(history, body.message, datetime.now(VIETNAM))

    async def events():
        yield sse("meta", {"conversationId": str(conversation_id)})
        answer: list[str] = []
        final: dict = {}
        try:
            async for mode, chunk in state.graph.astream(
                initial_state(messages, user), stream_mode=["custom", "values"]
            ):
                if mode == "values":
                    final = chunk
                    continue
                data = dict(chunk)
                event = data.pop("event")
                if event == "delta":
                    answer.append(data["text"])
                yield sse(event, data)
            message_id = await _save_answer(
                state.engine,
                schema,
                conversation_id,
                "".join(answer),
                final.get("sources", []),
                final.get("usage", {"input_tokens": 0, "output_tokens": 0}),
            )
            await _save_actions(
                state.engine, schema, conversation_id, message_id, user.id, final.get("actions", [])
            )
            yield sse("done", {"messageId": message_id})
        except Exception:
            logger.exception("Chat failed, conversation %s", conversation_id)
            yield sse(
                "error", {"code": "internal", "message": "Could not answer, please try again."}
            )

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
