from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from app.agent.graph import MAX_TOOL_ROUNDS, build_graph, initial_state
from app.agent.prompts import REFUSAL_MESSAGE
from app.rag.retriever import Chunk
from app.rag.tools import ToolContext, execute_tool, like, tools_for

from .conftest import FakeAnthropic, reply, text_block, tool_use, user


class FakeRetriever:
    async def retrieve(self, query):
        return [Chunk(1, uuid4(), 0, "Process", "Stock take", "Step one.\n\nStep two.")]


def graph_for(llm, settings, http=None):
    return build_graph(
        anthropic=llm, engine=None, retriever=FakeRetriever(), http=http, settings=settings
    )


async def run(graph, roles=("Staff",)):
    events, final = [], {}
    state = initial_state([{"role": "user", "content": "ask"}], user(*roles))
    async for mode, chunk in graph.astream(state, stream_mode=["custom", "values"]):
        if mode == "custom":
            events.append(chunk)
        else:
            final = chunk
    return events, final


def test_staff_only_gets_document_search():
    assert [t["name"] for t in tools_for(user("Staff"))] == ["search_documents", "navigate"]
    assert len(tools_for(user("Manager"))) == 23
    assert len(tools_for(user("Admin"))) == 23


def test_tool_schemas_forbid_extra_fields():
    for tool in tools_for(user("Admin")):
        assert tool["input_schema"]["additionalProperties"] is False, tool["name"]


async def test_role_is_checked_again_at_execution():
    ctx = ToolContext(user=user("Staff"), engine=None, retriever=None, http=None)
    output, is_error = await execute_tool("search_orders", {"kind": "receipt"}, ctx)
    assert is_error and "permission" in output


@pytest.mark.parametrize(
    "name, arguments",
    [
        ("search_orders", {"kind": "transfer"}),
        ("search_orders", {"kind": "receipt", "limit": 500}),
        ("search_orders", {"kind": "receipt", "sql": "drop table"}),
        ("order_statistics", {"kind": "receipt", "group_by": "id; drop"}),
    ],
)
async def test_invalid_arguments_are_reported(name, arguments):
    ctx = ToolContext(user=user("Admin"), engine=None, retriever=None, http=None)
    output, is_error = await execute_tool(name, arguments, ctx)
    assert is_error and "Invalid" in output


async def test_tool_call_then_answer_with_citation(settings):
    citation = SimpleNamespace(
        source="doc:x#0", title="Process › Stock take", cited_text="Step one."
    )
    llm = FakeAnthropic(
        reply(tool_use("search_documents", {"query": "stock take"}), stop_reason="tool_use"),
        reply(text_block("There are two steps."), citations=[citation]),
    )
    events, final = await run(graph_for(llm, settings))

    assert [e["event"] for e in events] == ["status", "delta", "citation"]
    assert events[-1]["index"] == 1 and events[-1]["citedText"] == "Step one."
    result = llm.requests[1]["messages"][-1]["content"][0]
    assert result["type"] == "tool_result" and result["is_error"] is False
    assert [b["type"] for b in result["content"]] == ["search_result"]
    assert [p["text"] for p in result["content"][0]["content"]] == ["Step one.", "Step two."]
    assert final["usage"] == {"input_tokens": 24, "output_tokens": 10}
    assert final["sources"][0]["source"] == "doc:x#0"


async def test_parallel_tool_results_go_in_one_message(settings):
    llm = FakeAnthropic(
        reply(
            tool_use("search_documents", {"query": "a"}, "t1"),
            tool_use("search_orders", {"kind": "receipt"}, "t2"),
            stop_reason="tool_use",
        ),
        reply(text_block("xong")),
    )
    await run(graph_for(llm, settings))
    content = llm.requests[1]["messages"][-1]["content"]
    assert [(c["tool_use_id"], c["is_error"]) for c in content] == [("t1", False), ("t2", True)]


async def test_stops_calling_tools_after_five_rounds(settings):
    looping = reply(tool_use("search_documents", {"query": "a"}), stop_reason="tool_use")
    llm = FakeAnthropic(looping)
    _, final = await run(graph_for(llm, settings))

    assert len(llm.requests) == MAX_TOOL_ROUNDS + 1
    assert final["tool_rounds"] == MAX_TOOL_ROUNDS
    assert "tool_choice" not in llm.requests[-2]
    assert llm.requests[-1]["tool_choice"] == {"type": "none"}
    assert llm.requests[-1]["tools"] == llm.requests[0]["tools"]


@pytest.mark.parametrize("stop_reason", ["refusal", "max_tokens"])
async def test_abnormal_stop_does_not_run_tools(settings, stop_reason):
    llm = FakeAnthropic(
        reply(tool_use("search_documents", {"query": "a"}), stop_reason=stop_reason)
    )
    events, _ = await run(graph_for(llm, settings))
    assert len(llm.requests) == 1
    assert [e["event"] for e in events] == ["delta"]
    if stop_reason == "refusal":
        assert events[0]["text"] == REFUSAL_MESSAGE


