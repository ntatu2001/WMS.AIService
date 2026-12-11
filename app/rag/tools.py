"""Tools for Claude: documents, receipt/issue orders (read-only SQL), stock (backend API)."""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.security import ADMIN, MANAGER, User, allowed_warehouses
from app.rag.parser import split_paragraphs
from app.rag.retriever import Retriever

logger = logging.getLogger(__name__)

MAX_ROWS = 50
MAX_STATISTIC_ROWS = 200
STATEMENT_TIMEOUT = "5s"
# The backend on a free plan may be asleep
API_TIMEOUT = httpx.Timeout(90.0, connect=30.0)

Status = Literal["Pending", "Suspended", "InProgress", "Done", "Cancelled"]
Kind = Literal["receipt", "issue"]


class ToolError(Exception):
    """Error whose message is safe to show the model."""


@dataclass
class ToolContext:
    user: User
    engine: AsyncEngine
    retriever: Retriever
    http: httpx.AsyncClient


# ---------- Arguments ----------


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class SearchDocumentsArgs(_Args):
    query: str = Field(min_length=1, max_length=500, description="Search query")


class _OrderFilters(_Args):
    kind: Kind = Field(description="receipt = goods receipt order, issue = goods issue order")
    order_id: str | None = Field(None, description="Order ID (partial match)")
    purchase_order: str | None = Field(None, description="PO number")
    lot_number: str | None = Field(None, description="Lot number")
    partner: str | None = Field(
        None, description="Supplier (receipts) or customer (issues): name or ID"
    )
    material: str | None = Field(None, description="Material name or ID")
    warehouse: str | None = Field(None, description="Warehouse name or ID")
    status: Status | None = None
    from_date: date | None = Field(None, description="From date (YYYY-MM-DD)")
    to_date: date | None = Field(None, description="To date, inclusive (YYYY-MM-DD)")


class SearchOrdersArgs(_OrderFilters):
    limit: int = Field(20, ge=1, le=MAX_ROWS)


class OrderStatisticsArgs(_OrderFilters):
    group_by: Literal["material", "partner", "warehouse", "month", "status"]


class OrderDetailArgs(_Args):
    kind: Kind
    order_id: str = Field(min_length=1, description="Exact order ID")


class FindMaterialArgs(_Args):
    name: str = Field(min_length=1, description="Part of the material name or ID")


class MaterialStockArgs(_Args):
    material_id: str = Field(min_length=1, max_length=100, description="Material ID")


class LotStockArgs(_Args):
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

# Units are stored in MaterialProperties
_UNITS = (
    '(SELECT "MaterialId", max(NULLIF(trim("PropertyValue"), \'None\')) AS unit '
    'FROM "MaterialProperties" WHERE "PropertyName" = \'Unit\' GROUP BY "MaterialId")'
)

# Grouping columns of order_statistics: only taken from this fixed list
GROUP_COLUMNS = {
    "material": None,
    "partner": "p.{partner_name}",
    "warehouse": 'w."WarehouseName"',
    "month": "to_char(o.{date}, 'YYYY-MM')",
    "status": "o.{status}",
}


def like(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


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
        order_where.append(f"o.{spec.status} = :status")
        params["status"] = args.status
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


def _where(conditions: list[str]) -> str:
    return f"WHERE {' AND '.join(conditions)} " if conditions else ""


async def _query(ctx: ToolContext, *statements: tuple[str, dict]) -> list[list[dict]]:
    async with ctx.engine.begin() as conn:
        await conn.execute(text("SET TRANSACTION READ ONLY"))
        await conn.execute(text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'"))
        results = []
        for sql, params in statements:
            rows = await conn.execute(text(sql), params)
            results.append([dict(row._mapping) for row in rows])
        return results


def _page(rows: list, limit: int) -> dict:
    return {"rows": rows[:limit], "truncated": len(rows) > limit}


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
        f"{_order_header(spec)}{_where(order_where)}"
        f"ORDER BY o.{spec.date} DESC, o.{spec.id} LIMIT :limit"
    )
    [rows] = await _query(ctx, (sql, {**params, "limit": args.limit + 1}))
    return _page(rows, args.limit)


async def get_order_detail(ctx: ToolContext, args: OrderDetailArgs) -> dict:
    spec = SPECS[args.kind]
    params: dict[str, Any] = {"order_id": args.order_id}
    conditions = [f"o.{spec.id} = :order_id"]
    if (warehouses := allowed_warehouses(ctx.user)) is not None:
        conditions.append('o."WarehouseId" = ANY(CAST(:allowed AS text[]))')
        params["allowed"] = warehouses
    header_sql = f"{_order_header(spec)}{_where(conditions)}"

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
        f'LEFT JOIN {_UNITS} u ON u."MaterialId" = e."MaterialId" '
        f"WHERE e.{spec.id} = :order_id ORDER BY e.{entry_id} LIMIT {MAX_STATISTIC_ROWS + 1}"
    )
    header, entries = await _query(
        ctx, (header_sql, params), (entries_sql, {"order_id": args.order_id})
    )
    # Return no lines if the order does not exist or is outside the allowed warehouses
    if not header:
        raise ToolError(f"Order {args.order_id} not found.")
    page = _page(entries, MAX_STATISTIC_ROWS)
    return {"order": header[0], "entries": page["rows"], "truncated": page["truncated"]}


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
        f'LEFT JOIN {_UNITS} u ON u."MaterialId" = e."MaterialId" '
        f"{_where(order_where + entry_where)}"
        f"GROUP BY {group_by} ORDER BY total_quantity DESC LIMIT :limit"
    )
    # Count orders separately: summing per-material order_count counts an order several times
    key_select = f"{column} AS {args.group_by}, " if group else ""
    key_group = f"GROUP BY {column} ORDER BY {column} " if group else ""
    totals_sql = (
        f"SELECT {key_select}count(DISTINCT o.{spec.id}) AS order_count "
        f"FROM {spec.orders} o LEFT JOIN {spec.entries} e ON e.{spec.id} = o.{spec.id} "
        f"{_joins(spec)}{_where(order_where + entry_where)}{key_group}LIMIT :limit"
    )
    params = {**params, "limit": MAX_STATISTIC_ROWS + 1}
    rows, totals = await _query(ctx, (sql, params), (totals_sql, params))
    meaning = "received quantity" if args.kind == "receipt" else "requested issue quantity"
    return {
        "total_quantity_means": meaning,
        "order_totals": totals[:MAX_STATISTIC_ROWS],
        **_page(rows, MAX_STATISTIC_ROWS),
    }


