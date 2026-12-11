-- Run ONCE with an administrator account (Supabase: SQL Editor).
-- Replace <password> with a strong one and put it in DATABASE_URL. Never commit the password.

CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA extensions;

CREATE SCHEMA IF NOT EXISTS ai;
CREATE SCHEMA IF NOT EXISTS ai_test;   -- integration tests only

CREATE ROLE wms_ai LOGIN PASSWORD '<password>';
GRANT ALL ON SCHEMA ai, ai_test TO wms_ai;
GRANT USAGE ON SCHEMA public, extensions TO wms_ai;
ALTER ROLE wms_ai SET search_path = ai, public, extensions;

GRANT SELECT ON
  public."InventoryReceipts", public."InventoryReceiptEntries", public."ReceiptLots",
  public."InventoryIssues", public."InventoryIssueEntries", public."IssueLots",
  public."Materials", public."MaterialProperties", public."Suppliers",
  public."Customers", public."Warehouses", public."Employees",
  public."Locations", public."LocationProperties", public."MaterialClasses",
  public."MaterialLots", public."MaterialLotProperties", public."MaterialSubLots",
  public."InventoryLogs", public."StockTakes", public."StockTakeSubLots",
  public."StockLocationHistories"
TO wms_ai;

-- With Row Level Security on, wms_ai needs a read policy, otherwise queries return no rows.
DO $$
DECLARE t text;
BEGIN
  FOR t IN
    SELECT c.relname FROM pg_class c
    WHERE c.relnamespace = 'public'::regnamespace AND c.relrowsecurity
      AND c.relname IN ('InventoryReceipts','InventoryReceiptEntries','ReceiptLots',
        'InventoryIssues','InventoryIssueEntries','IssueLots','Materials','MaterialProperties',
        'Suppliers','Customers','Warehouses','Employees','Locations','LocationProperties',
        'MaterialClasses','MaterialLots','MaterialLotProperties','MaterialSubLots',
        'InventoryLogs','StockTakes','StockTakeSubLots','StockLocationHistories')
      AND NOT EXISTS (SELECT 1 FROM pg_policy p
        WHERE p.polrelid = c.oid AND p.polname = 'wms_ai_read')
  LOOP
    EXECUTE format('CREATE POLICY wms_ai_read ON public.%I FOR SELECT TO wms_ai USING (true)', t);
  END LOOP;
END $$;
