"""Tools for Claude: documents, receipt/issue orders (read-only SQL), stock (backend API)."""

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal

from pydantic import Field, ValidationError, field_validator

from app.core.security import User, allowed_warehouses
from app.rag.parser import split_paragraphs
from app.rag.tool_base import (
    MAX_ROWS,
    MAX_STATISTIC_ROWS,
    PRIVILEGED,
    UNITS,
    Args,
    Tool,
    ToolContext,
    ToolError,
    api_get,
    cap,
    like,
    page,
    query,
    segment,
    where,
)
from app.rag.ui_tools import UI_TOOLS
from app.rag.warehouse_tools import WAREHOUSE_TOOLS

logger = logging.getLogger(__name__)

Status = Literal["Pending", "Suspended", "InProgress", "Done", "Cancelled"]
Kind = Literal["receipt", "issue"]


# ---------- Arguments ----------


class SearchDocumentsArgs(Args):
    query: str = Field(min_length=1, max_length=500, description="Search query")


class _OrderFilters(Args):
    kind: Kind = Field(description="receipt = goods receipt order, issue = goods issue order")
    order_id: str | None = Field(None, description="Order ID (partial match)")
    purchase_order: str | None = Field(None, description="PO number")
    lot_number: str | None = Field(None, description="Lot number")
    partner: str | None = Field(
        None, description="Supplier (receipts) or customer (issues): name or ID"
    )
    material: str | None = Field(None, description="Material name or ID")
    warehouse: str | None = Field(None, description="Warehouse name or ID")
    status: list[Status] | None = Field(None, description="One or more statuses")
    from_date: date | None = Field(None, description="From date (YYYY-MM-DD)")
    to_date: date | None = Field(None, description="To date, inclusive (YYYY-MM-DD)")

    @field_validator("status", mode="before")
    @classmethod
    def _one_status(cls, value):
        return [value] if isinstance(value, str) else value


class SearchOrdersArgs(_OrderFilters):
    limit: int = Field(20, ge=1, le=MAX_ROWS)


class OrderStatisticsArgs(_OrderFilters):
    group_by: Literal["material", "partner", "warehouse", "month", "status"]


class OrderDetailArgs(Args):
    kind: Kind
    order_id: str = Field(min_length=1, description="Exact order ID")


class FindMaterialArgs(Args):
    name: str = Field(min_length=1, description="Part of the material name or ID")


class MaterialStockArgs(Args):
    material_id: str = Field(min_length=1, max_length=100, description="Material ID")


class LotStockArgs(Args):
    lot_number: str = Field(min_length=1, max_length=100, description="Lot number")


# ---------- SQL ----------


@dataclass(frozen=True)
class _OrderSpec:
    orders: str
    entries: str
    id: str
    date: str
    status: str
    quantity: str
    partners: str
    partner_id: str
    partner_name: str


SPECS: dict[str, _OrderSpec] = {
    "receipt": _OrderSpec(
        orders='"InventoryReceipts"',
        entries='"InventoryReceiptEntries"',
        id='"InventoryReceiptId"',
        date='"ReceiptDate"',
        status='"ReceiptStatus"',
        quantity='"ImportedQuantity"',
        partners='"Suppliers"',
        partner_id='"SupplierId"',
        partner_name='"SupplierName"',
    ),
    "issue": _OrderSpec(
        orders='"InventoryIssues"',
        entries='"InventoryIssueEntries"',
        id='"InventoryIssueId"',
        date='"IssueDate"',
        status='"IssueStatus"',
        quantity='"RequestedQuantity"',
        partners='"Customers"',
        partner_id='"CustomerId"',
        partner_name='"CustomerName"',
    ),
}

# Grouping columns of order_statistics: only taken from this fixed list
GROUP_COLUMNS = {
    "material": None,
    "partner": "p.{partner_name}",
    "warehouse": 'w."WarehouseName"',
    "month": "to_char(o.{date}, 'YYYY-MM')",
    "status": "o.{status}",
}


def _joins(spec: _OrderSpec) -> str:
    return (
        f"LEFT JOIN {spec.partners} p ON p.{spec.partner_id} = o.{spec.partner_id} "
        'LEFT JOIN "Warehouses" w ON w."WarehouseId" = o."WarehouseId" '
    )


