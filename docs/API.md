# RxLens — API documentation

API for consultation sessions: **continuous frame ingestion** over WebSocket with **live extracted fields**, and **end-of-session** final extraction with PDF/image.

**Base URL (example):** `http://localhost:8010` (production: your deployed host).  
**WebSocket URL:** `ws://localhost:8010/ws/live` (wss in production if HTTPS).

---

## Input format: image and PDF (OCR)

All frame payloads (`/ingest-frame`, WebSocket `frame`, `/consultations/end` pages) accept **base64-encoded**:

- **Image:** PNG, JPEG, or other image format. Server normalizes to a single-page PDF internally before OCR.
- **PDF:** Single- or multi-page PDF (first page only is used for OCR).

The server detects PDF by the `%PDF` magic bytes. **Sending PDF is supported and recommended** when the client can convert canvas/snapshots to PDF (e.g. frontend converts PNG → PDF with jsPDF before sending). Same OCR pipeline runs in both cases.

---

## 1. Live session (WebSocket)

During a consultation, the client sends **continuous frame requests** (canvas/screen snapshots). The server stores the latest frame per page and runs **periodic structured extraction** (e.g. every 2 minutes). Results are pushed back as **fields_update** messages.

### 1.1 Connect

**URL:** `GET /ws/live?session_id={session_id}`  
**Protocol:** WebSocket. Send and receive JSON text frames.

**Example:** `ws://localhost:8010/ws/live?session_id=consult-001`

### 1.2 Client → Server (request format)

All messages are JSON objects with a `type` field.

#### `page_start` — doctor switched page

```json
{
  "type": "page_start",
  "page_id": "2"
}
```

- Resets live state for the new page. Use when the doctor moves to a new page in the same consultation.

#### `frame` — send current canvas/screen (continuous)

Send at your chosen interval (e.g. every 3–5 seconds) while the doctor is writing.

```json
{
  "type": "frame",
  "page_id": "1",
  "seq": 42,
  "mime": "image/png",
  "data_base64": "iVBORw0KGgoAAAANSUhEUgAA..."
}
```

| Field         | Type   | Required | Description                                      |
|---------------|--------|----------|--------------------------------------------------|
| `type`        | string | Yes      | `"frame"`                                        |
| `page_id`     | string | No       | Current page (default `"1"`)                     |
| `seq`         | number | Yes      | Monotonically increasing sequence number        |
| `mime`        | string | No       | `"image/png"` or `"application/pdf"` (default image). Prefer `"application/pdf"` when client sends PDF. |
| `data_base64` | string | Yes      | Base64-encoded image or PDF of the current page (PDF accepted for OCR). |

#### `clear` — clear pad and extracted state

```json
{
  "type": "clear"
}
```

- Clears server state and frame buffer for this session. Use when the user clicks “Clear” to start fresh.

### 1.3 Server → Client (response format)

All messages are JSON objects with a `type` field.

#### `init` — sent once after connection

```json
{
  "type": "init",
  "control": { "ocr_enabled": true, "processing": false },
  "structured_state": { "chief_complaints": "", "medical_history": "", ... },
  "page_id": "1",
  "structured_interval_seconds": 120
}
```

- `structured_state`: current consultation fields (see **Consultation fields** below).
- `structured_interval_seconds`: interval (seconds) at which the server runs extraction during the session.

#### `frame_ack` — frame received and stored

```json
{
  "type": "frame_ack",
  "page_id": "1",
  "seq_ack": 42,
  "control": { "ocr_enabled": true, "processing": false }
}
```

- Sent after each `frame` is processed. Use `seq_ack` to match requests.

#### `fields_update` — new extraction result (periodic)

```json
{
  "type": "fields_update",
  "structured_state": {
    "chief_complaints": "Fever and cough",
    "medical_history": "Hypertension",
    "diagnosis": "URTI",
    "medications": "Paracetamol 500mg",
    ...
  },
  "control": { "ocr_enabled": true, "processing": false }
}
```

- Sent at the configured interval when the server runs OCR on the latest stored frame. Update your UI with `structured_state`.

#### `skipped`

```json
{
  "type": "skipped",
  "page_id": "1",
  "seq_ack": 42,
  "reason": "unchanged_or_unstable",
  "control": { "ocr_enabled": true, "processing": false }
}
```

- Frame was accepted but no extraction was run (e.g. unchanged or throttled).

#### `error`

```json
{
  "type": "error",
  "scope": "frame",
  "detail": "invalid_frame: PDF has no pages."
}
```

- `scope`: e.g. `"protocol"`, `"frame"`, `"structured"`.  
- `detail`: human-readable error message.

#### `page_ack` — page switch acknowledged

```json
{
  "type": "page_ack",
  "page_id": "2"
}
```

#### `cleared` — after `clear`

```json
{
  "type": "cleared",
  "control": { "ocr_enabled": true, "processing": false },
  "structured_state": { "chief_complaints": "", ... }
}
```

---

## 2. End consultation (final extraction)

