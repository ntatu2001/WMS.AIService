"""Document, chunk and conversation tables."""

from alembic import op

from app.core.config import get_settings

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    s = get_settings().db_schema
    dim = get_settings().embedding_dim
    for statement in (
        f"""
        CREATE TABLE {s}.documents (
          id uuid PRIMARY KEY, external_id text UNIQUE NOT NULL,
          title text NOT NULL, filename text NOT NULL,
          file bytea NOT NULL, content_hash text NOT NULL,
          status text NOT NULL,
          error text, uploaded_by text, updated_at timestamptz NOT NULL DEFAULT now()
        )""",
        f"""
        CREATE TABLE {s}.chunks (
          id bigserial PRIMARY KEY,
          document_id uuid NOT NULL REFERENCES {s}.documents ON DELETE CASCADE,
          ordinal int NOT NULL, heading_path text, content text NOT NULL,
          token_count int NOT NULL,
          embedding vector({dim}) NOT NULL, embedding_model text NOT NULL
        )""",
        f"CREATE INDEX ON {s}.chunks USING hnsw (embedding vector_cosine_ops)",
        f"CREATE INDEX ON {s}.chunks (document_id)",
        f"""
        CREATE TABLE {s}.chunk_terms (
          chunk_id bigint NOT NULL REFERENCES {s}.chunks ON DELETE CASCADE,
          term text NOT NULL, tf int NOT NULL, PRIMARY KEY (chunk_id, term)
        )""",
        f"CREATE INDEX ON {s}.chunk_terms (term)",
        f"""
        CREATE TABLE {s}.conversations (
          id uuid PRIMARY KEY, user_id text NOT NULL, title text,
          created_at timestamptz NOT NULL DEFAULT now()
        )""",
        f"CREATE INDEX ON {s}.conversations (user_id, created_at DESC)",
        f"""
        CREATE TABLE {s}.messages (
          id bigserial PRIMARY KEY,
          conversation_id uuid NOT NULL REFERENCES {s}.conversations ON DELETE CASCADE,
          role text NOT NULL, content text NOT NULL, sources jsonb,
          input_tokens int, output_tokens int, created_at timestamptz NOT NULL DEFAULT now()
        )""",
        f"CREATE INDEX ON {s}.messages (conversation_id, id)",
    ):
        op.execute(statement)


def downgrade() -> None:
    s = get_settings().db_schema
    for table in ("messages", "conversations", "chunk_terms", "chunks", "documents"):
        op.execute(f"DROP TABLE {s}.{table}")
