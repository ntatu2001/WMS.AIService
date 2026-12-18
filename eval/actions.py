"""Check which tool the model picks first: python -m eval.actions [eval/action_questions.jsonl]

Sends each question to the real model with the same system prompt and the tool list of the given
roles, and looks at the tools it calls in its first reply. Nothing is executed and no database
is needed, only ANTHROPIC_API_KEY.

Each line is one JSON object:
{"question": "...", "roles": ["Manager"], "expect": {...}}
`expect` can hold:
  "tool" + "input": a call to that tool whose input contains these values
  "any_of": at least one of these tools is called (use for a lookup that must come first)
  "none_of": none of these tools is called
"""

import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

import anthropic

from app.agent.graph import MAX_TOKENS
from app.agent.prompts import SYSTEM_PROMPT
from app.api.v1.chat import VIETNAM, build_messages
from app.core.config import get_settings
from app.core.security import User
from app.rag.tools import tools_for


def check(expect: dict, calls: list[tuple[str, dict]]) -> str | None:
    """Return why the calls do not meet `expect`, or None when they do."""
    names = [name for name, _ in calls]
    if tool := expect.get("tool"):
        wanted = expect.get("input", {})
        if not any(n == tool and wanted.items() <= i.items() for n, i in calls):
            return f"expected {tool} {wanted}, got {calls}"
    if any_of := expect.get("any_of"):
        if not set(names) & set(any_of):
            return f"expected one of {any_of}, got {names}"
    if forbidden := set(expect.get("none_of", [])) & set(names):
        return f"must not call {sorted(forbidden)}, got {names}"
    return None


async def first_calls(client, model: str, case: dict) -> list[tuple[str, dict]]:
    user = User(id="eval", roles=frozenset(case["roles"]))
    message = await client.messages.create(
        model=model,
        max_tokens=MAX_TOKENS,
        system=SYSTEM_PROMPT,
        tools=tools_for(user),
        messages=build_messages([], case["question"], datetime.now(VIETNAM)),
    )
    return [(b.name, dict(b.input)) for b in message.content if b.type == "tool_use"]


async def main(path: Path) -> None:
    cases = [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()]
    settings = get_settings()
    client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)
    failures = 0
    for case in cases:
        calls = await first_calls(client, settings.anthropic_model, case)
        problem = check(case["expect"], calls)
        failures += problem is not None
        print(f"{'FAIL' if problem else 'ok  '} {case['question']}")
        if problem:
            print(f"     {problem}")
    print(f"{len(cases) - failures}/{len(cases)} passed")
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1] if len(sys.argv) > 1 else "eval/action_questions.jsonl")))