def build_filters(
    args: _OrderFilters, warehouses: list[str] | None
) -> tuple[list[str], list[str], dict[str, Any]]:
    """Return (conditions on orders, conditions on order lines `e`, parameters)."""
    spec = SPECS[args.kind]
    order_where: list[str] = []
    entry_where: list[str] = []
    params: dict[str, Any] = {}

    if args.order_id:
        order_where.append(f"o.{spec.id} ILIKE :order_id")
        params["order_id"] = like(args.order_id)
    if args.partner:
        order_where.append(
            f"(p.{spec.partner_name} ILIKE :partner OR o.{spec.partner_id} ILIKE :partner)"
        )
        params["partner"] = like(args.partner)
    if args.warehouse:
        order_where.append(
            '(w."WarehouseName" ILIKE :warehouse OR o."WarehouseId" ILIKE :warehouse)'
        )
        params["warehouse"] = like(args.warehouse)
    if args.status:
        order_where.append(f"o.{spec.status} = ANY(CAST(:status AS text[]))")
        params["status"] = list(args.status)
    if args.from_date:
        order_where.append(f"o.{spec.date} >= :from_date")
        params["from_date"] = datetime.combine(args.from_date, datetime.min.time())
    if args.to_date:
        order_where.append(f"o.{spec.date} < :to_date")
        params["to_date"] = datetime.combine(args.to_date, datetime.min.time()) + timedelta(days=1)
    if warehouses is not None:
        order_where.append('o."WarehouseId" = ANY(CAST(:allowed AS text[]))')
        params["allowed"] = warehouses

    if args.purchase_order:
        entry_where.append('e."PurchaseOrderNumber" ILIKE :purchase_order')
        params["purchase_order"] = like(args.purchase_order)
    if args.material:
        entry_where.append(
            '(e."MaterialId" ILIKE :material OR e."MaterialName" ILIKE :material '
            'OR EXISTS (SELECT 1 FROM "Materials" mf WHERE mf."MaterialId" = e."MaterialId" '
            'AND mf."MaterialName" ILIKE :material))'
        )
        params["material"] = like(args.material)
    if args.lot_number:
        if args.kind == "receipt":
            entry_where.append('e."LotNumber" ILIKE :lot_number')
        else:
            entry_where.append(
                'EXISTS (SELECT 1 FROM "IssueLots" lf WHERE lf."InventoryIssueEntryId" = '
                'e."InventoryIssueEntryId" AND lf."MaterialLotId" ILIKE :lot_number)'
            )
        params["lot_number"] = like(args.lot_number)
    return order_where, entry_where, params


def _order_header(spec: _OrderSpec) -> str:
    return (
        f"SELECT o.{spec.id} AS order_id, o.{spec.date} AS order_date, o.{spec.status} AS status, "
        f'p.{spec.partner_name} AS partner, w."WarehouseName" AS warehouse, '
        'emp."EmployeeName" AS employee '
        f"FROM {spec.orders} o {_joins(spec)}"
        'LEFT JOIN "Employees" emp ON emp."EmployeeId" = o."EmployeeId" '
    )


async def search_orders(ctx: ToolContext, args: SearchOrdersArgs) -> dict:
    spec = SPECS[args.kind]
    order_where, entry_where, params = build_filters(args, allowed_warehouses(ctx.user))
    if entry_where:
        order_where.append(
            f"EXISTS (SELECT 1 FROM {spec.entries} e WHERE e.{spec.id} = o.{spec.id} "
            f"AND {' AND '.join(entry_where)})"
        )
    sql = (
        f"{_order_header(spec)}{where(order_where)}"
        f"ORDER BY o.{spec.date} DESC, o.{spec.id} LIMIT :limit"
    )
    [rows] = await query(ctx, (sql, {**params, "limit": args.limit + 1}))
    return page(rows, args.limit)


