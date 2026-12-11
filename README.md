# WMS.AIService

A question answering service for the warehouse management system (WMS). It covers internal documents (hybrid RAG: pgvector + BM25 + rerank), receipt and issue orders, warehouses, locations, lots, stock movements and stock takes (read-only SQL and the `WMS.Backend.Practice` API), and replies in the user's language.

Spec: [WMS-AIService-Build-Guide.md](WMS-AIService-Build-Guide.md). One difference: the database is on Supabase instead of Docker, because the backups in `DB_Backups` are SQL Server files and cannot be restored into PostgreSQL.

## Setup

1. Run [scripts/admin_setup.sql](scripts/admin_setup.sql) once in the Supabase SQL Editor (replace `<password>`). A database set up before the warehouse tools also needs [scripts/grant_warehouse_tables.sql](scripts/grant_warehouse_tables.sql).
2. Copy `.env.example` to `.env` and fill it in. `JWT_SIGNING_KEY` must equal `Jwt:SigningKey` of the running backend.
3. Install [uv](https://docs.astral.sh/uv/), then:

```bash
uv sync --extra dev
uv run alembic upgrade head
uv run uvicorn app.main:app --reload --port 8000
```

The backend must use the same database (`ConnectionStrings__DefaultConnection`), otherwise order and stock figures will not match.

## Try it

```bash
# Upload a document (Admin token)
curl -X POST http://localhost:8000/api/v1/ingestion/documents -H "Authorization: Bearer <token>" -F "file=@data/docs/<file>.md"

# Ask a question (SSE)
curl -N -X POST http://localhost:8000/api/v1/chat -H "Authorization: Bearer <token>" -H "Content-Type: application/json" -d '{"message":"What are the steps of a stock take?"}'
```

## Tests and evaluation

```bash
uv run pytest
uv run ruff check .
# Integration test: set TEST_DATABASE_URL; tables in the ai_test schema are re-created
uv run pytest tests/test_integration.py
# recall@6; needs eval/questions.jsonl (format in eval/run.py)
uv run python -m eval.run
```

## Notes

- Document content and order data are sent to Anthropic and Voyage.
- The per-minute question limit is kept in memory, so it only holds with one instance.
- No per-warehouse permissions yet: the JWT does not link users to warehouses (`allowed_warehouses`).