When the doctor clicks **End consultation**, send the **final page(s)** (current canvas or exported PDF) to get one last OCR run and the **final filled fields**. Use this as the last request of the session.

### Request

**Method:** `POST`  
**URL:** `/consultations/end`  
**Content-Type:** `application/json`

**Body:**

| Field         | Type  | Required | Description                                      |
|---------------|-------|----------|--------------------------------------------------|
| `session_id`  | string| Yes      | Same session id used in the WebSocket           |
| `pages`       | array | Yes      | At least one page; order preserved for merging  |

Each element of `pages`:

| Field         | Type   | Required | Description                                  |
|---------------|--------|----------|----------------------------------------------|
| `page_id`     | string | No       | Page identifier (default `"1"`)              |
| `data_base64` | string | Yes      | Base64-encoded image or PDF of that page (PDF accepted for OCR). |
| `mime`        | string | No       | `"image/png"` or `"application/pdf"`. Prefer `"application/pdf"` when sending PDF. |

**Example (single page):**

```json
{
  "session_id": "consult-001",
  "pages": [
    {
      "page_id": "1",
      "data_base64": "iVBORw0KGgoAAAANSUhEUgAA...",
      "mime": "image/png"
    }
  ]
}
```

**Example (multiple pages):**

```json
{
  "session_id": "consult-001",
  "pages": [
    { "page_id": "1", "data_base64": "...", "mime": "image/png" },
    { "page_id": "2", "data_base64": "...", "mime": "image/png" }
  ]
}
```

### Response

**HTTP 200**

**Success:**

```json
{
  "status": "ok",
  "state": {
    "chief_complaints": "Fever, cough for 3 days",
    "medical_history": "DM type 2",
    "diagnosis": "URTI",
    "medications": "Paracetamol 500mg TID, Cough syrup",
    "tests_required": "CBC, RBS",
    "imaging_required": "",
    "vaccines_required": "",
    "womens_health": "",
    "chronic_illness_lifestyle": "Sedentary",
    "previous_medications": "Metformin",
    "previous_medical_procedure": "",
    "allergy_details": "None",
    "family_history": "HTN",
    "advice": "Rest, fluids",
    "next_visit_in": "1 week",
    "refer_to_doctor": "",
    "refer_to_hospital": "",
    "new_additions": []
  }
}
```

**Error (e.g. no pages):**

```json
{
  "status": "error",
  "detail": "pages_required"
}
```

**Error (OCR failure):**

```json
{
  "status": "error",
  "detail": "Gemini returned empty text."
}
```

- Use `state` to fill your consultation form. Empty or missing fields mean “leave blank” or “not found”.

---

## 3. Consultation fields (schema)

All structured state (WebSocket `structured_state` and `POST /consultations/end` `state`) uses the same flat key set. Values are strings; empty string `""` means not found or leave blank.

**List formatting:** When multiple items apply to one field (e.g. several medicines, tests, or complaints), the model returns a **single string** with items separated by **`, `** (comma + space).

**Medications:** Each entry should include **drug name and dosage/schedule** when visible (handwriting, print, or simple drawings such as circles/tallies used as dose cues). The model normalizes to standard drug names when confident; uncertain or non-standard names may be suffixed with ` [unverified]` for review.

| Key                        | Description                    |
|----------------------------|--------------------------------|
| `chief_complaints`         | Chief complaints               |
| `medical_history`          | Medical history                |
| `diagnosis`                | Diagnosis                      |
| `medications`              | Prescribed meds (comma-separated; include dose/frequency) |
| `tests_required`           | Tests required                 |
| `imaging_required`         | Imaging required               |
| `vaccines_required`        | Vaccines required              |
| `womens_health`            | Women's health                 |
| `chronic_illness_lifestyle`| Chronic illness & lifestyle    |
| `previous_medications`      | Previous medications           |
| `previous_medical_procedure`| Previous medical procedure     |
| `allergy_details`          | Allergy details                |
| `family_history`           | Family history                 |
| `advice`                   | Advice                         |
| `next_visit_in`            | Next visit in                  |
| `refer_to_doctor`          | Refer to doctor                |
| `refer_to_hospital`        | Refer to hospital              |
| `new_additions`            | Array of change items (merge tracking; can be ignored in UI) |

---

## 4. Other endpoints

### Health

**GET /health**

**Response:** `{ "status": "ok", "model": "gemini-2.0-flash", "key_set": true }`

### Control (optional)

- **GET /control?session_id=...** — `{ "ocr_enabled": true, "processing": false }`
- **POST /control/stop** — body `{ "session_id": "..." }` — pause OCR
- **POST /control/resume** — body `{ "session_id": "..." }` — resume OCR
- **POST /control/clear** — body `{ "session_id": "..." }` — clear state (same effect as WebSocket `clear`)

### One-shot state (optional)

- **GET /state/json?session_id=...** — current structured state (same shape as `structured_state` above).

---

## 5. Typical integration flow

1. **Start session**  
   Open WebSocket: `ws://host/ws/live?session_id=YOUR_SESSION_ID`.  
   On `init`, show `structured_state` in your form.

