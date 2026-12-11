"""Tools for warehouses, storage locations, lots, stock, movements and stock takes."""

import asyncio
from datetime import date, datetime, time, timedelta
from typing import Any, Literal

from pydantic import Field, model_validator

from app.core.security import allowed_warehouses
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
    like,
    page,
    query,
    segment,
    where,
)

LotStatus = Literal["Pending", "InProgress", "Done", "Cancelled", "HoldOn", "IsBlocked"]
StockTakeStatus = Literal["Pending", "Suspended", "InProgress", "Done", "Cancelled", "Blocked"]
StockTakeType = Literal["Periodic", "Continuous", "Cycle", "Random"]
StockTakeReason = Literal[
    "Damaged",
    "Expired",
    "Missing",
    "Overstock",
    "Understock",
    "Recount",
    "QualityReassessment",
]

# Same threshold as the backend's location status
FULL_RATE = 95


def _number(column: str) -> str:
    """Parse a property stored as text; NULL when it is not a number."""
    return (
        f"CASE WHEN trim({column}) ~ '^[0-9]+([.][0-9]+)?([eE][-+]?[0-9]+)?$' "
        f"THEN CAST(trim({column}) AS float8) END"
    )


def _properties(table: str, key: str, columns: dict[str, str]) -> str:
    """Pivot numeric properties into one row per `key`."""
    selected = ", ".join(
        f"max({_number(chr(34) + 'PropertyValue' + chr(34))}) "
        f"FILTER (WHERE \"PropertyName\" = '{name}') AS {alias}"
        for name, alias in columns.items()
    )
    names = ", ".join(f"'{name}'" for name in columns)
    return (
        f'(SELECT "{key}", {selected} FROM "{table}" '
        f'WHERE "PropertyName" IN ({names}) GROUP BY "{key}")'
    )


_MATERIAL_SIZES = _properties(
    "MaterialProperties", "MaterialId", {"PacketSize": "packet", "VolumePacket": "volume"}
)
_LOCATION_SIZES = _properties(
    "LocationProperties", "LocationId", {"Length": "l", "Width": "w", "Height": "h"}
)
_MINIMUM_STOCK = _properties("MaterialProperties", "MaterialId", {"MinimumStockLevel": "minimum"})

# Sub-lots that currently hold goods, with their lot and location
_SUBLOTS = (
    'FROM "MaterialSubLots" s '
    'LEFT JOIN "MaterialLots" ml ON ml."LotNumber" = s."LotNumber" '
    'LEFT JOIN "Locations" l ON l."LocationId" = s."LocationId" '
)
_HAS_STOCK = 's."ExistingQuantity" > 0'


def _material_join(column: str) -> str:
    return (
        f'LEFT JOIN "Materials" m ON m."MaterialId" = {column} '
        f'LEFT JOIN {UNITS} u ON u."MaterialId" = {column} '
    )


def _restrict(ctx: ToolContext, column: str, conditions: list[str], params: dict) -> None:
    if (warehouses := allowed_warehouses(ctx.user)) is not None:
        conditions.append(f"{column} = ANY(CAST(:allowed AS text[]))")
        params["allowed"] = warehouses


def _location_filter(column: str, prefix: str, params: dict) -> str:
    """Match a location or everything below it: BTP01.1.1 covers its cells, not BTP01.1.10."""
    params["location"] = prefix
    params["location_children"] = like(f"{prefix}.")[1:]
    return f"({column} ILIKE :location_exact OR {column} ILIKE :location_children)"


def _exact(value: str) -> str:
    return like(value)[1:-1]


async def _require(ctx: ToolContext, table: str, column: str, value: str, label: str) -> str:
    """Return the stored spelling of an ID, or fail so that "empty" differs from "unknown"."""
    [rows] = await query(
        ctx,
        (
            f'SELECT "{column}" AS id FROM "{table}" WHERE "{column}" ILIKE :value LIMIT 1',
            {"value": _exact(value)},
        ),
    )
    if not rows:
        raise ToolError(f"{label} {value} not found.")
    return rows[0]["id"]


async def _require_prefix(ctx: ToolContext, prefix: str) -> None:
    params: dict[str, Any] = {}
    condition = _location_filter('"LocationId"', prefix, params)
    params["location_exact"] = _exact(params.pop("location"))
    [rows] = await query(ctx, (f'SELECT 1 FROM "Locations" WHERE {condition} LIMIT 1', params))
    if not rows:
        raise ToolError(f"No location matches {prefix}.")


def _day_range(start: date | None, end: date | None, column: str, params: dict) -> list[str]:
    conditions = []
    if start:
        conditions.append(f"{column} >= :from_date")
        params["from_date"] = datetime.combine(start, time.min)
    if end:
        conditions.append(f"{column} < :to_date")
        params["to_date"] = datetime.combine(end, time.min) + timedelta(days=1)
    return conditions


