import asyncio
import logging
from contextlib import asynccontextmanager

import httpx
import voyageai
from anthropic import AsyncAnthropic
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from app.agent.graph import build_graph
from app.api.v1 import actions, chat, conversations, ingestion
from app.core.config import Settings, get_settings
from app.core.db import create_engine
from app.rag.indexer import Indexer
from app.rag.retriever import Retriever

logger = logging.getLogger(__name__)


async def _resume(indexer: Indexer) -> None:
    try:
        await indexer.resume_processing()
    except Exception:
        logger.exception("Could not resume unfinished documents")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings: Settings = app.state.settings
    engine = create_engine(settings)
    voyage = voyageai.AsyncClient(api_key=settings.voyage_api_key, max_retries=3, timeout=60)
    anthropic = AsyncAnthropic(api_key=settings.anthropic_api_key)
    http = httpx.AsyncClient(base_url=settings.wms_api_base_url)
    retriever = Retriever(engine, voyage, settings)

    app.state.engine = engine
    app.state.indexer = Indexer(engine, voyage, settings)
    app.state.graph = build_graph(
        anthropic=anthropic, engine=engine, retriever=retriever, http=http, settings=settings
    )
    app.state.rate_limiter = chat.RateLimiter(settings.chat_rate_limit_per_minute)
    resume = asyncio.create_task(_resume(app.state.indexer))
    try:
        yield
    finally:
        resume.cancel()
        await http.aclose()
        await anthropic.close()
        await engine.dispose()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    app = FastAPI(title="WMS AI Service", lifespan=lifespan)
    app.state.settings = settings
    app.dependency_overrides[get_settings] = lambda: settings
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    for router in (chat.router, conversations.router, ingestion.router, actions.router):
        app.include_router(router, prefix="/api/v1")

    @app.get("/health")
    async def health(request: Request):
        try:
            async with request.app.state.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception as exc:
            logger.warning("Health check: cannot connect to the database (%s)", type(exc).__name__)
            raise HTTPException(503, "Cannot connect to the database.") from exc
        return {"status": "ok"}

    return app


def __getattr__(name: str):
    # `uvicorn app.main:app` still works, and importing the module needs no environment variables
    if name == "app":
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)
