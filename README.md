# smart-parcha-ocr (RxLens)

Real-time handwriting OCR for medical prescriptions. A doctor writes on a digital tablet; this system OCRs the handwriting and keeps a **live, structured transcript** (medicines, lab tests, suggestions) on screen. The prototype uses a **browser drawing canvas** to simulate the tablet; the same API is used for real tablet integration.

- **Backend:** Python, FastAPI — **port 8010**
- **Frontend:** React + Vite — **port 3010**

## Quick start

### 1. Backend

Use the Python virtual environment in `backend/.venv`:

```bash
cd backend
cp ../.env.example .env
# Edit .env and set GEMINI_API_KEY=your_key

# Create venv and install deps (if not already done)
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# Run the API
uvicorn main:app --host 0.0.0.0 --port 8010
```

From `backend/` without activating: `./.venv/bin/uvicorn main:app --host 0.0.0.0 --port 8010`

### 2. Frontend

```bash
cd frontend
npm install
npm run dev
```

Open **http://localhost:3010**. Draw on the left canvas; the right panel updates as the backend runs OCR (after a short stability delay).

### 3. Phase 2 (state merging)

In `backend/.env` set:

```env
USE_MERGE_STATE=true
```

Restart the backend. New items will be merged into the running state and highlighted in amber for 2 seconds.

## Config (.env)

| Variable | Default | Description |
|----------|---------|-------------|
| `GEMINI_API_KEY` | — | **Required.** Google AI API key for Gemini. |
| `DHASH_THRESHOLD` | 8 | Hamming distance above which a frame is considered “changed”. |
| `STABILITY_FRAMES` | 3 | Consecutive changed frames before triggering OCR (stroke finished). |
| `GEMINI_MODEL` | gemini-2.5-flash | Primary Gemini model; see `backend/ocr.py` for fallback chain. |
| `USE_MERGE_STATE` | false | `true` = Phase 2 merge; `false` = Phase 1 replace each time. |

**Gemini OCR:** Set `GEMINI_API_KEY` in `backend/.env` to a valid [Google AI API key](https://aistudio.google.com/apikey). If OCR fails, check the red error banner on the app and the backend logs.

## API for tablet integration

See **[docs/API.md](docs/API.md)** for the contract: `POST /ingest-frame` (frame + session_id + timestamp) and `GET /state` (SSE stream). The tablet client only POSTs frames; OCR and state are server-side.

## Implementation plan

See **[PLAN.md](PLAN.md)** for the two-phase build plan and architecture.