def _counted(rows: list[dict], limit: int) -> dict:
    """Page rows that carry a `total_matched` window count."""
    total = rows[0]["total_matched"] if rows else 0
    for row in rows:
        del row["total_matched"]
    return {"total_matched": total, **page(rows, limit)}


# ---------- Arguments ----------


class NoArgs(Args):
    pass


class WarehouseSummaryArgs(Args):
    warehouse_id: str | None = Field(None, description="Warehouse ID; omit for all warehouses")


class LocationArgs(Args):
    location_id: str = Field(
        min_length=1, max_length=100, description="Exact location ID, e.g. BTP01.1.1.1.2"
    )


class LocationHistoryArgs(LocationArgs):
    from_date: date | None = Field(None, description="From date (YYYY-MM-DD)")
    to_date: date | None = Field(None, description="To date, inclusive (YYYY-MM-DD)")
    limit: int = Field(20, ge=1, le=MAX_ROWS)


class SearchLocationsArgs(Args):
    warehouse_id: str | None = None
    location_prefix: str | None = Field(
        None, max_length=100, description="Zone, aisle or column, e.g. BTP01.1.1"
    )
    status: Literal["empty", "occupied", "full"] | None = Field(
        None, description="occupied = holds goods and is under 95% full"
    )
    min_rate: float | None = Field(None, ge=0, description="Minimum fill rate in percent")
    max_rate: float | None = Field(None, ge=0, description="Maximum fill rate in percent")
    min_lots: int | None = Field(None, ge=1, description="Minimum number of different lots")
    problem: Literal["missing_dimensions", "over_capacity"] | None = None
    limit: int = Field(20, ge=1, le=MAX_ROWS)


class StockSummaryArgs(Args):
    group_by: Literal["material", "warehouse", "location", "lot"] = "material"
    warehouse_id: str | None = None
    material_id: str | None = Field(None, description="Exact material ID")
    material_class: str | None = Field(None, description="Material class ID or name")
    location_prefix: str | None = Field(None, max_length=100)
    stock_level: Literal["out_of_stock", "below_minimum"] | None = Field(
        None, description="Only materials with no stock, or below their minimum stock level"
    )

    @model_validator(mode="after")
    def _check(self):
        if self.stock_level and self.group_by != "material":
            raise ValueError("stock_level needs group_by=material")
        return self


class LotInfoArgs(Args):
    lot_number: str = Field(min_length=1, max_length=100, description="Lot number")


class FindLotsArgs(Args):
    material_id: str | None = Field(None, description="Exact material ID")
    warehouse_id: str | None = None
    status: list[LotStatus] | None = Field(
        None, description="HoldOn = on hold, IsBlocked = blocked"
    )
    max_quantity: float | None = Field(None, ge=0, description="Only lots at or below this")
    received_before: date | None = Field(None, description="Received before this date")
    never_issued: bool = Field(False, description="Only lots that no issue order has used")
    sort: Literal["oldest", "newest", "quantity_asc", "quantity_desc"] = "oldest"
    limit: int = Field(20, ge=1, le=MAX_ROWS)


class LotHistoryArgs(LotInfoArgs):
    from_date: date | None = None
    to_date: date | None = None
    limit: int = Field(30, ge=1, le=MAX_ROWS)


class MovementReportArgs(Args):
    from_date: date = Field(description="First day of the period (YYYY-MM-DD)")
    to_date: date = Field(description="Last day of the period, inclusive")
    warehouse_id: str | None = None
    material_id: str | None = Field(None, description="Exact material ID")
    group_by: Literal["material", "warehouse", "lot"] = "material"

    @model_validator(mode="after")
    def _check(self):
        if self.from_date > self.to_date:
            raise ValueError("from_date is after to_date")
        return self


class StockTakeArgs(Args):
    warehouse_id: str | None = None
    lot_number: str | None = None
    status: list[StockTakeStatus] | None = Field(None, description="Waiting for approval = Pending")
    type: StockTakeType | None = None
    reason: StockTakeReason | None = None
    from_date: date | None = None
    to_date: date | None = None
    limit: int = Field(20, ge=1, le=MAX_ROWS)


# ---------- Warehouses and locations ----------


async def list_warehouses(ctx: ToolContext, args: NoArgs) -> dict:
    conditions: list[str] = []
    params: dict[str, Any] = {}
    _restrict(ctx, '"WarehouseId"', conditions, params)
    [rows] = await query(
        ctx,
        (
            'SELECT "WarehouseId" AS warehouse_id, "WarehouseName" AS warehouse_name '
            f'FROM "Warehouses" {where(conditions)}ORDER BY "WarehouseId" LIMIT {MAX_ROWS + 1}',
            params,
        ),
    )
    return page(rows, MAX_ROWS)


