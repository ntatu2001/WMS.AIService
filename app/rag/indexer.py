"""Embed chunks and write them to the database."""

import asyncio
import logging
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.rag.parser import ParsedChunk, ParseError, parse_document
from app.rag.tokenizer_vi import term_frequencies

logger = logging.getLogger(__name__)

# A chunk is about 500 tokens at most, so 128 chunks stay under Voyage's 120K tokens per batch
EMBED_BATCH = 128


def embedding_text(heading_path: str, content: str) -> str:
    return f"{heading_path}\n{content}" if heading_path else content


def to_vector_literal(vector: list[float]) -> str:
    return "[" + ",".join(repr(float(x)) for x in vector) + "]"


class Indexer:
    def __init__(self, engine: AsyncEngine, voyage, settings: Settings):
        self.engine = engine
        self.voyage = voyage
        self.model = settings.embedding_model
        self.dim = settings.embedding_dim
        self.schema = settings.db_schema

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), EMBED_BATCH):
            result = await self.voyage.embed(
                texts[start : start + EMBED_BATCH],
                model=self.model,
                input_type="document",
                output_dimension=self.dim,
            )
            vectors.extend(result.embeddings)
        return vectors

    async def index_document(self, document_id: UUID) -> None:
        s = self.schema
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(f"SELECT filename, file, content_hash FROM {s}.documents WHERE id = :id"),
                    {"id": document_id},
                )
            ).first()
        if row is None:
            return
        try:
            chunks = await asyncio.to_thread(parse_document, row.filename, bytes(row.file))
            # Open the transaction after Voyage returns: a failed re-index keeps the old chunks
            vectors = await self.embed_documents(
                [embedding_text(c.heading_path, c.content) for c in chunks]
            )
            await self._replace_chunks(document_id, row.content_hash, chunks, vectors)
        except Exception as exc:
            logger.exception("Indexing document %s failed", document_id)
            reason = (
                str(exc) if isinstance(exc, ParseError) else f"Indexing error: {type(exc).__name__}"
            )
            async with self.engine.begin() as conn:
                await conn.execute(
                    text(
                        f"UPDATE {s}.documents SET status = 'failed', error = :error, "
                        "updated_at = now() WHERE id = :id AND content_hash = :hash"
                    ),
                    {"id": document_id, "error": reason, "hash": row.content_hash},
                )

    async def _replace_chunks(
        self,
        document_id: UUID,
        content_hash: str,
        chunks: list[ParsedChunk],
        vectors: list[list[float]],
    ) -> None:
        s = self.schema
        terms = await asyncio.to_thread(
            lambda: [term_frequencies(embedding_text(c.heading_path, c.content)) for c in chunks]
        )
        async with self.engine.begin() as conn:
            current = (
                await conn.execute(
                    text(f"SELECT content_hash FROM {s}.documents WHERE id = :id FOR UPDATE"),
                    {"id": document_id},
                )
            ).scalar_one_or_none()
            if current != content_hash:
                return  # deleted or re-uploaded while embedding
            await conn.execute(
                text(f"DELETE FROM {s}.chunks WHERE document_id = :id"), {"id": document_id}
            )
            term_rows: list[dict] = []
            for chunk, vector, frequencies in zip(chunks, vectors, terms, strict=True):
                chunk_id = (
                    await conn.execute(
                        text(
                            f"INSERT INTO {s}.chunks (document_id, ordinal, heading_path, content, "
                            "token_count, embedding, embedding_model) VALUES (:document_id, "
                            ":ordinal, :heading_path, :content, :token_count, "
                            "CAST(CAST(:embedding AS text) AS vector), :model) RETURNING id"
                        ),
                        {
                            "document_id": document_id,
                            "ordinal": chunk.ordinal,
                            "heading_path": chunk.heading_path,
                            "content": chunk.content,
                            "token_count": sum(frequencies.values()),
                            "embedding": to_vector_literal(vector),
                            "model": self.model,
                        },
                    )
                ).scalar_one()
                term_rows.extend(
                    {"chunk_id": chunk_id, "term": term, "tf": tf}
                    for term, tf in frequencies.items()
                )
            if term_rows:
                await conn.execute(
                    text(
                        f"INSERT INTO {s}.chunk_terms (chunk_id, term, tf) "
                        "VALUES (:chunk_id, :term, :tf)"
                    ),
                    term_rows,
                )
            await conn.execute(
                text(
                    f"UPDATE {s}.documents SET status = 'ready', error = NULL, "
                    "updated_at = now() WHERE id = :id"
                ),
                {"id": document_id},
            )

    async def resume_processing(self) -> None:
        """Re-run documents stuck in 'processing' (service stopped midway)."""
        async with self.engine.connect() as conn:
            ids = (
                await conn.execute(
                    text(f"SELECT id FROM {self.schema}.documents WHERE status = 'processing'")
                )
            ).scalars()
            pending = list(ids)
        for document_id in pending:
            await self.index_document(document_id)