async def get_order_detail(ctx: ToolContext, args: OrderDetailArgs) -> dict:
    spec = SPECS[args.kind]
    params: dict[str, Any] = {"order_id": args.order_id}
    conditions = [f"o.{spec.id} = :order_id"]
    if (warehouses := allowed_warehouses(ctx.user)) is not None:
        conditions.append('o."WarehouseId" = ANY(CAST(:allowed AS text[]))')
        params["allowed"] = warehouses
    header_sql = f"{_order_header(spec)}{where(conditions)}"

    if args.kind == "receipt":
        entry_id = '"InventoryReceiptEntryId"'
        lot_columns = 'e."LotNumber" AS lot_number'
        lot_join = ""
    else:
        entry_id = '"InventoryIssueEntryId"'
        lot_columns = 'l."MaterialLotId" AS lot_number, l."LotStatus" AS lot_status'
        lot_join = f'LEFT JOIN "IssueLots" l ON l.{entry_id} = e.{entry_id} '
    entries_sql = (
        'SELECT e."MaterialId" AS material_id, '
        'COALESCE(m."MaterialName", e."MaterialName") AS material_name, u.unit, '
        f'e.{spec.quantity} AS quantity, e."PurchaseOrderNumber" AS purchase_order, '
        f'e."Note" AS note, {lot_columns} '
        f"FROM {spec.entries} e {lot_join}"
        'LEFT JOIN "Materials" m ON m."MaterialId" = e."MaterialId" '
        f'LEFT JOIN {UNITS} u ON u."MaterialId" = e."MaterialId" '
        f"WHERE e.{spec.id} = :order_id ORDER BY e.{entry_id} LIMIT {MAX_STATISTIC_ROWS + 1}"
    )
    header, entries = await query(
        ctx, (header_sql, params), (entries_sql, {"order_id": args.order_id})
    )
    # Return no lines if the order does not exist or is outside the allowed warehouses
    if not header:
        raise ToolError(f"Order {args.order_id} not found.")
    lines = page(entries, MAX_STATISTIC_ROWS)
    return {"order": header[0], "entries": lines["rows"], "truncated": lines["truncated"]}


async def order_statistics(ctx: ToolContext, args: OrderStatisticsArgs) -> dict:
    spec = SPECS[args.kind]
    order_where, entry_where, params = build_filters(args, allowed_warehouses(ctx.user))
    group = GROUP_COLUMNS[args.group_by]
    group_select = ""
    group_by = 'e."MaterialId", COALESCE(m."MaterialName", e."MaterialName"), u.unit'
    if group:
        column = group.format(**spec.__dict__)
        group_select = f"{column} AS {args.group_by}, "
        group_by = f"{column}, {group_by}"
    # Always group by material too: quantities in different units cannot be added
    sql = (
        f'SELECT {group_select}e."MaterialId" AS material_id, '
        'COALESCE(m."MaterialName", e."MaterialName") AS material_name, u.unit, '
        f"count(DISTINCT o.{spec.id}) AS order_count, sum(e.{spec.quantity}) AS total_quantity "
        f"FROM {spec.orders} o JOIN {spec.entries} e ON e.{spec.id} = o.{spec.id} "
        f"{_joins(spec)}"
        'LEFT JOIN "Materials" m ON m."MaterialId" = e."MaterialId" '
        f'LEFT JOIN {UNITS} u ON u."MaterialId" = e."MaterialId" '
        f"{where(order_where + entry_where)}"
        f"GROUP BY {group_by} ORDER BY total_quantity DESC LIMIT :limit"
    )
    # Count orders separately: summing per-material order_count counts an order several times
    key_select = f"{column} AS {args.group_by}, " if group else ""
    key_group = f"GROUP BY {column} ORDER BY {column} " if group else ""
    totals_sql = (
        f"SELECT {key_select}count(DISTINCT o.{spec.id}) AS order_count "
        f"FROM {spec.orders} o LEFT JOIN {spec.entries} e ON e.{spec.id} = o.{spec.id} "
        f"{_joins(spec)}{where(order_where + entry_where)}{key_group}LIMIT :limit"
    )
    params = {**params, "limit": MAX_STATISTIC_ROWS + 1}
    rows, totals = await query(ctx, (sql, params), (totals_sql, params))
    meaning = "received quantity" if args.kind == "receipt" else "requested issue quantity"
    return {
        "total_quantity_means": meaning,
        "order_totals": totals[:MAX_STATISTIC_ROWS],
        **page(rows, MAX_STATISTIC_ROWS),
    }


async def find_material(ctx: ToolContext, args: FindMaterialArgs) -> dict:
    sql = (
        'SELECT m."MaterialId" AS material_id, m."MaterialName" AS material_name, u.unit '
        f'FROM "Materials" m LEFT JOIN {UNITS} u ON u."MaterialId" = m."MaterialId" '
        'WHERE m."MaterialName" ILIKE :name OR m."MaterialId" ILIKE :name '
        'ORDER BY m."MaterialName" LIMIT 21'
    )
    [rows] = await query(ctx, (sql, {"name": like(args.name)}))
    return page(rows, 20)