2. **During consultation**  
   Send `frame` messages every 3–5 seconds with the current canvas/screen as base64 image (or PDF).  
   On each `frame_ack`, you can treat the frame as received.  
   On each `fields_update`, replace or merge `structured_state` into your form (live extraction).

3. **New page**  
   When the doctor switches page, send `page_start` with the new `page_id`, then keep sending `frame` with that `page_id`.

4. **Clear**  
   When the user clears the pad, send `clear`.  
   On `cleared`, reset your form from `structured_state`.

5. **End consultation**  
   When the user clicks “End consultation”, send **one** `POST /consultations/end` with `session_id` and `pages` (final snapshot(s) as base64 image or PDF).  
   Use the returned `state` to fill the final consultation fields.  
   Optionally close the WebSocket after this.

---

## 6. Summary for API consumers

| Action              | How                                      |
|---------------------|------------------------------------------|
| Start live session  | Connect WebSocket with `session_id`      |
| Send frames         | Send `frame` messages (continuous)       |
| Get live fields     | Handle `fields_update` messages           |
| New page            | Send `page_start` then `frame` with new `page_id` |
| Clear               | Send `clear`                             |
| End consultation    | `POST /consultations/end` with final `pages`; use response `state` to fill fields |

All OCR and merging are server-side; the client sends frames and receives structured consultation fields.

---

## 7. Testing with curl

Use `BASE=http://localhost:8010` (or your server). All request bodies are JSON unless noted.

### Health check

```bash
curl -s "${BASE}/health"
```

### Ingest a frame (base64 image or PDF)

`frame` must be base64-encoded image (e.g. PNG) or PDF. Example with a tiny base64 PNG (1×1 pixel):

```bash
# Minimal base64 PNG (1x1 white pixel)
B64='iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=='
curl -s -X POST "${BASE}/ingest-frame" \
  -H "Content-Type: application/json" \
  -d "{\"frame\": \"${B64}\", \"session_id\": \"curl-test\", \"timestamp\": \"$(date -Iseconds)\"}"
```

Example with base64 PDF (minimal valid PDF):

```bash
# Minimal single-page PDF (base64). Replace with your own PDF base64 if needed.
PDF_B64='JVBERi0xLjQKMSAwIG9iajw8L1R5cGUvQ2F0YWxvZy9QYWdlcyAyIDAgUj4+ZW5kb2JqCjIgMCBvYmo8PC9UeXBlL1BhZ2VzL0tpZHNbMyAwIFJdL0NvdW50IDE+PmVuZG9iagozIDAgb2JqPDwvVHlwZS9QYWdlL01lZGlhQm94WzAgMCA2MTIgNzkyXS9QYXJlbnQgMiAwIFI+PmVuZG9iagp4cmVmCjAgNAowMDAwMDAwMDAwIDY1NTM1IGYgCjAwMDAwMDAwMDkgMDAwMDAgbiAKMDAwMDAwMDA1MiAwMDAwMCBuIAowMDAwMDAwMTAxIDAwMDAwIG4gCnRyYWlsZXI8PC9TaXplIDQvUm9vdCAxIDAgUj4+CnN0YXJ0eHJlZgoxNzgKJSVFT0YK'
curl -s -X POST "${BASE}/ingest-frame" \
  -H "Content-Type: application/json" \
  -d "{\"frame\": \"${PDF_B64}\", \"session_id\": \"curl-test\", \"timestamp\": \"$(date -Iseconds)\"}"
```

Possible responses: `"status": "processed"` (OCR ran), `"status": "skipped"` (unchanged/unstable), or `"status": "error"` (e.g. invalid frame or OCR failure).

### End consultation (send final page as PDF)

```bash
# Use the same PDF_B64 or any base64 image/PDF of the prescription page
curl -s -X POST "${BASE}/consultations/end" \
  -H "Content-Type: application/json" \
  -d "{\"session_id\": \"curl-test\", \"pages\": [{\"page_id\": \"1\", \"data_base64\": \"${PDF_B64}\", \"mime\": \"application/pdf\"}]}"
```

### Get state (one-shot)

```bash
curl -s "${BASE}/state/json?session_id=curl-test"
```

### Convert frame to PDF (download)

Returns the normalized single-page PDF as a file:

```bash
curl -s -X POST "${BASE}/frame/pdf" \
  -H "Content-Type: application/json" \
  -d "{\"frame\": \"${PDF_B64}\", \"session_id\": \"curl-test\", \"timestamp\": \"$(date -Iseconds)\"}" \
  -o out.pdf
```

### Control

```bash
# Get control state
curl -s "${BASE}/control?session_id=curl-test"

# Stop OCR
curl -s -X POST "${BASE}/control/stop" -H "Content-Type: application/json" -d '{"session_id": "curl-test"}'

# Resume OCR
curl -s -X POST "${BASE}/control/resume" -H "Content-Type: application/json" -d '{"session_id": "curl-test"}'

# Clear session state
curl -s -X POST "${BASE}/control/clear" -H "Content-Type: application/json" -d '{"session_id": "curl-test"}'
```
