# RxLens — Implementation Plan

Real-time handwriting OCR for medical prescriptions. Backend on **port 8010**, frontend on **port 3010**.

---

## Architecture Overview

```
[Browser Canvas] --500ms frames--> POST /ingest-frame --> [FastAPI]
                                                              |
                         dHash + stability buffer             v
                                                         [Gemini 2.5 Flash]
                                                              |
                         SSE /state stream <------------------+
                                                              |
[Right Panel] <-------- EventSource /state -------------------+
```

- **Ingest**: Base64 PNG frames → perceptual hash filter → stability buffer (N unchanged frames) → OCR only when stroke is "done".
- **State**: In-memory `PrescriptionState` per session; merge each extraction; stream updates via SSE.
- **Frontend**: Canvas (left), live prescription cards (right), status bar.

---

## Phase 1 — Core Pipeline (No State Merge)

**Goal**: Validate drawing → frame → OCR → display. Each frame processed independently.

### 1.1 Backend (Python, FastAPI, port 8010)

| Item | Details |
|------|--------|
| **Project layout** | `backend/` with `main.py`, `config.py`, `ocr.py`, `ingest.py` |
| **POST /ingest-frame** | Body: `{ frame: base64_png, session_id: string, timestamp: ISO8601 }`. Respond with 202 immediately; OCR runs async. |
| **dHash** | `imagehash.dhash()` on decoded PNG. Compare to `last_frame_hash`; only continue if `hamming_distance > DHASH_THRESHOLD` (default 8). |
| **Stability buffer** | Per-session: count consecutive "changed" frames. When count reaches `STABILITY_FRAMES` (default 3), run OCR and reset. |
| **Preprocessing** | Decode PNG → Pillow → grayscale → CLAHE (OpenCV) → optional resize for Gemini size limits. |
| **Gemini** | `google-generativeai`. Model from env (e.g. `gemini-2.5-flash`). Prompt: "Extract prescription from this handwritten image. Return JSON: patient_info, medicines[], lab_tests[], suggestions[]." Request **raw JSON only** (no markdown). |
| **Response (Phase 1)** | Return extracted JSON in response body (or via a simple GET /state for polling). No merging yet. |
| **Config (.env)** | `GEMINI_API_KEY`, `DHASH_THRESHOLD=8`, `STABILITY_FRAMES=3`, `GEMINI_MODEL=gemini-2.5-flash`. |

### 1.2 Frontend (port 3010)

| Item | Details |
|------|--------|
| **Stack** | React + Vite (or plain HTML+JS). Use React for components and state. |
| **Left panel** | HTML5 Canvas; mouse events for draw (stroke). No canvas capture lib required — use `canvas.toDataURL('image/png')` for frames. |
| **Frame sender** | `setInterval(500)`: if canvas has drawn content, POST base64 PNG to `http://localhost:8010/ingest-frame` with `session_id` and `timestamp`. |
| **Right panel** | Three sections: Medicines, Lab Tests, Suggestions. Display whatever the backend returns (Phase 1: last extraction only). |
| **Status bar** | States: `Watching` | `Change Detected` | `Processing` | `Done`. Derive from request/response (e.g. "Processing" while POST in flight, "Done" when response received). |

### 1.3 Deliverables Phase 1

- [ ] Backend runs on 8010; `/ingest-frame` accepts frame, runs dHash + stability, calls Gemini, returns JSON.
- [ ] Frontend: draw on canvas → frames sent every 500ms → displayed structure updates.
- [ ] Manual test: draw "Paracetamol 500mg" etc. and see it appear in Medicines.

---

## Phase 2 — State, Merge, Context & API Contract

**Goal**: Persistent prescription state, contextual prompts, merge engine, new_additions highlighting, production-ready API docs.

### 2.1 PrescriptionState (in-memory)

- **Structure** (Python dataclasses / Pydantic):
  - `patient_info: dict` (name, age, etc.)
  - `medicines: list[dict]` (name, dosage, frequency, etc.)
  - `lab_tests: list[str]`
  - `suggestions: list[str]`
- **Storage** | `dict[session_id, PrescriptionState]` in memory (no DB).
- **Merge rule** | Never delete confirmed fields. For lists: append new items, optionally dedupe by normalized string. For `patient_info`: update only provided keys.

