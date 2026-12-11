-- Run once with an administrator account (Supabase: SQL Editor) on a database that was set up
-- before the warehouse tools were added. New databases only need admin_setup.sql.

GRANT SELECT ON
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
      AND c.relname IN ('Locations','LocationProperties','MaterialClasses','MaterialLots',
        'MaterialLotProperties','MaterialSubLots','InventoryLogs','StockTakes',
        'StockTakeSubLots','StockLocationHistories')
      AND NOT EXISTS (SELECT 1 FROM pg_policy p
        WHERE p.polrelid = c.oid AND p.polname = 'wms_ai_read')
  LOOP
    EXECUTE format('CREATE POLICY wms_ai_read ON public.%I FOR SELECT TO wms_ai USING (true)', t);
  END LOOP;
END $$;
