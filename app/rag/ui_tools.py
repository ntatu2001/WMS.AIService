"""Tools that ask the web app to do something (UI actions).

A handler only validates the request and queues an action on the context. The graph streams it
to the browser as a `ui_action` event; the browser executes it with the user's own session.
"""

import json
from typing import Literal

from pydantic import Field, model_validator

from app.core.security import allowed_warehouses
from app.rag.tool_base import (
    PRIVILEGED,
    Args,
    Tool,
    ToolContext,
    ToolError,
    query,
    queue_action,
)

Kind = Literal["receipt", "issue"]
Period = Literal["today", "week", "month", "year", "all"]
MAX_LINES = 30
# Lots in these states cannot be changed by the backend (Done is final, Pending awaits putaway)
LOCKED_LOT_STATUSES = ("Done", "Pending")
LotTarget = Literal["Done", "InProgress", "HoldOn", "Cancelled"]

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


class ApplyFilterArgs(Args):
    kind: Kind
    warehouse_id: str | None = Field(None, min_length=1, max_length=100)
    period: Period | None = Field(None, description="Time window ending today")
    lot_number: str | None = Field(None, min_length=1, max_length=100)

    @model_validator(mode="after")
    def _has_filter(self):
        if not (self.warehouse_id or self.period or self.lot_number):
            raise ValueError("give at least one filter")
        return self


class Line(Args):
    material_id: str = Field(min_length=1, max_length=100)
    quantity: float = Field(gt=0, le=1_000_000_000)
    lot_number: str | None = Field(
        None, min_length=1, max_length=100, description="Lot to issue from (issues) or new lot ID"
    )


class PrefillArgs(Args):
    warehouse_id: str = Field(min_length=1, max_length=100)
    partner_id: str | None = Field(
        None,
        min_length=1,
        max_length=100,
        description="Supplier ID (receipt) or customer ID (issue)",
    )
    lines: list[Line] = Field(min_length=1, max_length=MAX_LINES)


async def _names(ctx: ToolContext, table: str, id_col: str, name_col: str, ids: list[str]) -> dict:
    """Map each existing ID to its name. Table and columns are fixed by the callers."""
    sql = (
        f'SELECT "{id_col}" AS id, "{name_col}" AS name FROM "{table}" '
        f'WHERE "{id_col}" = ANY(CAST(:ids AS text[]))'
    )
    [rows] = await query(ctx, (sql, {"ids": ids}))
    return {row["id"]: row["name"] for row in rows}


async def _warehouse_name(ctx: ToolContext, warehouse_id: str) -> str:
    allowed = allowed_warehouses(ctx.user)
    if allowed is not None and warehouse_id not in allowed:
        raise ToolError(f"Unknown warehouse ID: {warehouse_id}")
    names = await _names(ctx, "Warehouses", "WarehouseId", "WarehouseName", [warehouse_id])
    if warehouse_id not in names:
        raise ToolError(f"Unknown warehouse ID: {warehouse_id}. Use list_warehouses.")
    return names[warehouse_id]


async def apply_filter(ctx: ToolContext, args: ApplyFilterArgs) -> dict:
    params: dict = {"kind": args.kind}
    if args.warehouse_id:
        params["warehouseName"] = await _warehouse_name(ctx, args.warehouse_id)
        params["warehouseId"] = args.warehouse_id
    if args.period:
        params["period"] = args.period
    if args.lot_number:
        params["lotNumber"] = args.lot_number
    queue_action(ctx, "apply_filter", params, f"Filter the {args.kind} list")
    return {"status": "shown_to_user", "filters": params}


def _prefill(kind: Kind, partner_table: tuple[str, str, str]):
    async def handler(ctx: ToolContext, args: PrefillArgs) -> dict:
        warehouse_name = await _warehouse_name(ctx, args.warehouse_id)
        partner_name = None
        if args.partner_id:
            partners = await _names(ctx, *partner_table, [args.partner_id])
            if args.partner_id not in partners:
                raise ToolError(f"Unknown {partner_table[0][:-1].lower()} ID: {args.partner_id}")
            partner_name = partners[args.partner_id]
        material_ids = list({line.material_id for line in args.lines})
        materials = await _names(ctx, "Materials", "MaterialId", "MaterialName", material_ids)
        if missing := [m for m in material_ids if m not in materials]:
            raise ToolError(f"Unknown material ID: {', '.join(missing)}. Use find_material.")
        params = {
            "kind": kind,
            "warehouseId": args.warehouse_id,
            "warehouseName": warehouse_name,
            "partnerId": args.partner_id,
            "partnerName": partner_name,
            "lines": [
                {
                    "materialId": line.material_id,
                    "materialName": materials[line.material_id],
                    "quantity": line.quantity,
                    "lotNumber": line.lot_number,
                }
                for line in args.lines
            ],
        }
        queue_action(
            ctx,
            f"prefill_{kind}",
            params,
            f"Prefill a {kind} for {warehouse_name} with {len(args.lines)} line(s)",
        )
        return {"status": "shown_to_user", "note": "The form is filled but not submitted."}

    return handler


class UpdateLotStatusArgs(Args):
    kind: Kind
    order_id: str = Field(min_length=1, max_length=100, description="Receipt or issue ID")
    lot_number: str = Field(min_length=1, max_length=100, description="Lot number of the line")
    status: LotTarget


