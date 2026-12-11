"""Hybrid retrieval: pgvector + BM25, merged with RRF, then reranked."""

import asyncio
import logging
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.rag.indexer import embedding_text, to_vector_literal
from app.rag.tokenizer_vi import tokenize

logger = logging.getLogger(__name__)

Mode = Literal["hybrid", "vector", "bm25"]

SEARCH_LIMIT = 30
RERANK_CANDIDATES = 20
TOP_K = 6
RRF_K = 60


@dataclass(frozen=True)
class Chunk:
    id: int
    document_id: UUID
    ordinal: int
    title: str
    heading_path: str
    content: str


def rrf(rankings: list[list[int]], k: int = RRF_K) -> list[int]:
    scores: dict[int, float] = {}
    for ranking in rankings:
        for rank, item in enumerate(ranking, start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank)
    return sorted(scores, key=lambda item: (-scores[item], item))


def bm25_sql(schema: str) -> str:
    # k1 = 1.2, b = 0.75
    return f"""
    WITH s AS (SELECT count(*)::float n, avg(token_count)::float avgdl FROM {schema}.chunks),
    df AS (SELECT term, count(*)::float df FROM {schema}.chunk_terms
           WHERE term = ANY(CAST(:terms AS text[])) GROUP BY term)
    SELECT t.chunk_id,
           sum(ln(1 + (s.n - df.df + 0.5) / (df.df + 0.5))
               * t.tf * 2.2 / (t.tf + 1.2 * (0.25 + 0.75 * c.token_count / s.avgdl))) AS score
    FROM {schema}.chunk_terms t
    JOIN df USING (term)
    JOIN {schema}.chunks c ON c.id = t.chunk_id
    CROSS JOIN s
    GROUP BY t.chunk_id
    ORDER BY score DESC, t.chunk_id LIMIT {SEARCH_LIMIT}
    """


class Retriever:
    def __init__(self, engine: AsyncEngine, voyage, settings: Settings):
        self.engine = engine
        self.voyage = voyage
        self.settings = settings
        self.schema = settings.db_schema

    async def vector_search(self, query: str) -> list[int]:
        result = await self.voyage.embed(
            [query],
            model=self.settings.embedding_model,
            input_type="query",
            output_dimension=self.settings.embedding_dim,
        )
        async with self.engine.connect() as conn:
            rows = await conn.execute(
                text(
                    f"SELECT id FROM {self.schema}.chunks "
                    "ORDER BY embedding <=> CAST(CAST(:qvec AS text) AS vector) "
                    f"LIMIT {SEARCH_LIMIT}"
                ),
                {"qvec": to_vector_literal(result.embeddings[0])},
            )
            return [row.id for row in rows]

    async def bm25_search(self, query: str) -> list[int]:
        terms = sorted(set(tokenize(query)))
        if not terms:
            return []
        async with self.engine.connect() as conn:
            rows = await conn.execute(text(bm25_sql(self.schema)), {"terms": terms})
            return [row.chunk_id for row in rows]

    async def load(self, ids: list[int]) -> list[Chunk]:
        if not ids:
            return []
        s = self.schema
        async with self.engine.connect() as conn:
            rows = await conn.execute(
                text(
                    f"SELECT c.id, c.document_id, c.ordinal, d.title, c.heading_path, c.content "
                    f"FROM {s}.chunks c JOIN {s}.documents d ON d.id = c.document_id "
                    "WHERE c.id = ANY(CAST(:ids AS bigint[]))"
                ),
                {"ids": ids},
            )
            by_id = {row.id: Chunk(**row._mapping) for row in rows}
        return [by_id[i] for i in ids if i in by_id]

    async def retrieve(self, query: str, mode: Mode = "hybrid", rerank: bool = True) -> list[Chunk]:
        if mode == "hybrid":
            rankings = await asyncio.gather(self.vector_search(query), self.bm25_search(query))
            ids = rrf(list(rankings))
        elif mode == "vector":
            ids = await self.vector_search(query)
        else:
            ids = await self.bm25_search(query)
        candidates = await self.load(ids[:RERANK_CANDIDATES])
        if not rerank or len(candidates) <= 1:
            return candidates[:TOP_K]
        try:
            result = await self.voyage.rerank(
                query,
                [embedding_text(c.heading_path, c.content) for c in candidates],
                model=self.settings.rerank_model,
                top_k=TOP_K,
            )
        except Exception:
            logger.warning("Rerank failed, using RRF order", exc_info=True)
            return candidates[:TOP_K]
        return [candidates[r.index] for r in result.results]
