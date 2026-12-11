"""Tests against a real PostgreSQL + pgvector, in the ai_test schema. Voyage is faked.

Run: set TEST_DATABASE_URL (same form as DATABASE_URL), then
`pytest tests/test_integration.py`. Tables in ai_test are dropped and re-created each run.
"""

import math
import os
import uuid
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from app.core.config import get_settings
from app.core.db import create_engine
from app.rag.indexer import Indexer
from app.rag.retriever import Retriever, bm25_sql

DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
SCHEMA = "ai_test"

pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="TEST_DATABASE_URL is not set")


class FakeVoyage:
    async def embed(self, texts, model, input_type, output_dimension):
        vectors = []
        for value in texts:
            vector = [0.001] * output_dimension
            vector[0] = 1.0 if "kiểm kê" in value.lower() else 0.0
            vector[1] = 1.0 - vector[0]
            vectors.append(vector)
        return SimpleNamespace(embeddings=vectors)


@pytest.fixture(scope="module")
def migrated():
    previous = dict(os.environ)
    os.environ.update(
        DATABASE_URL=DATABASE_URL,
        DB_SCHEMA=SCHEMA,
        ANTHROPIC_API_KEY="test",
        VOYAGE_API_KEY="test",
        JWT_SIGNING_KEY="test",
        JWT_ISSUER="test",
        JWT_AUDIENCE="test",
        WMS_API_BASE_URL="http://test/",
    )
    get_settings.cache_clear()
    config = Config("alembic.ini")
    command.downgrade(config, "base")
    command.upgrade(config, "head")
    yield get_settings()
    command.downgrade(config, "base")
    os.environ.clear()
    os.environ.update(previous)
    get_settings.cache_clear()


async def _add(engine, name: str, markdown: str) -> uuid.UUID:
    document_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                f"INSERT INTO {SCHEMA}.documents (id, external_id, title, filename, file, "
                "content_hash, status) VALUES (:id, :name, :name, :name, :file, :name, "
                "'processing')"
            ),
            {"id": document_id, "name": name, "file": markdown.encode()},
        )
    return document_id


async def test_index_search_and_reindex(migrated):
    engine = create_engine(migrated)
    voyage = FakeVoyage()
    indexer = Indexer(engine, voyage, migrated)
    retriever = Retriever(engine, voyage, migrated)
    try:
        counting = await _add(engine, "kiem-ke.md", "# Kiểm kê\n\nBước kiểm kê hàng, mã KK-01.")
        await _add(engine, "xuat-kho.md", "# Xuất kho\n\nLập phiếu xuất cho khách hàng.")
        await indexer.index_document(counting)
        await indexer.resume_processing()

        found = await retriever.retrieve("mã KK-01", rerank=False)
        assert found[0].document_id == counting

        async def count(sql):
            async with engine.connect() as conn:
                return (await conn.execute(text(sql))).scalar_one()

        before = await count(f"SELECT count(*) FROM {SCHEMA}.chunks")
        await indexer.index_document(counting)
        assert await count(f"SELECT count(*) FROM {SCHEMA}.chunks") == before

        # Check BM25 against a hand calculation for a term found in only one chunk
        async with engine.connect() as conn:
            rows = (await conn.execute(text(bm25_sql(SCHEMA)), {"terms": ["kk-01"]})).all()
            stats = (
                await conn.execute(
                    text(f"SELECT count(*) n, avg(token_count) avgdl FROM {SCHEMA}.chunks")
                )
            ).one()
            target = (
                await conn.execute(
                    text(
                        f"SELECT c.token_count, t.tf FROM {SCHEMA}.chunks c JOIN "
                        f"{SCHEMA}.chunk_terms t ON t.chunk_id = c.id WHERE t.term = 'kk-01'"
                    )
                )
            ).one()
        idf = math.log(1 + (stats.n - 1 + 0.5) / (1 + 0.5))
        norm = 0.25 + 0.75 * target.token_count / float(stats.avgdl)
        expected = idf * target.tf * 2.2 / (target.tf + 1.2 * norm)
        assert rows[0].score == pytest.approx(expected)
    finally:
        await engine.dispose()