async def test_stock_tool_forwards_user_token_and_escapes_path():
    seen = []

    def handler(request: httpx.Request):
        seen.append((request.url.raw_path.decode(), request.headers["Authorization"]))
        return httpx.Response(400, json={"message": "Lot not found"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://wms.test/WarehouseAPI/"
    ) as http:
        ctx = ToolContext(user=user("Manager"), engine=None, retriever=None, http=http)
        output, is_error = await execute_tool(
            "get_stock_by_material", {"material_id": "a/../b?x"}, ctx
        )

    assert is_error and "400" in output
    assert seen == [
        (
            "/WarehouseAPI/MaterialLot/GetMaterialLotsByMaterialId/a%2F..%2Fb%3Fx",
            "Bearer raw-token",
        )
    ]


def test_like_escapes_wildcards():
    assert like("50%_a\\") == "%50\\%\\_a\\\\%"


async def test_location_tool_calls_backend_and_is_denied_to_staff():
    seen = []

    def handler(request: httpx.Request):
        seen.append(request.url.path)
        return httpx.Response(200, json={"warehouseId": "W1", "lotInfors": []})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://wms.test/WarehouseAPI/"
    ) as http:
        arguments = {"location_id": "W1.1.1.1.1"}
        ctx = ToolContext(user=user("Staff"), engine=None, retriever=None, http=http)
        _, is_error = await execute_tool("get_location_info", arguments, ctx)
        assert is_error and not seen

        ctx.user = user("Manager")
        output, is_error = await execute_tool("get_location_info", arguments, ctx)

    assert not is_error and '"lotInfors": []' in output
    assert seen == ["/WarehouseAPI/Location/GetInforByLocationId/W1.1.1.1.1"]


async def test_navigate_emits_ui_action(settings):
    llm = FakeAnthropic(
        reply(tool_use("navigate", {"screen": "goodreceipt"}), stop_reason="tool_use"),
        reply(text_block("Opened.")),
    )
    events, final = await run(graph_for(llm, settings))

    action = next(e for e in events if e["event"] == "ui_action")
    assert action["type"] == "navigate" and action["params"] == {"path": "/goodreceipt"}
    assert action["version"] == 1 and action["requiresConfirmation"] is False
    assert final["actions"][0]["id"] == action["id"]


async def test_navigate_respects_screen_roles():
    ctx = ToolContext(user=user("Staff"), engine=None, retriever=None, http=None)
    output, is_error = await execute_tool("navigate", {"screen": "history"}, ctx)
    assert is_error and not ctx.ui_actions

    ctx.user = user("Manager")
    _, is_error = await execute_tool("navigate", {"screen": "history"}, ctx)
    assert not is_error and ctx.ui_actions[0]["params"] == {"path": "/history"}
    _, is_error = await execute_tool("navigate", {"screen": "../admin"}, ctx)
    assert is_error


def fake_query(tables):
    """Stand-in for the read-only query helper: answers by table name in the SQL."""

    async def run_query(ctx, *statements):
        results = []
        for sql, params in statements:
            table = next(name for name in tables if f'"{name}"' in sql)
            results.append(
                [{"id": i, "name": n} for i, n in tables[table].items() if i in params["ids"]]
            )
        return results

    return run_query


@pytest.fixture
def master_data(monkeypatch):
    tables = {
        "Warehouses": {"NVL01": "Raw materials"},
        "Suppliers": {"S1": "Acme"},
        "Customers": {"C1": "Globex"},
        "Materials": {"M1": "Steel", "M2": "Copper"},
    }
    monkeypatch.setattr("app.rag.ui_tools.query", fake_query(tables))


async def test_apply_filter_checks_warehouse(master_data):
    ctx = ToolContext(user=user("Manager"), engine=None, retriever=None, http=None)
    _, is_error = await execute_tool(
        "apply_filter", {"kind": "receipt", "warehouse_id": "NOPE"}, ctx
    )
    assert is_error and not ctx.ui_actions
    _, is_error = await execute_tool("apply_filter", {"kind": "receipt"}, ctx)
    assert is_error  # needs at least one filter

    _, is_error = await execute_tool(
        "apply_filter", {"kind": "issue", "warehouse_id": "NVL01", "period": "month"}, ctx
    )
    assert not is_error
    assert ctx.ui_actions[0]["params"] == {
        "kind": "issue",
        "warehouseName": "Raw materials",
        "warehouseId": "NVL01",
        "period": "month",
    }


async def test_prefill_receipt_resolves_names_and_rejects_unknown_ids(master_data):
    ctx = ToolContext(user=user("Manager"), engine=None, retriever=None, http=None)
    arguments = {
        "warehouse_id": "NVL01",
        "partner_id": "S1",
        "lines": [{"material_id": "M1", "quantity": 5}, {"material_id": "M2", "quantity": 2.5}],
    }
    _, is_error = await execute_tool("prefill_receipt", arguments, ctx)
    assert not is_error
    action = ctx.ui_actions[0]
    assert action["type"] == "prefill_receipt" and action["requiresConfirmation"] is False
    assert action["params"]["partnerName"] == "Acme"
    assert [line["materialName"] for line in action["params"]["lines"]] == ["Steel", "Copper"]

    ctx.ui_actions.clear()
    bad = {**arguments, "lines": [{"material_id": "NOPE", "quantity": 1}]}
    output, is_error = await execute_tool("prefill_receipt", bad, ctx)
    assert is_error and "NOPE" in output and not ctx.ui_actions
    bad = {**arguments, "lines": [{"material_id": "M1", "quantity": 0}]}
    assert (await execute_tool("prefill_receipt", bad, ctx))[1]
    bad = {**arguments, "partner_id": "C1"}  # a customer is not a supplier
    assert (await execute_tool("prefill_receipt", bad, ctx))[1]