def _location_cte(conditions: list[str]) -> str:
    """One row per location with its volume, used volume, lot count, fill rate and status."""
    return (
        "WITH content AS ("
        'SELECT s."LocationId", count(DISTINCT s."LotNumber") AS lot_count, '
        'sum(s."ExistingQuantity" / NULLIF(ms.packet, 0) * ms.volume) AS used_volume, '
        "count(*) FILTER (WHERE ms.volume IS NULL OR COALESCE(ms.packet, 0) = 0) "
        "AS sublots_without_volume "
        f"{_SUBLOTS}"
        f'LEFT JOIN {_MATERIAL_SIZES} ms ON ms."MaterialId" = ml."MaterialId" '
        f'WHERE {_HAS_STOCK} GROUP BY s."LocationId"), '
        "sized AS ("
        'SELECT l."LocationId" AS location_id, l."WarehouseId" AS warehouse_id, '
        "ls.l * ls.w * ls.h AS max_volume, COALESCE(c.lot_count, 0) AS lot_count, "
        "COALESCE(c.used_volume, 0) AS used_volume, "
        "COALESCE(c.sublots_without_volume, 0) AS sublots_without_volume "
        'FROM "Locations" l '
        f'LEFT JOIN {_LOCATION_SIZES} ls ON ls."LocationId" = l."LocationId" '
        'LEFT JOIN content c ON c."LocationId" = l."LocationId" '
        f"{where(conditions)}), "
        "loc AS ("
        "SELECT *, used_volume / NULLIF(max_volume, 0) * 100 AS fill_rate, "
        "CASE WHEN lot_count = 0 THEN 'empty' "
        f"WHEN used_volume / NULLIF(max_volume, 0) * 100 >= {FULL_RATE} THEN 'full' "
        "ELSE 'occupied' END AS status FROM sized) "
    )


async def search_locations(ctx: ToolContext, args: SearchLocationsArgs) -> dict:
    conditions: list[str] = []
    params: dict[str, Any] = {}
    if args.warehouse_id:
        params["warehouse"] = await _require(
            ctx, "Warehouses", "WarehouseId", args.warehouse_id, "Warehouse"
        )
        conditions.append('l."WarehouseId" = :warehouse')
    if args.location_prefix:
        await _require_prefix(ctx, args.location_prefix)
        conditions.append(_location_filter('l."LocationId"', args.location_prefix, params))
        params["location_exact"] = _exact(params.pop("location"))
    _restrict(ctx, 'l."WarehouseId"', conditions, params)

    outer: list[str] = []
    if args.status:
        outer.append("status = :status")
        params["status"] = args.status
    if args.min_rate is not None:
        outer.append("fill_rate >= :min_rate")
        params["min_rate"] = args.min_rate
    if args.max_rate is not None:
        outer.append("fill_rate <= :max_rate")
        params["max_rate"] = args.max_rate
    if args.min_lots:
        outer.append("lot_count >= :min_lots")
        params["min_lots"] = args.min_lots
    if args.problem == "missing_dimensions":
        outer.append("max_volume IS NULL")
    elif args.problem == "over_capacity":
        outer.append("fill_rate > 100")

    sql = (
        f"{_location_cte(conditions)}"
        "SELECT location_id, warehouse_id, status, round(CAST(fill_rate AS numeric), 1) "
        "AS fill_rate_percent, lot_count, max_volume, sublots_without_volume, "
        f"count(*) OVER () AS total_matched FROM loc {where(outer)}"
        "ORDER BY location_id LIMIT :limit"
    )
    [rows] = await query(ctx, (sql, {**params, "limit": args.limit + 1}))
    return _counted(rows, args.limit)


