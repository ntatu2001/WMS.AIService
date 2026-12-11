"""Upload, list, re-index and delete documents."""

import hashlib
import uuid
from pathlib import PurePosixPath

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
)
from sqlalchemy import text

from app.core.security import admin_or_webhook
from app.rag.parser import ALLOWED_EXTENSIONS

router = APIRouter(prefix="/ingestion/documents", tags=["ingestion"])


@router.post("", status_code=202)
async def upload_document(
    request: Request,
    background: BackgroundTasks,
    file: UploadFile = File(),
    # An empty default keeps Swagger UI from pre-filling the field with "string"
    title: str = Form("", description="Optional. Defaults to the file name."),
    uploader: str = Depends(admin_or_webhook),
):
    settings = request.app.state.settings
    filename = PurePosixPath((file.filename or "").replace("\\", "/")).name
    extension = PurePosixPath(filename).suffix.lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise HTTPException(415, "Only .md, .pdf and .docx files are accepted.")
    limit = settings.max_upload_mb * 1024 * 1024
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, f"The file is larger than {settings.max_upload_mb} MB.")
    if not data:
        raise HTTPException(400, "The file is empty.")

    s = settings.db_schema
    content_hash = hashlib.sha256(data).hexdigest()
    # The file name identifies the document: uploading it again replaces the old version
    external_id = filename
    title = title.strip() or PurePosixPath(filename).stem

    async with request.app.state.engine.begin() as conn:
        existing = (
            await conn.execute(
                text(
                    f"SELECT id, content_hash, status FROM {s}.documents "
                    "WHERE external_id = :external_id FOR UPDATE"
                ),
                {"external_id": external_id},
            )
        ).first()
        if existing and existing.content_hash == content_hash and existing.status == "ready":
            await conn.execute(
                text(f"UPDATE {s}.documents SET title = :title WHERE id = :id"),
                {"title": title, "id": existing.id},
            )
            return {"id": str(existing.id), "status": "ready", "skipped": True}
        document_id = (
            await conn.execute(
                text(
                    f"INSERT INTO {s}.documents (id, external_id, title, filename, file, "
                    "content_hash, status, uploaded_by) VALUES (:id, :external_id, :title, "
                    ":filename, :file, :hash, 'processing', :uploader) "
                    "ON CONFLICT (external_id) DO UPDATE SET title = EXCLUDED.title, "
                    "filename = EXCLUDED.filename, file = EXCLUDED.file, "
                    "content_hash = EXCLUDED.content_hash, status = 'processing', error = NULL, "
                    "uploaded_by = EXCLUDED.uploaded_by, updated_at = now() RETURNING id"
                ),
                {
                    "id": uuid.uuid4(),
                    "external_id": external_id,
                    "title": title,
                    "filename": filename,
                    "file": data,
                    "hash": content_hash,
                    "uploader": uploader,
                },
            )
        ).scalar_one()
    background.add_task(request.app.state.indexer.index_document, document_id)
    return {"id": str(document_id), "status": "processing", "skipped": False}


@router.get("", dependencies=[Depends(admin_or_webhook)])
async def list_documents(request: Request):
    s = request.app.state.settings.db_schema
    async with request.app.state.engine.connect() as conn:
        rows = await conn.execute(
            text(
                'SELECT id, external_id AS "externalId", title, filename, status, error, '
                'uploaded_by AS "uploadedBy", updated_at AS "updatedAt" '
                f"FROM {s}.documents ORDER BY updated_at DESC"
            )
        )
        return [dict(row._mapping) for row in rows]


@router.post("/{document_id}/reindex", status_code=202, dependencies=[Depends(admin_or_webhook)])
async def reindex_document(document_id: uuid.UUID, request: Request, background: BackgroundTasks):
    s = request.app.state.settings.db_schema
    async with request.app.state.engine.begin() as conn:
        result = await conn.execute(
            text(
                f"UPDATE {s}.documents SET status = 'processing', error = NULL, "
                "updated_at = now() WHERE id = :id"
            ),
            {"id": document_id},
        )
    if result.rowcount == 0:
        raise HTTPException(404, "Document not found.")
    background.add_task(request.app.state.indexer.index_document, document_id)
    return {"id": str(document_id), "status": "processing"}


@router.delete("/{document_id}", status_code=204, dependencies=[Depends(admin_or_webhook)])
async def delete_document(document_id: uuid.UUID, request: Request):
    s = request.app.state.settings.db_schema
    async with request.app.state.engine.begin() as conn:
        result = await conn.execute(
            text(f"DELETE FROM {s}.documents WHERE id = :id"), {"id": document_id}
        )
    if result.rowcount == 0:
        raise HTTPException(404, "Document not found.")
    return Response(status_code=204)
