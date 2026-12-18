"""What the user did with a UI action that needed confirmation."""

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.security import User, current_user

router = APIRouter(prefix="/actions", tags=["actions"])


class Outcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["cancelled", "succeeded", "failed"]
    detail: str | None = Field(None, max_length=500)


@router.post("/{action_id}/outcome", status_code=204)
async def report_outcome(
    action_id: uuid.UUID,
    body: Outcome,
    request: Request,
    user: User = Depends(current_user),
):
    """Record the decision once; the browser, not this service, performs the change."""
    s = request.app.state.settings.db_schema
    async with request.app.state.engine.begin() as conn:
        row = (
            await conn.execute(
                text(
                    f"UPDATE {s}.ui_actions SET status = :status, detail = :detail, "
                    "decided_at = now() WHERE id = :id AND user_id = :user_id "
                    "AND requires_confirmation AND status = 'proposed' RETURNING id"
                ),
                {"id": action_id, "user_id": user.id, "status": body.status, "detail": body.detail},
            )
        ).first()
        if row is None:
            raise HTTPException(404, "Action not found or already decided.")
