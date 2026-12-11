-- Chạy MỘT lần bằng tài khoản quản trị (Supabase: SQL Editor).
-- Thay <password> bằng mật khẩu mạnh rồi điền cùng giá trị vào DATABASE_URL. Không commit mật khẩu.

CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA extensions;

CREATE SCHEMA IF NOT EXISTS ai;
CREATE SCHEMA IF NOT EXISTS ai_test;   -- chỉ cho test tích hợp

CREATE ROLE wms_ai LOGIN PASSWORD '<password>';
GRANT ALL ON SCHEMA ai, ai_test TO wms_ai;
GRANT USAGE ON SCHEMA public, extensions TO wms_ai;
ALTER ROLE wms_ai SET search_path = ai, public, extensions;

GRANT SELECT ON
  public."InventoryReceipts", public."InventoryReceiptEntries", public."ReceiptLots",
  public."InventoryIssues", public."InventoryIssueEntries", public."IssueLots",
  public."Materials", public."MaterialProperties", public."Suppliers",
  public."Customers", public."Warehouses", public."Employees"
TO wms_ai;

-- Nếu bảng đang bật Row Level Security thì wms_ai cần policy đọc, nếu không truy vấn trả 0 dòng.
DO $$
DECLARE t text;
BEGIN
  FOR t IN
    SELECT c.relname FROM pg_class c
    WHERE c.relnamespace = 'public'::regnamespace AND c.relrowsecurity
      AND c.relname IN ('InventoryReceipts','InventoryReceiptEntries','ReceiptLots',
        'InventoryIssues','InventoryIssueEntries','IssueLots','Materials','MaterialProperties',
        'Suppliers','Customers','Warehouses','Employees')
  LOOP
    EXECUTE format('CREATE POLICY wms_ai_read ON public.%I FOR SELECT TO wms_ai USING (true)', t);
  END LOOP;
END $$;