# ---------- Stock API ----------


async def get_stock_by_material(ctx: ToolContext, args: MaterialStockArgs) -> dict:
    path = f"MaterialLot/GetMaterialLotsByMaterialId/{segment(args.material_id)}"
    return cap(await api_get(ctx, path))


async def get_lot_stock(ctx: ToolContext, args: LotStockArgs) -> dict:
    lot = segment(args.lot_number)
    quantity, sublots = await asyncio.gather(
        api_get(ctx, f"MaterialLot/GetQuantityByMaterialLotId/{lot}"),
        api_get(ctx, f"MaterialSubLot/GetMaterialSubLotsByLotNumber/{lot}"),
    )
    return {"quantity": quantity, "sublots": cap(sublots)}


# ---------- Documents ----------


async def search_documents(ctx: ToolContext, args: SearchDocumentsArgs) -> list[dict]:
    chunks = await ctx.retriever.retrieve(args.query)
    if not chunks:
        return [{"type": "text", "text": "No matching document passage was found."}]
    # A tool_result with search_result may hold only search_result blocks, all with citations
    return [
        {
            "type": "search_result",
            "source": f"doc:{c.document_id}#{c.ordinal}",
            "title": f"{c.title} › {c.heading_path}" if c.heading_path else c.title,
            "content": [{"type": "text", "text": p} for p in split_paragraphs(c.content)],
            "citations": {"enabled": True},
        }
        for c in chunks
    ]


# ---------- Registry ----------


TOOLS: dict[str, Tool] = {
    tool.name: tool
    for tool in (
        Tool(
            "search_documents",
            "Search internal documents (processes, rules, warehouse guides). "
            "Use for every question about how to do something or about rules.",
            SearchDocumentsArgs,
            search_documents,
        ),
        Tool(
            "search_orders",
            "List receipt or issue orders matching the filters, newest first.",
            SearchOrdersArgs,
            search_orders,
            PRIVILEGED,
        ),
        Tool(
            "get_order_detail",
            "Show one order in detail: lines, quantities, PO, lots.",
            OrderDetailArgs,
            get_order_detail,
            PRIVILEGED,
        ),
        Tool(
            "order_statistics",
            "Summarize order counts and received/issued quantities by group. `order_totals` is "
            "the number of orders per group (use it for how-many-orders questions); `rows` holds "
            "quantities per material, so do not add up the order_count of those rows.",
            OrderStatisticsArgs,
            order_statistics,
            PRIVILEGED,
        ),
        Tool(
            "find_material",
            "Find material IDs by name. Call before get_stock_by_material "
            "if only the name is known.",
            FindMaterialArgs,
            find_material,
            PRIVILEGED,
        ),
        Tool(
            "get_stock_by_material",
            "Current stock of one material, by lot.",
            MaterialStockArgs,
            get_stock_by_material,
            PRIVILEGED,
        ),
        Tool(
            "get_lot_stock",
            "Stock quantity and storage locations of one lot.",
            LotStockArgs,
            get_lot_stock,
            PRIVILEGED,
        ),
        *WAREHOUSE_TOOLS,
        *UI_TOOLS,
    )
}


def _allowed(tool: Tool, user: User) -> bool:
    return tool.roles is None or user.has_any_role(*tool.roles)


def tools_for(user: User) -> list[dict]:
    return [
        {"name": t.name, "description": t.description, "input_schema": t.args.model_json_schema()}
        for t in TOOLS.values()
        if _allowed(t, user)
    ]


async def execute_tool(name: str, raw_input: Any, ctx: ToolContext) -> tuple[Any, bool]:
    """Return (tool_result content, is_error)."""
    tool = TOOLS.get(name)
    if tool is None or not _allowed(tool, ctx.user):
        return "You do not have permission to use this tool.", True
    try:
        args = tool.args.model_validate(raw_input)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors(include_url=False)
        )
        return f"Invalid arguments: {problems}", True
    try:
        result = await tool.handler(ctx, args)
    except ToolError as exc:
        return str(exc), True
    except Exception:
        # Do not log the input or token
        logger.exception("Tool %s failed", name)
        return "The tool failed while reading data.", True
    if name == "search_documents":
        return result, False
    return json.dumps(result, ensure_ascii=False, default=str), False