async def get_warehouse_summary(ctx: ToolContext, args: WarehouseSummaryArgs) -> dict:
    conditions: list[str] = []
    warehouse_conditions: list[str] = []
    params: dict[str, Any] = {}
    if args.warehouse_id:
        params["warehouse"] = await _require(
            ctx, "Warehouses", "WarehouseId", args.warehouse_id, "Warehouse"
        )
        conditions.append('l."WarehouseId" = :warehouse')
        warehouse_conditions.append('w."WarehouseId" = :warehouse')
    _restrict(ctx, 'l."WarehouseId"', conditions, params)
    _restrict(ctx, 'w."WarehouseId"', warehouse_conditions, params)

    sql = (
        f"{_location_cte(conditions)}, "
        # A lot may sit in several locations, so lots and materials are counted from sub-lots
        "goods AS ("
        'SELECT l."WarehouseId" AS warehouse_id, count(DISTINCT s."LotNumber") AS lot_count, '
        'count(DISTINCT ml."MaterialId") AS material_count '
        f'{_SUBLOTS}WHERE {_HAS_STOCK} GROUP BY l."WarehouseId"), '
        "totals AS ("
        "SELECT warehouse_id, count(*) AS location_count, "
        "count(*) FILTER (WHERE status = 'empty') AS empty_locations, "
        "count(*) FILTER (WHERE status = 'occupied') AS occupied_locations, "
        "count(*) FILTER (WHERE status = 'full') AS full_locations, "
        "count(*) FILTER (WHERE max_volume IS NULL) AS locations_without_dimensions, "
        "sum(used_volume) FILTER (WHERE max_volume IS NOT NULL) / NULLIF(sum(max_volume), 0) "
        "* 100 AS fill_rate FROM loc GROUP BY warehouse_id) "
        'SELECT w."WarehouseId" AS warehouse_id, w."WarehouseName" AS warehouse_name, '
        "COALESCE(t.location_count, 0) AS location_count, "
        "COALESCE(t.empty_locations, 0) AS empty_locations, "
        "COALESCE(t.occupied_locations, 0) AS occupied_locations, "
        "COALESCE(t.full_locations, 0) AS full_locations, "
        "COALESCE(t.locations_without_dimensions, 0) AS locations_without_dimensions, "
        "round(CAST(t.fill_rate AS numeric), 2) AS fill_rate_percent, "
        "COALESCE(g.lot_count, 0) AS lot_count, COALESCE(g.material_count, 0) AS material_count "
        'FROM "Warehouses" w '
        'LEFT JOIN totals t ON t.warehouse_id = w."WarehouseId" '
        'LEFT JOIN goods g ON g.warehouse_id = w."WarehouseId" '
        f'{where(warehouse_conditions)}ORDER BY w."WarehouseId" LIMIT {MAX_ROWS + 1}'
    )
    [rows] = await query(ctx, (sql, params))
    return page(rows, MAX_ROWS)


async def get_location_info(ctx: ToolContext, args: LocationArgs) -> dict:
    data = await api_get(ctx, f"Location/GetInforByLocationId/{segment(args.location_id)}")
    warehouses = allowed_warehouses(ctx.user)
    if warehouses is not None and (
        not isinstance(data, dict) or data.get("warehouseId") not in warehouses
    ):
        raise ToolError(f"Location {args.location_id} not found.")
    return {"location_id": args.location_id, "data": data}


async def get_location_history(ctx: ToolContext, args: LocationHistoryArgs) -> dict:
    location = await _require(ctx, "Locations", "LocationId", args.location_id, "Location")
    params: dict[str, Any] = {"location": location}
    conditions = ['h."LocationId" = :location']
    conditions += _day_range(args.from_date, args.to_date, 'h."EventDate"', params)
    if allowed_warehouses(ctx.user) is not None:
        _restrict(ctx, 'l."WarehouseId"', conditions, params)
    source = (
        'FROM "StockLocationHistories" h '
        'LEFT JOIN "Locations" l ON l."LocationId" = h."LocationId" '
        'LEFT JOIN "MaterialLots" ml ON ml."LotNumber" = h."LotNumber" '
        f"{_material_join('ml.' + chr(34) + 'MaterialId' + chr(34))}{where(conditions)}"
    )
    events_sql = (
        'SELECT h."EventDate" AS time, h."MovementType" AS movement, h."Quantity" AS quantity, '
        'u.unit, h."LotNumber" AS lot_number, m."MaterialName" AS material_name '
        f'{source}ORDER BY h."EventDate" DESC LIMIT :limit'
    )
    totals_sql = (
        'SELECT h."MovementType" AS movement, m."MaterialName" AS material_name, u.unit, '
        'count(*) AS event_count, sum(h."Quantity") AS total_quantity '
        f'{source}GROUP BY h."MovementType", m."MaterialName", u.unit '
        f"ORDER BY 1, 2 LIMIT {MAX_ROWS}"
    )
    events, totals = await query(
        ctx, (events_sql, {**params, "limit": args.limit + 1}), (totals_sql, params)
    )
    return {"location_id": location, "totals": totals, **page(events, args.limit)}


# ---------- Stock and lots ----------


