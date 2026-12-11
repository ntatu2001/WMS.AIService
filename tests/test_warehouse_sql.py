"""SQL of the order and warehouse tools against a real PostgreSQL, in the ai_test schema.

Run: set TEST_DATABASE_URL (same form as DATABASE_URL), then
`pytest tests/test_warehouse_sql.py`. The backend tables are re-created in ai_test with a few
rows and dropped afterwards; `public` is never on the search path.
"""

import json
import os

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.rag.tools import ToolContext, execute_tool

from .conftest import user

DATABASE_URL = os.environ.get("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="TEST_DATABASE_URL is not set")

T, D, TS = "text", "double precision", "timestamp without time zone"

TABLES = {
    "Warehouses": {"WarehouseId": T, "WarehouseName": T},
    "Locations": {"LocationId": T, "WarehouseId": T},
    "LocationProperties": {"LocationId": T, "PropertyName": T, "PropertyValue": T},
    "MaterialClasses": {"MaterialClassId": T, "MaterialClassName": T},
    "Materials": {"MaterialId": T, "MaterialName": T, "MaterialClassId": T},
    "MaterialProperties": {"MaterialId": T, "PropertyName": T, "PropertyValue": T},
    "MaterialLots": {"LotNumber": T, "LotStatus": T, "ExistingQuantity": D, "MaterialId": T},
    "MaterialSubLots": {
        "SubLotStatus": T,
        "ExistingQuantity": D,
        "LocationId": T,
        "LotNumber": T,
    },
    "InventoryLogs": {
        "TransactionDate": TS,
        "TransactionType": T,
        "PreviousQuantity": D,
        "ChangedQuantity": D,
        "AfterQuantity": D,
        "LotNumber": T,
        "WarehouseId": T,
    },
    "StockTakes": {
        "StockTakeId": T,
        "AdjustmentDate": TS,
        "PreviousQuantity": D,
        "AdjustedQuantity": D,
        "Reason": T,
        "Status": T,
        "Type": T,
        "Note": T,
        "LotNumber": T,
        "EmployeeId": T,
        "WarehouseId": T,
    },
    "StockTakeSubLots": {"StockTakeId": T, "LocationId": T, "QuantityDifference": D},
    "StockLocationHistories": {
        "LocationId": T,
        "LotNumber": T,
        "Quantity": D,
        "MovementType": T,
        "EventDate": TS,
    },
    "Employees": {"EmployeeId": T, "EmployeeName": T},
    "Suppliers": {"SupplierId": T, "SupplierName": T},
    "Customers": {"CustomerId": T, "CustomerName": T},
    "InventoryReceipts": {
        "InventoryReceiptId": T,
        "ReceiptDate": TS,
        "ReceiptStatus": T,
        "SupplierId": T,
        "WarehouseId": T,
        "EmployeeId": T,
    },
    "InventoryReceiptEntries": {
        "InventoryReceiptEntryId": T,
        "InventoryReceiptId": T,
        "LotNumber": T,
        "MaterialId": T,
        "MaterialName": T,
        "ImportedQuantity": D,
        "PurchaseOrderNumber": T,
        "Note": T,
    },
    "IssueLots": {"MaterialLotId": T, "LotStatus": T, "InventoryIssueEntryId": T},
}

# Each location is 1 x 1 x 1 = 1 m3 and each package holds 10 units in 0.1 m3,
# so 10 units fill 10 % of a location.
SEED = """
INSERT INTO "Warehouses" VALUES ('W1', 'Raw materials'), ('W2', 'Finished goods');
INSERT INTO "Locations" VALUES ('W1.1.1.1.1', 'W1'), ('W1.1.1.1.2', 'W1'),
  ('W1.1.10.1.1', 'W1'), ('W2.1.1.1.1', 'W2');
INSERT INTO "LocationProperties"
  SELECT "LocationId", n, '1' FROM "Locations", unnest(ARRAY['Length','Width','Height']) n
  WHERE "LocationId" <> 'W2.1.1.1.1';
INSERT INTO "MaterialClasses" VALUES ('BOX', 'Packaging');
INSERT INTO "Materials" VALUES ('M1', 'Carton', 'BOX'), ('M2', 'Glue', NULL),
  ('M3', 'Tape', 'BOX');
INSERT INTO "MaterialProperties"
  SELECT m, p.n, p.v FROM unnest(ARRAY['M1','M2','M3']) m,
  (VALUES ('Unit','pcs'), ('PacketSize','10'), ('VolumePacket','0.1'),
          ('MinimumStockLevel','5')) AS p(n, v);
INSERT INTO "MaterialLots" VALUES ('L1', 'Done', 100, 'M1'), ('L2', 'IsBlocked', 4, 'M2');
INSERT INTO "MaterialSubLots" VALUES ('Done', 96, 'W1.1.1.1.1', 'L1'),
  ('Done', 4, 'W1.1.10.1.1', 'L2');
INSERT INTO "InventoryLogs" VALUES
  ('2026-10-01 08:00', 'Receipt', 0, 150, 150, 'L1', 'W1'),
  ('2026-11-05 08:00', 'Issue', 150, -30, 120, 'L1', 'W1'),
  ('2026-11-10 08:00', 'Issue', 120, 20, 100, 'L1', 'W1'),
  ('2026-11-20 08:00', 'Adjustment', 100, -4, 96, 'L1', 'W1'),
  ('2026-11-21 08:00', 'Receipt', 0, 10, 10, 'L2', 'W1');
INSERT INTO "Employees" VALUES ('E1', 'An');
INSERT INTO "StockTakes" VALUES ('K1', '2026-11-20 08:00', 100, 96, 'Damaged', 'Done',
  'Cycle', '', 'L1', 'E1', 'W1');
INSERT INTO "StockTakeSubLots" VALUES ('K1', 'W1.1.1.1.1', -4);
INSERT INTO "StockLocationHistories" VALUES
  ('W1.1.1.1.1', 'L1', 150, 'Inbound', '2026-10-01 09:00'),
  ('W1.1.1.1.1', 'L1', 54, 'Outbound', '2026-11-05 09:00');
INSERT INTO "InventoryReceipts" VALUES
  ('R1', '2026-10-01 07:00', 'Done', NULL, 'W1', 'E1'),
  ('R2', '2026-11-21 07:00', 'Pending', NULL, 'W1', 'E1');
INSERT INTO "InventoryReceiptEntries" VALUES
  ('R1-1', 'R1', 'L1', 'M1', 'Carton', 150, 'PO1', ''),
  ('R2-1', 'R2', 'L2', 'M2', 'Glue', 10, 'PO2', '');
INSERT INTO "IssueLots" VALUES ('L1', 'Done', 'I1')
"""


@pytest.fixture
async def run():
    engine = create_async_engine(DATABASE_URL, connect_args={"statement_cache_size": 0})

    @event.listens_for(engine.sync_engine, "connect")
    def only_test_schema(connection, record):
        cursor = connection.cursor()
        cursor.execute("SET search_path TO ai_test")
        cursor.close()

    async def drop(conn):
        for table in TABLES:
            await conn.execute(text(f'DROP TABLE IF EXISTS ai_test."{table}"'))

    async with engine.begin() as conn:
        assert (await conn.execute(text("SELECT current_schema()"))).scalar() == "ai_test"
        await drop(conn)
        for table, columns in TABLES.items():
            body = ", ".join(f'"{name}" {kind}' for name, kind in columns.items())
            await conn.execute(text(f'CREATE TABLE ai_test."{table}" ({body})'))
        for statement in SEED.split(";"):
            await conn.execute(text(statement))

    ctx = ToolContext(user=user("Manager"), engine=engine, retriever=None, http=None)

    async def call(name, **arguments):
        output, is_error = await execute_tool(name, arguments, ctx)
        return output if is_error else json.loads(output)

    yield call
    async with engine.begin() as conn:
        await drop(conn)
    await engine.dispose()


def pick(rows, *keys):
    return [tuple(row[key] for key in keys) for row in rows]


async def test_warehouses_and_locations(run):
    assert pick((await run("list_warehouses"))["rows"], "warehouse_id") == [("W1",), ("W2",)]

    summary = (await run("get_warehouse_summary"))["rows"]
    assert pick(
        summary,
        "location_count",
        "empty_locations",
        "occupied_locations",
        "full_locations",
        "locations_without_dimensions",
        "lot_count",
    ) == [(3, 1, 1, 1, 0, 2), (1, 1, 0, 0, 1, 0)]
    assert float(summary[0]["fill_rate_percent"]) == pytest.approx(33.33)

    full = await run("search_locations", status="full")
    assert pick(full["rows"], "location_id") == [("W1.1.1.1.1",)]
    assert float(full["rows"][0]["fill_rate_percent"]) == 96.0

    # The aisle W1.1.1 does not include aisle W1.1.10
    aisle = await run("search_locations", location_prefix="w1.1.1")
    assert pick(aisle["rows"], "location_id") == [("W1.1.1.1.1",), ("W1.1.1.1.2",)]

    missing = await run("search_locations", problem="missing_dimensions")
    assert pick(missing["rows"], "location_id") == [("W2.1.1.1.1",)]
    assert "No location matches" in await run("search_locations", location_prefix="W9")

    history = await run("get_location_history", location_id="W1.1.1.1.1", from_date="2026-11-01")
    assert pick(history["rows"], "movement", "quantity") == [("Outbound", 54)]
    assert "not found" in await run("get_location_history", location_id="W1.9")


async def test_stock_and_lots(run):
    by_material = await run("get_stock_summary")
    assert pick(by_material["rows"], "material_id", "total_quantity", "unit") == [
        ("M1", 96, "pcs"),
        ("M2", 4, "pcs"),
    ]
    by_location = await run(
        "get_stock_summary", group_by="location", material_class="packag", warehouse_id="W1"
    )
    assert pick(by_location["rows"], "location_id", "material_id") == [("W1.1.1.1.1", "M1")]

    out = await run("get_stock_summary", stock_level="out_of_stock")
    assert pick(out["rows"], "material_id") == [("M3",)]
    low = await run("get_stock_summary", stock_level="below_minimum")
    assert sorted(pick(low["rows"], "material_id")) == [("M2",), ("M3",)]

    oldest = await run("find_lots")
    assert pick(oldest["rows"], "lot_number") == [("L1",), ("L2",)]
    blocked = await run("find_lots", status=["IsBlocked", "HoldOn"])
    assert pick(blocked["rows"], "lot_number") == [("L2",)]
    unused = await run(
        "find_lots", never_issued=True, max_quantity=10, received_before="2026-12-01"
    )
    assert pick(unused["rows"], "lot_number", "quantity") == [("L2", 4)]


async def test_movements_and_stock_takes(run):
    # Issues reduce stock whether the log stores them negative or positive
    history = await run("get_lot_history", lot_number="l1", from_date="2026-11-01")
    assert pick(history["rows"], "type", "change") == [
        ("Adjustment", -4),
        ("Issue", -20),
        ("Issue", -30),
    ]

    report = await run("inventory_movement_report", from_date="2026-11-01", to_date="2026-11-30")
    assert pick(
        report["rows"], "material_id", "opening", "received", "issued", "adjusted", "closing"
    ) == [("M1", 150, 0, 50, -4, 96), ("M2", 0, 10, 0, 0, 10)]
    # M2 has 4 in stock but the log says 10
    assert pick(report["rows"], "reconciled") == [(True,), (False,)]
    assert report["reconciled"] is False

    for group_by in ("warehouse", "lot"):
        grouped = await run(
            "inventory_movement_report",
            from_date="2026-11-01",
            to_date="2026-11-30",
            material_id="M1",
            group_by=group_by,
        )
        assert pick(grouped["rows"], "closing", "reconciled") == [(96, True)]

    takes = await run("search_stock_takes", reason="Damaged", status=["Done"])
    assert pick(takes["rows"], "difference", "employee", "difference_by_location") == [
        (-4, "An", "W1.1.1.1.1: -4")
    ]
    assert pick(takes["totals"], "total_difference") == [(-4,)]


async def test_order_status_accepts_several_values(run):
    orders = await run("search_orders", kind="receipt", status=["Pending", "Done"])
    assert pick(orders["rows"], "order_id") == [("R2",), ("R1",)]
    one = await run("order_statistics", kind="receipt", status="Done", group_by="material")
    assert pick(one["rows"], "material_id", "total_quantity") == [("M1", 150)]