async def find_material(ctx: ToolContext, args: FindMaterialArgs) -> dict:
    sql = (
        'SELECT m."MaterialId" AS material_id, m."MaterialName" AS material_name, u.unit '
        f'FROM "Materials" m LEFT JOIN {_UNITS} u ON u."MaterialId" = m."MaterialId" '
        'WHERE m."MaterialName" ILIKE :name OR m."MaterialId" ILIKE :name '
        'ORDER BY m."MaterialName" LIMIT 21'
    )
    [rows] = await _query(ctx, (sql, {"name": like(args.name)}))
    return _page(rows, 20)


# ---------- Stock API ----------


async def _api_get(ctx: ToolContext, path: str) -> Any:
    try:
        response = await ctx.http.get(
            path, headers={"Authorization": f"Bearer {ctx.user.token}"}, timeout=API_TIMEOUT
        )
    except httpx.HTTPError as exc:
        raise ToolError("Cannot connect to the warehouse system.") from exc
    if response.is_error:
        raise ToolError(
            f"The warehouse system returned error {response.status_code}: "
            f"{response.text[:300] or 'unknown'}"
        )
    try:
        return response.json()
    except ValueError:
        return response.text


def _cap(data: Any) -> dict:
    if isinstance(data, list):
        return _page(data, MAX_ROWS)
    return {"data": data}


def _segment(value: str) -> str:
    if value in (".", ".."):
        raise ToolError("Invalid ID.")
    return quote(value, safe="")


async def get_stock_by_material(ctx: ToolContext, args: MaterialStockArgs) -> dict:
    path = f"MaterialLot/GetMaterialLotsByMaterialId/{_segment(args.material_id)}"
    return _cap(await _api_get(ctx, path))


async def get_lot_stock(ctx: ToolContext, args: LotStockArgs) -> dict:
    lot = _segment(args.lot_number)
    quantity, sublots = await asyncio.gather(
        _api_get(ctx, f"MaterialLot/GetQuantityByMaterialLotId/{lot}"),
        _api_get(ctx, f"MaterialSubLot/GetMaterialSubLotsByLotNumber/{lot}"),
    )
    return {"quantity": quantity, "sublots": _cap(sublots)}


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


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args: type[_Args]
    handler: Callable[[ToolContext, Any], Awaitable[Any]]
    roles: tuple[str, ...] | None = None  # None = any signed-in user


_PRIVILEGED = (MANAGER, ADMIN)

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
            _PRIVILEGED,
        ),
        Tool(
            "get_order_detail",
            "Show one order in detail: lines, quantities, PO, lots.",
            OrderDetailArgs,
            get_order_detail,
            _PRIVILEGED,
        ),
        Tool(
            "order_statistics",
            "Summarize order counts and received/issued quantities by group. `order_totals` is "
            "the number of orders per group (use it for how-many-orders questions); `rows` holds "
            "quantities per material, so do not add up the order_count of those rows.",
            OrderStatisticsArgs,
            order_statistics,
            _PRIVILEGED,
        ),
        Tool(
            "find_material",
            "Find material IDs by name. Call before get_stock_by_material "
            "if only the name is known.",
            FindMaterialArgs,
            find_material,
            _PRIVILEGED,
        ),
        Tool(
            "get_stock_by_material",
            "Current stock of one material, by lot.",
            MaterialStockArgs,
            get_stock_by_material,
            _PRIVILEGED,
        ),
        Tool(
            "get_lot_stock",
            "Stock quantity and storage locations of one lot.",
            LotStockArgs,
            get_lot_stock,
            _PRIVILEGED,
        ),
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
