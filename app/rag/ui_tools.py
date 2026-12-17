"""Tools that ask the web app to do something (UI actions).

A handler only validates the request and queues an action on the context. The graph streams it
to the browser as a `ui_action` event; the browser executes it with the user's own session.
"""

from typing import Literal

from app.rag.tool_base import PRIVILEGED, Args, Tool, ToolContext, ToolError, queue_action

# Route key -> (path, roles allowed to open it, None = any signed-in user). Mirrors menuConfig.js
ROUTES: dict[str, tuple[str, tuple[str, ...] | None]] = {
    "dashboard": ("/dashboard", ("Admin",)),
    "storage": ("/storage", PRIVILEGED),
    "goodreceipt": ("/goodreceipt", None),
    "goodissue": ("/goodissue", None),
    "inventory": ("/inventory", None),
    "history": ("/history", PRIVILEGED),
    "catalogue": ("/catalogue", PRIVILEGED),
}

Screen = Literal[
    "dashboard", "storage", "goodreceipt", "goodissue", "inventory", "history", "catalogue"
]


class NavigateArgs(Args):
    screen: Screen


async def navigate(ctx: ToolContext, args: NavigateArgs) -> dict:
    path, roles = ROUTES[args.screen]
    if roles is not None and not ctx.user.has_any_role(*roles):
        raise ToolError("The user's account cannot open this screen.")
    queue_action(ctx, "navigate", {"path": path}, f"Open the {args.screen} screen")
    return {"status": "shown_to_user", "screen": args.screen}


UI_TOOLS: tuple[Tool, ...] = (
    Tool(
        "navigate",
        "Open a screen of the web app for the user. Use only when the user asks to go to or "
        "open a screen. Screens: dashboard (overview), storage (locations), goodreceipt "
        "(receipts), goodissue (issues), inventory (stock takes and adjustments), history "
        "(movement history), catalogue (materials, customers, suppliers).",
        NavigateArgs,
        navigate,
    ),
)
