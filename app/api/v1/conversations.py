"""Lịch sử hội thoại của chính người gọi."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import text

from app.core.security import User, current_user

router = APIRouter(prefix="/conversations", tags=["conversations"])


@router.get("")
async def list_conversations(request: Request, user: User = Depends(current_user)):
    s = request.app.state.settings.db_schema
    async with request.app.state.engine.connect() as conn:
        rows = await conn.execute(
            text(
                f'SELECT id, title, created_at AS "createdAt" FROM {s}.conversations '
                "WHERE user_id = :user_id ORDER BY created_at DESC LIMIT 50"
            ),
            {"user_id": user.id},
        )
        return [dict(row._mapping) for row in rows]


@router.get("/{conversation_id}/messages")
async def list_messages(
    conversation_id: uuid.UUID, request: Request, user: User = Depends(current_user)
):
    s = request.app.state.settings.db_schema
    async with request.app.state.engine.connect() as conn:
        owned = await conn.execute(
            text(f"SELECT 1 FROM {s}.conversations WHERE id = :id AND user_id = :user_id"),
            {"id": conversation_id, "user_id": user.id},
        )
        if owned.first() is None:
            raise HTTPException(404, "Không tìm thấy hội thoại.")
        rows = await conn.execute(
            text(
                f'SELECT id, role, content, sources, created_at AS "createdAt" FROM {s}.messages '
                "WHERE conversation_id = :id ORDER BY id"
            ),
            {"id": conversation_id},
        )
        return [dict(row._mapping) for row in rows]


@router.delete("/{conversation_id}", status_code=204)
async def delete_conversation(
    conversation_id: uuid.UUID, request: Request, user: User = Depends(current_user)
):
    s = request.app.state.settings.db_schema
    async with request.app.state.engine.begin() as conn:
        result = await conn.execute(
            text(f"DELETE FROM {s}.conversations WHERE id = :id AND user_id = :user_id"),
            {"id": conversation_id, "user_id": user.id},
        )
    if result.rowcount == 0:
        raise HTTPException(404, "Không tìm thấy hội thoại.")
    return Response(status_code=204)
