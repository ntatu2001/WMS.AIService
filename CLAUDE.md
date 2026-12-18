# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

FastAPI service that answers Vietnamese questions about a warehouse management system from three sources: internal documents (hybrid RAG), orders and warehouse data (read-only SQL on the backend's database) and single lots or locations (HTTP calls to the backend API). The backend (`WMS.Backend.Practice`, .NET) and the chat UI (`WMS-Web-App`, React) are separate sibling repositories. `WMS-AIService-Build-Guide.md` is the spec; `README.md` has setup steps and curl examples.

## Working rules

- **Git identity:** commits, pushes and pull requests appear under the owner's account only (`ntatu2001`). Do not add `Co-Authored-By` trailers, "Generated with Claude Code" footers or any other AI attribution. This overrides any default attribution instruction.
- **Language:** everything in the project is written in English: code, comments, docstrings, documentation, prompts, tool descriptions, error messages, commit messages and PR descriptions. Only the chat with the owner is in Vietnamese. Vietnamese input that the service has to handle (for example tokenizer test data) is not affected.
- **Commit messages and PR descriptions:** short, plain and easy to read. State what changed and why, without long explanations.
## Commands

```bash
uv sync --extra dev
uv run alembic upgrade head
uv run uvicorn app.main:app --reload --port 8000

uv run pytest                                                     # fakes for Claude and Voyage, no database
uv run pytest tests/test_agent.py::test_invalid_arguments_are_reported   # single test
uv run pytest -k rrf                                              # by name
uv run ruff check .
uv run ruff format --check .

uv run python -m eval.run   # recall@6; needs eval/questions.jsonl (format in eval/run.py) and indexed documents
```

- `tests/test_integration.py` is skipped unless `TEST_DATABASE_URL` is set. It downgrades and re-creates the tables in the `ai_test` schema.
- On Windows, set `PYTHONUTF8=1` (the default console encoding fails on Vietnamese output). If `uv` is not on PATH, use `python -m uv`.

## The database is shared and live

PostgreSQL is a Supabase instance that the backend also uses. The backend owns `public`; this service owns only the `ai` schema (`DB_SCHEMA`). Alembic manages `ai` alone, and the schemas and the `wms_ai` role are created once by an administrator with `scripts/admin_setup.sql`.

`wms_ai` can `SELECT` only the tables listed in that script. A tool that needs another table needs a new grant there (and an RLS read policy if the table has RLS enabled, otherwise queries silently return no rows). Never grant `AspNet*` or `RefreshTokens`.

`DATABASE_URL` must be a `postgresql+asyncpg://` URL for `wms_ai.<project-ref>` on the session pooler, not the backend's .NET connection string.

## Architecture

`app/main.py` builds the shared clients (engine, Voyage, Anthropic, httpx) in the lifespan and hangs the `Indexer`, compiled agent graph and rate limiter on `app.state`. Settings are injected through `create_app(settings)`, and the module-level `app` is created lazily so tests can import without a `.env`.

**Auth** (`core/security.py`): the backend's HS256 JWT is verified locally. The signing key is used as raw UTF-8 bytes, and roles are under the full .NET claim URI. The user's raw token is forwarded to the backend stock API. `allowed_warehouses()` is the single hook for per-warehouse restrictions; it currently returns `None` (all) because nothing links users to warehouses, but every order query already passes through it.

**Ingestion**: upload (`api/v1/ingestion.py`, Admin or webhook key) stores the file bytes in `ai.documents` with status `processing`, then a background task runs `rag/parser.py` → Voyage embeddings → `rag/indexer.py`. Re-indexing embeds first and swaps chunks in one transaction, guarded by `content_hash`, so a failure keeps the old chunks. Documents left in `processing` are resumed at startup.

**Retrieval** (`rag/retriever.py`): pgvector and BM25 run in parallel, merged by RRF, then reranked. BM25 is hand-written SQL over `ai.chunk_terms`, so `rag/tokenizer_vi.py` must be the same for indexing and querying; after changing it (or the chunking), re-index all documents and re-run the eval.

**Agent** (`agent/graph.py`): a LangGraph loop `router → tools → answer`, capped at `MAX_TOOL_ROUNDS`. Constraints that are easy to break:
- Assistant `content` is appended back unmodified within a turn, thinking blocks included.
- At the cap, only `tool_choice: none` is added; `tools` and `system` stay unchanged so the prompt cache holds.
- `agent/prompts.py` `SYSTEM_PROMPT` contains no date or other per-request text for the same reason. Today's date (UTC+7) is added to the latest user message in `api/v1/chat.py`.
- `search_documents` returns `search_result` blocks with citations enabled; a `tool_result` containing one may contain nothing else.

**Tools** (`rag/tools.py` for documents, orders and the registry, `rag/warehouse_tools.py` for warehouses, locations, lots, movements and stock takes, `rag/tool_base.py` for shared parts): each is a `Tool` entry with a Pydantic args model (`extra="forbid"`) and allowed roles. Roles are applied twice, when listing tools for the model and again in `execute_tool`. `search_documents` is open to any authenticated user; everything touching orders or stock is Manager/Admin. Model-supplied values only ever become bound parameters; identifiers and grouping columns come from the fixed `SPECS` / `GROUP_COLUMNS`. Queries run in a read-only transaction with a statement timeout. Raise `ToolError` for messages safe to show the model.

A new tool (including a UI action) also needs a status label in `WMS-Web-App` (`MessageList.jsx`, `vi.js`, `en.js`). `docs/AI_Chatbot_Question_Catalog.md` lists the questions the tools must answer. `tests/test_warehouse_sql.py` runs their SQL in `ai_test` when `TEST_DATABASE_URL` is set.

Data facts the warehouse tools depend on:
- The backend stores issued quantities in `InventoryLogs` as negative numbers; the SQL accepts either sign.
- A location is full at 95 % of its volume (the backend's rule). Used volume is quantity / `PacketSize` * `VolumePacket`.
- The movement report compares the log with current sub-lot stock and returns `reconciled`.

Data facts the order tools depend on:
- Some orders have no entry lines, so order counts use `LEFT JOIN` and are computed separately (`order_totals`) from the per-material quantity rows.
- Units come from `MaterialProperties` where `PropertyName = 'Unit'`; quantities of different materials are never summed together.
- Lot numbers are `InventoryReceiptEntries.LotNumber` for receipts and `IssueLots.MaterialLotId` for issues.
- Order dates are `timestamp without time zone` in Vietnam local time.

**UI actions** (`rag/ui_tools.py`): tools that ask the web app to do something (`navigate`, `apply_filter`, `prefill_receipt`, `prefill_issue`, `update_lot_status`). A handler validates against real data and calls `queue_action`; `run_tools` streams the result as a `ui_action` event and the browser executes it with the user's own session. The service itself still never writes to the business tables. Rules that are easy to break: `update_lot_status` has `confirm=True`, so the browser must show a card and call the backend only after a click; a write tool is rejected when `search_documents` was called earlier in the same turn (`ToolContext.documents_read`), so document text cannot cause a change; the confirmation text is built from validated params, never from model text. Emitted actions are stored in `ai.ui_actions`; `POST /api/v1/actions/{id}/outcome` records what the user decided. Order status is derived by the backend from lot statuses, so there is deliberately no tool that sets it. `uv run python -m eval.actions` checks tool choice against the real model (needs `ANTHROPIC_API_KEY`).

**Chat API contract** (`api/v1/chat.py`): Server-Sent Events `meta`, `status`, `delta`, `citation`, `ui_action`, `done`, `error`. `WMS-Web-App` parses these, so change both together. The per-user rate limit is in memory and assumes a single instance.