async def get_stock_summary(ctx: ToolContext, args: StockSummaryArgs) -> dict:
    stock: list[str] = [_HAS_STOCK]
    materials: list[str] = []
    params: dict[str, Any] = {}
    if args.warehouse_id:
        params["warehouse"] = await _require(
            ctx, "Warehouses", "WarehouseId", args.warehouse_id, "Warehouse"
        )
        stock.append('l."WarehouseId" = :warehouse')
    if args.location_prefix:
        await _require_prefix(ctx, args.location_prefix)
        stock.append(_location_filter('s."LocationId"', args.location_prefix, params))
        params["location_exact"] = _exact(params.pop("location"))
    _restrict(ctx, 'l."WarehouseId"', stock, params)
    if args.material_id:
        params["material"] = await _require(
            ctx, "Materials", "MaterialId", args.material_id, "Material"
        )
        materials.append('m."MaterialId" = :material')
    if args.material_class:
        materials.append(
            'EXISTS (SELECT 1 FROM "MaterialClasses" mc '
            'WHERE mc."MaterialClassId" = m."MaterialClassId" AND '
            '(mc."MaterialClassId" ILIKE :material_class '
            'OR mc."MaterialClassName" ILIKE :material_class))'
        )
        params["material_class"] = like(args.material_class)

    key = {
        "material": "",
        "warehouse": "st.warehouse_id, ",
        "location": "st.location_id, ",
        "lot": "st.lot_number, ",
    }[args.group_by]
    join, extra_select, extra_join, extra_group, having = "JOIN", "", "", "", ""
    if args.stock_level:
        # Materials without any stock must stay in the result
        join = "LEFT JOIN"
        if args.stock_level == "out_of_stock":
            having = "HAVING COALESCE(sum(st.quantity), 0) = 0 "
        else:
            extra_select = "mn.minimum AS minimum_stock, "
            extra_join = f'LEFT JOIN {_MINIMUM_STOCK} mn ON mn."MaterialId" = m."MaterialId" '
            extra_group = ", mn.minimum"
            having = "HAVING COALESCE(sum(st.quantity), 0) < mn.minimum "

    sql = (
        "WITH st AS ("
        'SELECT ml."MaterialId" AS material_id, l."WarehouseId" AS warehouse_id, '
        's."LocationId" AS location_id, s."LotNumber" AS lot_number, '
        f's."ExistingQuantity" AS quantity {_SUBLOTS}{where(stock)}) '
        # Always group by material too: quantities in different units cannot be added
        f'SELECT {key}m."MaterialId" AS material_id, m."MaterialName" AS material_name, u.unit, '
        f"{extra_select}COALESCE(sum(st.quantity), 0) AS total_quantity, "
        "count(DISTINCT st.lot_number) AS lot_count, "
        "count(DISTINCT st.location_id) AS location_count, count(*) OVER () AS total_matched "
        f'FROM "Materials" m {join} st ON st.material_id = m."MaterialId" '
        f'LEFT JOIN {UNITS} u ON u."MaterialId" = m."MaterialId" {extra_join}'
        f"{where(materials)}"
        f'GROUP BY {key}m."MaterialId", m."MaterialName", u.unit{extra_group} {having}'
        f'ORDER BY {key}total_quantity DESC, m."MaterialId" LIMIT :limit'
    )
    [rows] = await query(ctx, (sql, {**params, "limit": MAX_STATISTIC_ROWS + 1}))
    return _counted(rows, MAX_STATISTIC_ROWS)


async def get_lot_info(ctx: ToolContext, args: LotInfoArgs) -> dict:
    lot = segment(args.lot_number)
    info, quantity = await asyncio.gather(
        api_get(ctx, f"MaterialLot/GetMaterialLotById/{lot}"),
        api_get(ctx, f"MaterialLot/GetQuantityByMaterialLotId/{lot}"),
        return_exceptions=True,
    )
    if isinstance(info, BaseException):
        raise info
    result: dict[str, Any] = {"lot": info}
    # The backend fails this call when pending issues exceed the stock; keep the rest
    if isinstance(quantity, ToolError):
        result["available_quantity_error"] = str(quantity)
    elif isinstance(quantity, BaseException):
        raise quantity
    elif isinstance(quantity, dict):
        result["available_quantity"] = quantity.get("availableQuantity")
    if isinstance(info, dict):
        sublots = info.get("subLots") or []
        result["actual_quantity"] = sum(s.get("existingQuantity") or 0 for s in sublots)
        if material_id := info.get("materialId"):
            [rows] = await query(
                ctx,
                (
                    'SELECT m."MaterialId" AS material_id, m."MaterialName" AS material_name, '
                    f'u.unit FROM "Materials" m LEFT JOIN {UNITS} u '
                    'ON u."MaterialId" = m."MaterialId" WHERE m."MaterialId" = :material',
                    {"material": material_id},
                ),
            )
            result["material"] = rows[0] if rows else None
    return result


_LOT_ORDER = {
    "oldest": "received_date ASC NULLS LAST",
    "newest": "received_date DESC NULLS LAST",
    "quantity_asc": "quantity ASC",
    "quantity_desc": "quantity DESC",
}


