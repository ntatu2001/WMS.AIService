# WMS AI Service API

How to build the chatbot and document upload screens on top of this service.

## Basics

| | |
|---|---|
| Base URL (local) | `http://localhost:8000` |
| API prefix | `/api/v1` |
| Swagger UI | `http://localhost:8000/docs` |
| Authentication | `Authorization: Bearer <access token>` |

- The access token is the one the WMS backend issues at login. This service has no login endpoint. When you get `401`, refresh the token with the backend and retry once.
- The browser origin of your app must be listed in the service's `CORS_ORIGINS` setting.

### Who can use what

| Feature | Admin | Manager | Staff |
|---|---|---|---|
| Chat about internal documents | yes | yes | yes |
| Chat about orders and stock | yes | yes | no |
| Own conversation history | yes | yes | yes |
| Upload and manage documents | yes | no | no |

Hide the document screens from non-admins. The role is in the token claim `http://schemas.microsoft.com/ws/2008/06/identity/claims/role` (a string, or an array when the user has several roles).

### Errors

Errors are JSON with a `detail` field:

```json
{ "detail": "Conversation not found." }
```

For validation errors (`422`), `detail` is an array of objects that each have `loc` and `msg`.

| Status | Meaning |
|---|---|
| `401` | Token missing, invalid or expired |
| `403` | Not an Admin (document endpoints) |
| `404` | Conversation or document not found |
| `422` | Invalid request body or ID |
| `429` | Too many questions (default: 20 per minute per user) |

## Chat

### `POST /api/v1/chat`

Request (`application/json`):

| Field | Type | Required | Notes |
|---|---|---|---|
| `message` | string | yes | Not blank, at most 2000 characters |
| `conversationId` | UUID | no | Omit (or `null`) to start a conversation |

```json
{ "message": "What are the steps of a stock take?" }
```

Never generate `conversationId` yourself. Use the one from the `meta` event; an unknown ID, or another user's, returns `404`.

The response is a **Server-Sent Events stream** (`text/event-stream`). `EventSource` cannot be used because this is a `POST` with an `Authorization` header: use `fetch` and read the body.

Errors found before the stream starts (`401`, `404`, `422`, `429`) are normal HTTP responses, so check `response.ok` first.

### Events

```text
event: meta
data: {"conversationId": "0b6f6c1e-7d2a-4a53-9a55-2d8f0c1b9e11"}

event: status
data: {"tool": "search_documents"}

event: delta
data: {"text": "A stock take has "}

event: citation
data: {"index": 1, "title": "Warehouse SOP › Stock take", "source": "doc:8c1d...#12", "citedText": "Count every pallet..."}

event: ui_action
data: {"id": "6f1f6f0e-...", "type": "navigate", "version": 1, "params": {"path": "/history"}, "requiresConfirmation": false, "summary": "Open the history screen"}

event: done
data: {"messageId": 42}
```

| Event | When | What the UI should do |
|---|---|---|
| `meta` | First, once | Keep `conversationId` for the next question |
| `status` | A lookup starts (zero or more) | Show a progress label |
| `delta` | Part of the answer (many) | Append `text` to the current answer |
| `citation` | A source is used (zero or more) | Add it to the source list |
| `ui_action` | The assistant asks the UI to do something (zero or more, see below) | Run it through an allowlist; ask the user first if it changes data |
| `done` | Last, on success | Stop the spinner; the answer is saved |
| `error` | Last, on failure | Show `message` and offer to retry |

The `error` data is `{"code": "internal", "message": "Could not answer, please try again."}`. If the stream ends with neither `done` nor `error`, treat it as a failure.

**Status labels.** Values of `tool`:

| Value | Suggested label |
|---|---|
| `search_documents` | Searching documents |
| `search_orders` | Searching orders |
| `get_order_detail` | Reading order details |
| `order_statistics` | Calculating statistics |
| `find_material` | Looking up the material |
| `get_stock_by_material` | Checking material stock |
| `get_lot_stock` | Checking lot stock |
| `list_warehouses` | Listing warehouses |
| `get_warehouse_summary` | Summarizing warehouses |
| `get_location_info` | Checking the location |
| `search_locations` | Searching locations |
| `get_location_history` | Reading location history |
| `get_stock_summary` | Summarizing stock |
| `get_lot_info` | Opening the lot |
| `find_lots` | Searching lots |
| `get_lot_history` | Reading lot history |
| `inventory_movement_report` | Building the movement report |
| `search_stock_takes` | Looking up stock takes |
| `navigate` | Opening the screen |
| `apply_filter` | Applying the filter |
| `prefill_receipt` | Preparing the receipt |
| `prefill_issue` | Preparing the issue |
| `update_lot_status` | Preparing the lot status change |

Show a generic label for unknown values.

**UI actions.** `ui_action` data is `{id, type, version, params, requiresConfirmation, summary}`. The UI must keep an allowlist of `type` and `version`, validate `params` again, and ignore anything unknown. It runs the action with the user's own session, so the backend still checks the user's role.

| `type` | `params` | Roles | Effect |
|---|---|---|---|
| `navigate` | `{path}` | per screen | Open a screen |
| `apply_filter` | `{kind, warehouseId?, warehouseName?, period?, lotNumber?}` | Manager, Admin | Open the receipt/issue management tab with filters |
| `prefill_receipt`, `prefill_issue` | `{kind, warehouseId, warehouseName, partnerId?, partnerName?, lines[{materialId, materialName, quantity, lotNumber?}]}` | Manager, Admin | Fill the create form; nothing is saved |
| `update_lot_status` | `{kind, orderId, lotNumber, lotId, from, status}` | Manager, Admin | **Needs confirmation.** Change one receipt/issue lot status |

