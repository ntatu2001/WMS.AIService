"""UI actions proposed by the agent and what the user decided."""

from alembic import op

from app.core.config import get_settings

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    s = get_settings().db_schema
    op.execute(
        f"""
        CREATE TABLE {s}.ui_actions (
          id uuid PRIMARY KEY,
          conversation_id uuid NOT NULL REFERENCES {s}.conversations ON DELETE CASCADE,
          message_id bigint REFERENCES {s}.messages ON DELETE SET NULL,
          user_id text NOT NULL,
          type text NOT NULL,
          params jsonb NOT NULL,
          requires_confirmation boolean NOT NULL,
          status text NOT NULL DEFAULT 'proposed'
            CHECK (status IN ('proposed', 'cancelled', 'succeeded', 'failed')),
          detail text,
          created_at timestamptz NOT NULL DEFAULT now(),
          decided_at timestamptz
        )"""
    )
    op.execute(f"CREATE INDEX ON {s}.ui_actions (conversation_id)")


def downgrade() -> None:
    s = get_settings().db_schema
    op.execute(f"DROP TABLE {s}.ui_actions")
