"""Router -> Tools -> Answer."""

import asyncio
from typing import Any, TypedDict

import httpx
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from sqlalchemy.ext.asyncio import AsyncEngine

from app.agent.prompts import (
    REFUSAL_MESSAGE,
    SYSTEM_PROMPT,
    TOOL_LIMIT_MESSAGE,
    TRUNCATED_MESSAGE,
)
from app.core.config import Settings
from app.core.security import User
from app.rag.retriever import Retriever
from app.rag.tools import ToolContext, execute_tool, tools_for

MAX_TOOL_ROUNDS = 5
MAX_TOKENS = 4096


class AgentState(TypedDict):
    messages: list[Any]
    user: User
    tool_rounds: int
    sources: list[dict]
    actions: list[dict]
    usage: dict[str, int]
    stop_reason: str | None


def initial_state(messages: list[Any], user: User) -> AgentState:
    return AgentState(
        messages=messages,
        user=user,
        tool_rounds=0,
        sources=[],
        actions=[],
        usage={"input_tokens": 0, "output_tokens": 0},
        stop_reason=None,
    )


def _register_source(sources: list[dict], citation) -> dict:
    """Number sources by first appearance; the same document chunk keeps its number."""
    source = getattr(citation, "source", "")
    cited_text = getattr(citation, "cited_text", "")
    entry = next((s for s in sources if s["source"] == source), None)
    if entry is None:
        entry = {
            "index": len(sources) + 1,
            "title": getattr(citation, "title", None) or source,
            "source": source,
            "citedText": cited_text,
        }
        sources.append(entry)
    return {**entry, "citedText": cited_text}


def _documents_read(messages: list[Any]) -> bool:
    """True if the model has called search_documents in this turn, including this round."""
    for message in messages:
        content = message["content"]
        if message["role"] != "assistant" or isinstance(content, str):
            continue
        if any(b.type == "tool_use" and b.name == "search_documents" for b in content):
            return True
    return False


def build_graph(
    *,
    anthropic,
    engine: AsyncEngine,
    retriever: Retriever,
    http: httpx.AsyncClient,
    settings: Settings,
):
    async def call_model(state: AgentState) -> dict:
        writer = get_stream_writer()
        sources = list(state["sources"])
        request: dict[str, Any] = {}
        if state["tool_rounds"] >= MAX_TOOL_ROUNDS:
            # Keep tools/system unchanged within a turn, only forbid further calls
            request["tool_choice"] = {"type": "none"}

        async with anthropic.messages.stream(
            model=settings.anthropic_model,
            max_tokens=MAX_TOKENS,
            output_config={"effort": "low"},
            cache_control={"type": "ephemeral"},
            system=SYSTEM_PROMPT,
            tools=tools_for(state["user"]),
            messages=state["messages"],
            **request,
        ) as stream:
            async for event in stream:
                if event.type == "text":
                    writer({"event": "delta", "text": event.text})
                elif event.type == "citation":
                    writer({"event": "citation", **_register_source(sources, event.citation)})
            message = await stream.get_final_message()

        if message.stop_reason == "refusal":
            writer({"event": "delta", "text": REFUSAL_MESSAGE})
        elif message.stop_reason == "max_tokens":
            writer({"event": "delta", "text": TRUNCATED_MESSAGE})

        usage = message.usage
        input_tokens = (
            usage.input_tokens
            + (getattr(usage, "cache_creation_input_tokens", 0) or 0)
            + (getattr(usage, "cache_read_input_tokens", 0) or 0)
        )
        return {
            # Append content unmodified (thinking included) within a turn
            "messages": [*state["messages"], {"role": "assistant", "content": message.content}],
            "sources": sources,
            "usage": {
                "input_tokens": state["usage"]["input_tokens"] + input_tokens,
                "output_tokens": state["usage"]["output_tokens"] + usage.output_tokens,
            },
            "stop_reason": message.stop_reason,
        }

    async def run_tools(state: AgentState) -> dict:
        writer = get_stream_writer()
        ctx = ToolContext(user=state["user"], engine=engine, retriever=retriever, http=http)
        calls = [b for b in state["messages"][-1]["content"] if b.type == "tool_use"]
        ctx.documents_read = _documents_read(state["messages"])
        for call in calls:
            writer({"event": "status", "tool": call.name})
        outputs = await asyncio.gather(*(execute_tool(c.name, c.input, ctx) for c in calls))
        content: list[dict] = [
            {
                "type": "tool_result",
                "tool_use_id": call.id,
                "content": output,
                "is_error": is_error,
            }
            for call, (output, is_error) in zip(calls, outputs, strict=True)
        ]
        for action in ctx.ui_actions:
            writer({"event": "ui_action", **action})
        rounds = state["tool_rounds"] + 1
        if rounds >= MAX_TOOL_ROUNDS:
            content.append({"type": "text", "text": TOOL_LIMIT_MESSAGE})
        return {
            "messages": [*state["messages"], {"role": "user", "content": content}],
            "tool_rounds": rounds,
            "actions": [*state["actions"], *ctx.ui_actions],
        }

    def next_step(state: AgentState) -> str:
        # Other stop reasons (refusal, max_tokens) must not run a half-written tool call
        if state["stop_reason"] == "tool_use" and state["tool_rounds"] < MAX_TOOL_ROUNDS:
            return "tools"
        return END

    builder = StateGraph(AgentState)
    builder.add_node("router", call_model)
    builder.add_node("tools", run_tools)
    builder.add_node("answer", call_model)
    builder.add_edge(START, "router")
    builder.add_conditional_edges("router", next_step, ["tools", END])
    builder.add_edge("tools", "answer")
    builder.add_conditional_edges("answer", next_step, ["tools", END])
    return builder.compile()