_LOT_SQL = {
    "receipt": (
        'SELECT l."ReceiptLotId" AS lot_id, l."LotStatus" AS status, '
        'l."ImportedQuantity" AS quantity, e."MaterialId" AS material_id, '
        'o."WarehouseId" AS warehouse_id, NULL AS available '
        'FROM "ReceiptLots" l '
        'JOIN "InventoryReceiptEntries" e '
        'ON e."InventoryReceiptEntryId" = l."InventoryReceiptEntryId" '
        'JOIN "InventoryReceipts" o ON o."InventoryReceiptId" = e."InventoryReceiptId" '
        'WHERE o."InventoryReceiptId" = :order_id AND l."ReceiptLotId" = :lot_number'
    ),
    "issue": (
        'SELECT l."IssueLotId" AS lot_id, l."LotStatus" AS status, '
        'l."RequestedQuantity" AS quantity, e."MaterialId" AS material_id, '
        'o."WarehouseId" AS warehouse_id, ml."ExistingQuantity" AS available '
        'FROM "IssueLots" l '
        'JOIN "InventoryIssueEntries" e ON e."InventoryIssueEntryId" = l."InventoryIssueEntryId" '
        'JOIN "InventoryIssues" o ON o."InventoryIssueId" = e."InventoryIssueId" '
        'LEFT JOIN "MaterialLots" ml ON ml."LotNumber" = l."MaterialLotId" '
        'WHERE o."InventoryIssueId" = :order_id AND l."MaterialLotId" = :lot_number'
    ),
}


async def update_lot_status(ctx: ToolContext, args: UpdateLotStatusArgs) -> dict:
    """Propose a lot status change. Nothing is written: the user must confirm in the browser."""
    if ctx.documents_read:
        raise ToolError(
            "Document text was read in this turn, so it cannot lead to a change. "
            "Ask the person to repeat the request on its own."
        )
    params = {"order_id": args.order_id, "lot_number": args.lot_number}
    [rows] = await query(ctx, (_LOT_SQL[args.kind], params))
    if not rows:
        raise ToolError(f"No {args.kind} lot {args.lot_number} in order {args.order_id}.")
    if len(rows) > 1:
        raise ToolError("More than one line matches; use the order screen for this change.")
    lot = rows[0]
    allowed = allowed_warehouses(ctx.user)
    if allowed is not None and lot["warehouse_id"] not in allowed:
        raise ToolError(f"No {args.kind} lot {args.lot_number} in order {args.order_id}.")
    if lot["status"] in LOCKED_LOT_STATUSES:
        raise ToolError(f"The lot is {lot['status']}; the system does not allow changing it.")
    if lot["status"] == args.status:
        raise ToolError(f"The lot is already {args.status}.")
    if args.kind == "issue" and args.status == "Done" and (lot["available"] or 0) < lot["quantity"]:
        raise ToolError(
            f"Not enough stock: {lot['quantity']} requested, {lot['available'] or 0} available."
        )
    [materials] = await query(
        ctx,
        (
            'SELECT "MaterialName" AS name FROM "Materials" WHERE "MaterialId" = :id',
            {"id": lot["material_id"]},
        ),
    )
    material = materials[0]["name"] if materials else lot["material_id"]
    effect = ""
    if args.status == "Done":
        effect = (
            " This adds the lot to stock." if args.kind == "receipt" else " This deducts stock."
        )
    summary = (
        f"Change {args.kind} lot {args.lot_number} ({material}, quantity "
        f"{json.dumps(lot['quantity'])}) of order {args.order_id} from {lot['status']} "
        f"to {args.status}.{effect}"
    )
    queue_action(
        ctx,
        "update_lot_status",
        {
            "kind": args.kind,
            "orderId": args.order_id,
            "lotNumber": args.lot_number,
            "lotId": lot["lot_id"],
            "from": lot["status"],
            "status": args.status,
        },
        summary,
        confirm=True,
    )
    return {
        "status": "waiting_for_user_confirmation",
        "note": "Nothing has changed yet. Tell the person to confirm or cancel on the card.",
    }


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
    Tool(
        "apply_filter",
        "Open the receipt or issue management list with filters applied for the user. "
        "warehouse_id must come from list_warehouses; period is a window ending today.",
        ApplyFilterArgs,
        apply_filter,
        PRIVILEGED,
    ),
    Tool(
        "prefill_receipt",
        "Open the create-receipt form with the warehouse, supplier and material lines already "
        "filled. The user reviews and submits it; nothing is saved. IDs must come from "
        "list_warehouses and find_material. Use only when the user asks to create or prepare a "
        "receipt.",
        PrefillArgs,
        _prefill("receipt", ("Suppliers", "SupplierId", "SupplierName")),
        PRIVILEGED,
    ),
    Tool(
        "prefill_issue",
        "Open the create-issue form with the warehouse, customer and material lines already "
        "filled. For each line give the lot to issue from when known. The user reviews and "
        "submits it; nothing is saved. IDs must come from list_warehouses, find_material and "
        "find_lots. Use only when the user asks to create or prepare an issue.",
        PrefillArgs,
        _prefill("issue", ("Customers", "CustomerId", "CustomerName")),
        PRIVILEGED,
    ),
    Tool(
        "update_lot_status",
        "Propose changing the status of one receipt or issue line (lot). The person must "
        "confirm on a card before anything changes; never say it is done. Marking Done "
        "updates stock. Use only when the person directly asks for the change, after "
        "looking the line up with get_order_detail.",
        UpdateLotStatusArgs,
        update_lot_status,
        PRIVILEGED,
    ),
)