async def find_lots(ctx: ToolContext, args: FindLotsArgs) -> dict:
    stock: list[str] = [_HAS_STOCK]
    conditions: list[str] = []
    params: dict[str, Any] = {}
    if args.warehouse_id:
        params["warehouse"] = await _require(
            ctx, "Warehouses", "WarehouseId", args.warehouse_id, "Warehouse"
        )
        stock.append('l."WarehouseId" = :warehouse')
    _restrict(ctx, 'l."WarehouseId"', stock, params)
    by_warehouse = len(stock) > 1
    if args.material_id:
        params["material"] = await _require(
            ctx, "Materials", "MaterialId", args.material_id, "Material"
        )
        conditions.append('ml."MaterialId" = :material')
    if args.status:
        conditions.append(
            '(ml."LotStatus" = ANY(CAST(:status AS text[])) OR EXISTS ('
            'SELECT 1 FROM "MaterialSubLots" x WHERE x."LotNumber" = ml."LotNumber" '
            'AND x."SubLotStatus" = ANY(CAST(:status AS text[]))))'
        )
        params["status"] = list(args.status)
    else:
        conditions.append("COALESCE(st.quantity, 0) > 0")
    if args.max_quantity is not None:
        conditions.append("COALESCE(st.quantity, 0) <= :max_quantity")
        params["max_quantity"] = args.max_quantity
    if args.received_before:
        conditions.append("r.received_date < :received_before")
        params["received_before"] = datetime.combine(args.received_before, time.min)
    if args.never_issued:
        conditions.append(
            'NOT EXISTS (SELECT 1 FROM "IssueLots" i WHERE i."MaterialLotId" = ml."LotNumber" '
            "AND i.\"LotStatus\" <> 'Cancelled')"
        )

    sql = (
        "WITH st AS ("
        'SELECT s."LotNumber" AS lot_number, sum(s."ExistingQuantity") AS quantity, '
        "string_agg(DISTINCT l.\"WarehouseId\", ', ') AS warehouses "
        f'{_SUBLOTS}{where(stock)}GROUP BY s."LotNumber"), '
        "r AS ("
        'SELECT e."LotNumber" AS lot_number, min(o."ReceiptDate") AS received_date '
        'FROM "InventoryReceiptEntries" e JOIN "InventoryReceipts" o '
        'ON o."InventoryReceiptId" = e."InventoryReceiptId" GROUP BY e."LotNumber") '
        'SELECT ml."LotNumber" AS lot_number, ml."MaterialId" AS material_id, '
        'm."MaterialName" AS material_name, u.unit, ml."LotStatus" AS status, '
        "COALESCE(st.quantity, 0) AS quantity, st.warehouses, r.received_date, "
        'count(*) OVER () AS total_matched FROM "MaterialLots" ml '
        f'{"JOIN" if by_warehouse else "LEFT JOIN"} st ON st.lot_number = ml."LotNumber" '
        'LEFT JOIN r ON r.lot_number = ml."LotNumber" '
        f"{_material_join('ml.' + chr(34) + 'MaterialId' + chr(34))}{where(conditions)}"
        f'ORDER BY {_LOT_ORDER[args.sort]}, ml."LotNumber" LIMIT :limit'
    )
    [rows] = await query(ctx, (sql, {**params, "limit": args.limit + 1}))
    return _counted(rows, args.limit)


# ---------- Movements ----------

# Issues may be stored negative or positive; they always reduce stock
_SIGNED_CHANGE = (
    'CASE lg."TransactionType" WHEN \'Issue\' THEN -abs(lg."ChangedQuantity") '
    'WHEN \'Receipt\' THEN abs(lg."ChangedQuantity") ELSE lg."ChangedQuantity" END'
)


async def get_lot_history(ctx: ToolContext, args: LotHistoryArgs) -> dict:
    lot = await _require(ctx, "MaterialLots", "LotNumber", args.lot_number, "Lot")
    params: dict[str, Any] = {"lot": lot}
    conditions = ['lg."LotNumber" = :lot']
    conditions += _day_range(args.from_date, args.to_date, 'lg."TransactionDate"', params)
    _restrict(ctx, 'lg."WarehouseId"', conditions, params)
    sql = (
        'SELECT lg."TransactionDate" AS time, lg."TransactionType" AS type, '
        f'lg."PreviousQuantity" AS before, {_SIGNED_CHANGE} AS change, '
        'lg."AfterQuantity" AS after, lg."WarehouseId" AS warehouse_id, u.unit '
        'FROM "InventoryLogs" lg '
        'LEFT JOIN "MaterialLots" ml ON ml."LotNumber" = lg."LotNumber" '
        f'LEFT JOIN {UNITS} u ON u."MaterialId" = ml."MaterialId" {where(conditions)}'
        'ORDER BY lg."TransactionDate" DESC LIMIT :limit'
    )
    [rows] = await query(ctx, (sql, {**params, "limit": args.limit + 1}))
    return {"lot_number": lot, **page(rows, args.limit)}


