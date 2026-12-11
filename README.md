# WMS.AIService

Service hỏi đáp tiếng Việt cho hệ thống WMS: tài liệu nội bộ (hybrid RAG: pgvector + BM25 + rerank), phiếu nhập/xuất (SQL chỉ đọc) và tồn kho (API của `WMS.Backend.Practice`).

Đặc tả: [WMS-AIService-Build-Guide.md](WMS-AIService-Build-Guide.md). Khác với đặc tả: DB dùng Supabase thay cho Docker (backup trong `DB_Backups` là định dạng SQL Server nên không restore vào PostgreSQL được).

## Cài đặt

1. Chạy [scripts/admin_setup.sql](scripts/admin_setup.sql) một lần trong Supabase SQL Editor (thay `<password>`).
2. Sao chép `.env.example` thành `.env` và điền giá trị. `JWT_SIGNING_KEY` phải trùng `Jwt:SigningKey` của backend đang chạy.
3. Cài [uv](https://docs.astral.sh/uv/), rồi:

```bash
uv sync --extra dev
uv run alembic upgrade head
uv run uvicorn app.main:app --reload --port 8000
```

Backend phải trỏ cùng database (`ConnectionStrings__DefaultConnection`), nếu không số liệu phiếu và tồn kho sẽ lệch nhau.

## Dùng thử

```bash
# Tải tài liệu (token Admin)
curl -X POST http://localhost:8000/api/v1/ingestion/documents -H "Authorization: Bearer <token>" -F "file=@data/docs/<file>.md"

# Hỏi đáp (SSE)
curl -N -X POST http://localhost:8000/api/v1/chat -H "Authorization: Bearer <token>" -H "Content-Type: application/json" -d '{"message":"Quy trình kiểm kê gồm những bước nào?"}'
```

## Kiểm thử và đánh giá

```bash
uv run pytest
uv run ruff check .
# Test tích hợp: đặt TEST_DATABASE_URL, các bảng trong schema ai_test bị tạo lại
uv run pytest tests/test_integration.py
# recall@6, cần eval/questions.jsonl (định dạng trong eval/run.py)
uv run python -m eval.run
```

## Lưu ý

- Nội dung tài liệu và dữ liệu phiếu được gửi tới Anthropic và Voyage.
- Giới hạn số câu hỏi mỗi phút được giữ trong bộ nhớ, chỉ đúng khi chạy một instance.
- Chưa phân quyền theo kho: JWT chưa liên kết người dùng với kho (`allowed_warehouses`).
