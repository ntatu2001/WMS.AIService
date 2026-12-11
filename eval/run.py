"""Measure retrieval recall@6: python -m eval.run [eval/questions.jsonl]

Each question line is one JSON object:
{"question": "...", "document": "<external_id>", "evidence": "<text the chunk must contain>"}
`evidence` is a short phrase copied verbatim from the document; a hit is a chunk of that
document containing it.
"""

import asyncio
import json
import sys
import unicodedata
from pathlib import Path

import voyageai
from sqlalchemy import text

from app.core.config import get_settings
from app.core.db import create_engine
from app.rag.retriever import Retriever

CONFIGS = [("vector", False), ("bm25", False), ("hybrid", False), ("hybrid", True)]


def normalize(value: str) -> str:
    return " ".join(unicodedata.normalize("NFC", value).lower().split())


async def main(path: Path) -> None:
    questions = [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()]
    settings = get_settings()
    engine = create_engine(settings)
    voyage = voyageai.AsyncClient(api_key=settings.voyage_api_key, max_retries=5, timeout=60)
    retriever = Retriever(engine, voyage, settings)
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(f"SELECT id, external_id FROM {settings.db_schema}.documents")
        )
        documents = {row.id: row.external_id for row in rows}
    if unknown := {q["document"] for q in questions} - set(documents.values()):
        raise SystemExit(f"Documents not indexed yet: {', '.join(sorted(unknown))}")

    for mode, rerank in CONFIGS:
        misses = []
        for q in questions:
            chunks = await retriever.retrieve(q["question"], mode=mode, rerank=rerank)
            evidence = normalize(q["evidence"])
            if not any(
                documents[c.document_id] == q["document"] and evidence in normalize(c.content)
                for c in chunks
            ):
                misses.append(q["question"])
        recall = 1 - len(misses) / len(questions)
        print(f"{mode:7} rerank={rerank!s:5} recall@6 = {recall:.3f} ({len(questions)} questions)")
        for question in misses:
            print(f"    missed: {question}")
    await engine.dispose()


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main(Path(sys.argv[1] if len(sys.argv) > 1 else "eval/questions.jsonl")))