async def inventory_movement_report(ctx: ToolContext, args: MovementReportArgs) -> dict:
    keys = {
        "material": ["material_id"],
        "warehouse": ["warehouse_id", "material_id"],
        "lot": ["lot_number", "material_id"],
    }[args.group_by]
    logs: list[str] = []
    stock: list[str] = ['s."ExistingQuantity" <> 0']
    params: dict[str, Any] = {}
    if args.warehouse_id:
        params["warehouse"] = await _require(
            ctx, "Warehouses", "WarehouseId", args.warehouse_id, "Warehouse"
        )
        logs.append('lg."WarehouseId" = :warehouse')
        stock.append('l."WarehouseId" = :warehouse')
    if args.material_id:
        params["material"] = await _require(
            ctx, "Materials", "MaterialId", args.material_id, "Material"
        )
        logs.append('ml."MaterialId" = :material')
        stock.append('ml."MaterialId" = :material')
    _restrict(ctx, 'lg."WarehouseId"', logs, params)
    _restrict(ctx, 'l."WarehouseId"', stock, params)
    params["from_date"] = datetime.combine(args.from_date, time.min)
    params["to_date"] = datetime.combine(args.to_date, time.min) + timedelta(days=1)

    columns = ", ".join(keys)
    in_period = "time >= :from_date AND time < :to_date"
    sql = (
        "WITH log_rows AS ("
        'SELECT ml."MaterialId" AS material_id, lg."WarehouseId" AS warehouse_id, '
        'lg."LotNumber" AS lot_number, lg."TransactionDate" AS time, '
        f'lg."TransactionType" AS type, {_SIGNED_CHANGE} AS change '
        'FROM "InventoryLogs" lg '
        f'LEFT JOIN "MaterialLots" ml ON ml."LotNumber" = lg."LotNumber" {where(logs)}), '
        f"moved AS (SELECT {columns}, "
        "COALESCE(sum(change) FILTER (WHERE time < :from_date), 0) AS opening, "
        f"COALESCE(sum(change) FILTER (WHERE type = 'Receipt' AND {in_period}), 0) AS received, "
        f"COALESCE(-sum(change) FILTER (WHERE type = 'Issue' AND {in_period}), 0) AS issued, "
        "COALESCE(sum(change) FILTER (WHERE type NOT IN ('Receipt', 'Issue') "
        f"AND {in_period}), 0) AS adjusted, "
        f"COALESCE(sum(change), 0) AS from_logs FROM log_rows GROUP BY {columns}), "
        "stock_rows AS ("
        'SELECT ml."MaterialId" AS material_id, l."WarehouseId" AS warehouse_id, '
        f's."LotNumber" AS lot_number, s."ExistingQuantity" AS quantity {_SUBLOTS}'
        f"{where(stock)}), "
        f"held AS (SELECT {columns}, sum(quantity) AS current_stock FROM stock_rows "
        f"GROUP BY {columns}), "
        f"joined AS (SELECT {columns}, COALESCE(opening, 0) AS opening, "
        "COALESCE(received, 0) AS received, COALESCE(issued, 0) AS issued, "
        "COALESCE(adjusted, 0) AS adjusted, COALESCE(from_logs, 0) AS from_logs, "
        "COALESCE(current_stock, 0) AS current_stock "
        f"FROM moved FULL OUTER JOIN held USING ({columns})) "
        f'SELECT {", ".join(f"j.{k}" for k in keys)}, m."MaterialName" AS material_name, u.unit, '
        "j.opening, j.received, j.issued, j.adjusted, "
        "j.opening + j.received - j.issued + j.adjusted AS closing, j.current_stock, "
        "abs(j.from_logs - j.current_stock) < 0.000001 AS reconciled, "
        "bool_and(abs(j.from_logs - j.current_stock) < 0.000001) OVER () AS all_reconciled, "
        "count(*) OVER () AS total_matched FROM joined j "
        f"{_material_join('j.material_id')}"
        "WHERE j.opening <> 0 OR j.received <> 0 OR j.issued <> 0 OR j.adjusted <> 0 "
        "OR j.current_stock <> 0 "
        f"ORDER BY j.issued DESC, j.received DESC, {', '.join(f'j.{k}' for k in keys)} "
        "LIMIT :limit"
    )
    [rows] = await query(ctx, (sql, {**params, "limit": MAX_STATISTIC_ROWS + 1}))
    reconciled = rows[0]["all_reconciled"] if rows else True
    for row in rows:
        del row["all_reconciled"]
    return {
        "from_date": args.from_date,
        "to_date": args.to_date,
        "reconciled": reconciled,
        **_counted(rows, MAX_STATISTIC_ROWS),
    }


# ---------- Stock takes ----------