`summary` is English text built by the server for logs and simple clients; a localized UI should build its own text from `params`. An action that changes data must never run on arrival: show a card, call the backend only after the user confirms, then report the result with `POST /api/v1/actions/{id}/outcome`.

**Citations.**

- `index` starts at 1 in every answer. The same `source` keeps the same `index`, and may arrive several times with different `citedText`: show one entry per `index`.
- `source` identifies a passage (`doc:<document id>#<passage number>`). There is no endpoint to open a passage or download a document, so show `title` and `citedText`.
- Only document answers have citations. Order and stock answers have none.

**Rendering.** Answers can contain Markdown. Render it safely, without raw HTML. The answer is in the language of the question; error messages from the service are in English.

### `POST /api/v1/actions/{id}/outcome`

Records what the user did with an action that needed confirmation. Body: `{"status": "succeeded" | "failed" | "cancelled", "detail"?: string (max 500)}`. Returns `204`. Returns `404` if the action is not yours, needs no confirmation, or was already decided. The service does not perform the change; the browser does.

### Client example

```js
async function streamChat({ baseUrl, token, conversationId, message, signal, onEvent }) {
  const response = await fetch(`${baseUrl}/api/v1/chat`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
    body: JSON.stringify({ conversationId, message }),
    signal,
  });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw Object.assign(new Error('Chat request failed'), { status: response.status, body });
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const blocks = buffer.split(/\r?\n\r?\n/);
    buffer = blocks.pop(); // keep the incomplete block
    for (const block of blocks) {
      const event = block.match(/^event: (.*)$/m)?.[1];
      const data = block.match(/^data: (.*)$/m)?.[1];
      if (event && data) onEvent(event, JSON.parse(data));
    }
  }
}
```

Use an `AbortController` as `signal` for a Stop button. A stopped answer may not be saved in the history.

## Conversations

A user only sees their own conversations.

### `GET /api/v1/conversations`

The 50 most recently created conversations, newest first. The title is the first 60 characters of the first question.

```json
[
  {
    "id": "0b6f6c1e-7d2a-4a53-9a55-2d8f0c1b9e11",
    "title": "What are the steps of a stock take?",
    "createdAt": "2026-12-11T07:51:46.303862+00:00"
  }
]
```

### `GET /api/v1/conversations/{id}/messages`

All messages, oldest first.

```json
[
  { "id": 41, "role": "user", "content": "What are the steps?", "sources": null, "createdAt": "..." },
  {
    "id": 42,
    "role": "assistant",
    "content": "A stock take has ...",
    "sources": [
      { "index": 1, "title": "Warehouse SOP › Stock take", "source": "doc:8c1d...#12", "citedText": "Count every pallet..." }
    ],
    "createdAt": "..."
  }
]
```

`sources` is `null` for user messages and may be `[]` for answers. A question whose answer failed stays in the history without a reply.

### `DELETE /api/v1/conversations/{id}`

Deletes the conversation and its messages. Returns `204` with no body.

## Documents (Admin only)

### `POST /api/v1/ingestion/documents`

Request (`multipart/form-data`):

| Field | Required | Notes |
|---|---|---|
| `file` | yes | `.md`, `.pdf` or `.docx`, at most 10 MB by default |
| `title` | no | Shown in citations. Defaults to the file name without extension |

The **file name identifies the document**. Uploading the same name replaces the old version; a different name creates another document. Warn the user before replacing.

```js
const form = new FormData();
form.append('file', file);
if (title) form.append('title', title);

await fetch(`${baseUrl}/api/v1/ingestion/documents`, {
  method: 'POST',
  headers: { Authorization: `Bearer ${token}` }, // let the browser set Content-Type
  body: form,
});
```

Response `202`:

```json
{ "id": "8c1d2f40-1a3b-4c8e-9f21-6a5d0e7b4c92", "status": "processing", "skipped": false }
```

If the content is unchanged and already indexed, the response is `"status": "ready", "skipped": true`.

| Error | Cause |
|---|---|
| `400` | Empty file |
| `413` | File too large |
| `415` | Unsupported file type |

Indexing runs in the background. **`202` does not mean success**: poll the list until the status changes.

### `GET /api/v1/ingestion/documents`

All documents, most recently updated first (no paging).

```json
[
  {
    "id": "8c1d2f40-1a3b-4c8e-9f21-6a5d0e7b4c92",
    "externalId": "warehouse-sop.pdf",
    "title": "Warehouse SOP",
    "filename": "warehouse-sop.pdf",
    "status": "ready",
    "error": null,
    "uploadedBy": "user id, or webhook",
    "updatedAt": "2026-12-11T07:51:46.303862+00:00"
  }
]
```

| `status` | Meaning | UI |
|---|---|---|
| `processing` | Being indexed | Spinner; poll every few seconds |
| `ready` | Searchable in chat | Normal |
| `failed` | Indexing failed, see `error` | Show the error and a retry button |

A scanned PDF has no text layer and ends as `failed`. If replacing a document fails, the previous content stays searchable.

### `POST /api/v1/ingestion/documents/{id}/reindex`

Indexes the stored file again. Returns `202` with `{"id": "...", "status": "processing"}`.

### `DELETE /api/v1/ingestion/documents/{id}`

Deletes the document. Returns `204` with no body. Ask for confirmation first.

## Health

### `GET /health`

No token needed. Returns `200 {"status": "ok"}`, or `503` when the database is unreachable.