async def test_prefill_issue_uses_customers_and_is_denied_to_staff(master_data):
    ctx = ToolContext(user=user("Staff"), engine=None, retriever=None, http=None)
    arguments = {
        "warehouse_id": "NVL01",
        "partner_id": "C1",
        "lines": [{"material_id": "M1", "quantity": 1, "lot_number": "L1"}],
    }
    assert (await execute_tool("prefill_issue", arguments, ctx))[1]
    ctx.user = user("Manager")
    assert not (await execute_tool("prefill_issue", arguments, ctx))[1]
    assert ctx.ui_actions[0]["params"]["partnerName"] == "Globex"


def lot_query(lot, material="Steel"):
    """Stand-in for query(): the lot row, then the material name."""

    async def run_query(ctx, *statements):
        sql, _ = statements[0]
        if '"Materials"' in sql:
            return [[{"name": material}]]
        return [[lot] if lot else []]

    return run_query


RECEIPT_LOT = {
    "lot_id": "L1",
    "status": "InProgress",
    "quantity": 5.0,
    "material_id": "M1",
    "warehouse_id": "NVL01",
    "available": None,
}
ARGS = {"kind": "receipt", "order_id": "PN1", "lot_number": "L1", "status": "Done"}


async def test_update_lot_status_proposes_a_change_that_needs_confirmation(monkeypatch):
    monkeypatch.setattr("app.rag.ui_tools.query", lot_query(RECEIPT_LOT))
    ctx = ToolContext(user=user("Manager"), engine=None, retriever=None, http=None)
    output, is_error = await execute_tool("update_lot_status", ARGS, ctx)

    assert not is_error and "waiting_for_user_confirmation" in output
    action = ctx.ui_actions[0]
    assert action["type"] == "update_lot_status" and action["requiresConfirmation"] is True
    assert action["params"]["lotId"] == "L1" and action["params"]["status"] == "Done"
    assert (
        "InProgress to Done" in action["summary"] and "adds the lot to stock" in action["summary"]
    )


@pytest.mark.parametrize(
    "lot, arguments, expected",
    [
        (None, ARGS, "No receipt lot"),
        ({**RECEIPT_LOT, "status": "Done"}, ARGS, "Done"),
        ({**RECEIPT_LOT, "status": "Pending"}, ARGS, "Pending"),
        (RECEIPT_LOT, {**ARGS, "status": "InProgress"}, "already"),
        (
            {**RECEIPT_LOT, "available": 2.0},
            {**ARGS, "kind": "issue"},
            "Not enough stock",
        ),
    ],
)
async def test_update_lot_status_rejects_impossible_changes(monkeypatch, lot, arguments, expected):
    monkeypatch.setattr("app.rag.ui_tools.query", lot_query(lot))
    ctx = ToolContext(user=user("Admin"), engine=None, retriever=None, http=None)
    output, is_error = await execute_tool("update_lot_status", arguments, ctx)
    assert is_error and expected in output and not ctx.ui_actions


async def test_update_lot_status_is_manager_only_and_rejects_bad_status():
    ctx = ToolContext(user=user("Staff"), engine=None, retriever=None, http=None)
    assert (await execute_tool("update_lot_status", ARGS, ctx))[1]
    ctx.user = user("Manager")
    bad = {**ARGS, "status": "IsBlocked"}
    output, is_error = await execute_tool("update_lot_status", bad, ctx)
    assert is_error and "Invalid" in output


async def test_no_write_after_documents_were_read(settings, monkeypatch):
    monkeypatch.setattr("app.rag.ui_tools.query", lot_query(RECEIPT_LOT))
    llm = FakeAnthropic(
        reply(
            tool_use("search_documents", {"query": "close lots"}, "t1"),
            tool_use("update_lot_status", ARGS, "t2"),
            stop_reason="tool_use",
        ),
        reply(tool_use("update_lot_status", ARGS, "t3"), stop_reason="tool_use"),
        reply(text_block("I cannot do that.")),
    )
    events, final = await run(graph_for(llm, settings), roles=("Manager",))

    assert not [e for e in events if e["event"] == "ui_action"]
    assert final["actions"] == []
    results = [c for r in llm.requests[1:] for c in r["messages"][-1]["content"]]
    blocked = [c for c in results if c["tool_use_id"] in ("t2", "t3")]
    assert blocked and all(c["is_error"] and "Document text" in c["content"] for c in blocked)