async def search_stock_takes(ctx: ToolContext, args: StockTakeArgs) -> dict:
    conditions: list[str] = []
    params: dict[str, Any] = {}
    if args.warehouse_id:
        params["warehouse"] = await _require(
            ctx, "Warehouses", "WarehouseId", args.warehouse_id, "Warehouse"
        )
        conditions.append('t."WarehouseId" = :warehouse')
    if args.lot_number:
        params["lot"] = await _require(ctx, "MaterialLots", "LotNumber", args.lot_number, "Lot")
        conditions.append('t."LotNumber" = :lot')
    if args.status:
        conditions.append('t."Status" = ANY(CAST(:status AS text[]))')
        params["status"] = list(args.status)
    if args.type:
        conditions.append('t."Type" = :type')
        params["type"] = args.type
    if args.reason:
        conditions.append('t."Reason" = :reason')
        params["reason"] = args.reason
    conditions += _day_range(args.from_date, args.to_date, 't."AdjustmentDate"', params)
    _restrict(ctx, 't."WarehouseId"', conditions, params)

    source = (
        'FROM "StockTakes" t '
        'LEFT JOIN "MaterialLots" ml ON ml."LotNumber" = t."LotNumber" '
        f"{_material_join('ml.' + chr(34) + 'MaterialId' + chr(34))}"
        'LEFT JOIN "Employees" emp ON emp."EmployeeId" = t."EmployeeId" '
        f"{where(conditions)}"
    )
    rows_sql = (
        'SELECT t."StockTakeId" AS stock_take_id, t."AdjustmentDate" AS date, '
        't."WarehouseId" AS warehouse_id, t."LotNumber" AS lot_number, '
        'm."MaterialName" AS material_name, u.unit, t."PreviousQuantity" AS before, '
        't."AdjustedQuantity" AS after, '
        't."AdjustedQuantity" - t."PreviousQuantity" AS difference, t."Reason" AS reason, '
        't."Status" AS status, t."Type" AS type, t."Note" AS note, '
        'emp."EmployeeName" AS employee, '
        "(SELECT string_agg(x.\"LocationId\" || ': ' || x.\"QuantityDifference\", '; ') "
        'FROM "StockTakeSubLots" x WHERE x."StockTakeId" = t."StockTakeId") '
        "AS difference_by_location, count(*) OVER () AS total_matched "
        f'{source}ORDER BY t."AdjustmentDate" DESC, t."StockTakeId" LIMIT :limit'
    )
    totals_sql = (
        'SELECT t."Status" AS status, t."Reason" AS reason, m."MaterialName" AS material_name, '
        "u.unit, count(*) AS stock_take_count, "
        'sum(t."AdjustedQuantity" - t."PreviousQuantity") AS total_difference '
        f'{source}GROUP BY t."Status", t."Reason", m."MaterialName", u.unit '
        f"ORDER BY 1, 2, 3 LIMIT {MAX_STATISTIC_ROWS}"
    )
    rows, totals = await query(
        ctx, (rows_sql, {**params, "limit": args.limit + 1}), (totals_sql, params)
    )
    return {"totals": totals, **_counted(rows, args.limit)}


WAREHOUSE_TOOLS: tuple[Tool, ...] = tuple(
    Tool(name, description, args, handler, PRIVILEGED)
    for name, description, args, handler in (
        (
            "list_warehouses",
            "List the warehouses with their IDs and names. Call it to turn a warehouse name "
            "into an ID.",
            NoArgs,
            list_warehouses,
        ),
        (
            "get_warehouse_summary",
            "Per warehouse: number of locations, empty/occupied/full locations, fill rate, "
            "number of lots and materials.",
            WarehouseSummaryArgs,
            get_warehouse_summary,
        ),
        (
            "get_location_info",
            "One storage location: size, fill rate, status and the lots stored in it.",
            LocationArgs,
            get_location_info,
        ),
        (
            "search_locations",
            "Find storage locations by warehouse, zone or aisle, status, fill rate or number "
            "of lots.",
            SearchLocationsArgs,
            search_locations,
        ),
        (
            "get_location_history",
            "Goods that came into (Inbound) and left (Outbound) one location, newest first.",
            LocationHistoryArgs,
            get_location_history,
        ),
        (
            "get_stock_summary",
            "Current stock of many materials at once, by material, warehouse, location or lot. "
            "Also lists materials that are out of stock or below minimum, and where one "
            "material is stored.",
            StockSummaryArgs,
            get_stock_summary,
        ),
        (
            "get_lot_info",
            "One lot: material, unit, status, actual and available quantity, locations, "
            "lot properties.",
            LotInfoArgs,
            get_lot_info,
        ),
        (
            "find_lots",
            "Find lots: oldest or newest, blocked or on hold, nearly used up, received before "
            "a date, never issued.",
            FindLotsArgs,
            find_lots,
        ),
        (
            "get_lot_history",
            "Quantity changes of one lot (receipt, issue, adjustment), newest first.",
            LotHistoryArgs,
            get_lot_history,
        ),
        (
            "inventory_movement_report",
            "Opening stock, received, issued, adjusted and closing stock for a period. Use it "
            "for stock at a past date and for fast or slow moving materials.",
            MovementReportArgs,
            inventory_movement_report,
        ),
        (
            "search_stock_takes",
            "Stock takes and quantity adjustments, with totals by status, reason and material.",
            StockTakeArgs,
            search_stock_takes,
        ),
    )
)