### 2.2 Contextual prompting

- Before calling Gemini, pass **current PrescriptionState** (serialized to JSON) in the prompt.
- Instruction: "Below is the current extracted state. Only add or update; do not remove. Return full updated state plus new_additions[] (items that changed this call)."
- Response schema: `patient_info`, `medicines[]`, `lab_tests[]`, `suggestions[]`, `new_additions[]` (e.g. `[{ "section": "medicines", "value": "..." }]`).

### 2.3 Merge engine

- Parse Gemini JSON; run merge:
  - Apply `new_additions` to the right section.
  - Merge lists (append new, dedupe).
  - Update `patient_info` keys.
- Replace in-memory state for that `session_id`.
- Emit state to SSE (or WebSocket) so frontend updates in real time.

### 2.4 SSE stream

- **Endpoint** | `GET /state?session_id=...` with `Accept: text/event-stream`.
- On each state update (after merge), push one SSE event with JSON: full `PrescriptionState` + optional `new_additions` for this update.
- Frontend: `EventSource('/state?session_id=...')`; on message, update React state and trigger amber highlight for `new_additions` (2s).

### 2.5 New additions highlighting

- Frontend keeps a set of "recently added" item keys (e.g. "medicine-Paracetamol 500mg"). When `new_additions` arrives, add to this set and start a 2s timer; remove after 2s. Render those items with an amber flash style.

### 2.6 API contract for tablet team

- **Document** in `docs/API.md` (or README):
  - **POST /ingest-frame**
    - Input: `{ frame: string (base64 PNG), session_id: string, timestamp: string (ISO8601) }`
    - Output: 202 Accepted; actual OCR result and state are delivered via **SSE**.
  - **GET /state?session_id=...**
    - SSE stream; each event: `data: <PrescriptionState JSON>`.
  - Clarify: tablet client only POSTs frames; all OCR, hashing, stability, state, and merging are server-side.

### 2.7 Config & env

- All tunable: `DHASH_THRESHOLD`, `STABILITY_FRAMES`, `GEMINI_MODEL` in `.env`. API key in `.env` only, never in code.

---

## File Structure (Target)

```
smartparcha-live/
├── PLAN.md                 # This file
├── .env.example
├── backend/
│   ├── .env                # GEMINI_API_KEY, DHASH_THRESHOLD, STABILITY_FRAMES, GEMINI_MODEL
│   ├── requirements.txt
│   ├── config.py
│   ├── main.py             # FastAPI app, /ingest-frame, /state SSE
│   ├── ingest.py           # dHash, stability buffer, trigger OCR
│   ├── ocr.py              # Preprocess, Gemini call, parse JSON
│   └── state.py            # PrescriptionState, merge logic
├── frontend/
│   ├── package.json
│   ├── vite.config.js      # port 3010, proxy /ingest-frame, /state to 8010
│   ├── index.html
│   ├── src/
│   │   ├── main.jsx
│   │   ├── App.jsx         # Layout: canvas | prescription panel; status bar
│   │   ├── Canvas.jsx      # Draw, 500ms capture, POST
│   │   ├── PrescriptionPanel.jsx  # Cards + new_additions highlight
│   │   └── api.js          # ingestFrame(), subscribeState()
│   └── ...
└── docs/
    └── API.md              # Contract for tablet integration
```

---

## Ports & Commands

- **Backend**: `uvicorn main:app --host 0.0.0.0 --port 8010` (from `backend/`)
- **Frontend**: `npm run dev` (Vite port 3010)
- **Proxy**: Frontend dev server proxies `/api` to `http://localhost:8010` so `POST /api/ingest-frame` and `GET /api/state` hit the backend.

---

## Out of Scope (per spec)

- Camera capture, file upload, auth, cloud deployment, EMR integration.

---

## Implementation Order

1. **Plan** (this doc) ✓  
2. **Phase 1 backend**: config, ingest (dHash + stability), ocr (Gemini), `/ingest-frame` returning raw extraction.  
3. **Phase 1 frontend**: Canvas, 500ms POST, display panels, status bar.  
4. **Phase 2 backend**: `PrescriptionState`, merge, contextual prompt, SSE `/state`.  
5. **Phase 2 frontend**: SSE subscription, new_additions amber flash (2s).  
6. **API contract**: `docs/API.md` for tablet team.
