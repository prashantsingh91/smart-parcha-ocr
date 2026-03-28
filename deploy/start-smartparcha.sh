#!/usr/bin/env bash
# Start both RxLens backend and frontend. Both run as children; script stays in foreground.
# On SIGTERM/SIGINT/EXIT both processes are killed. Use with systemd or run directly.

set -e
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
BACKEND_DIR="$PROJECT_ROOT/backend"
FRONTEND_DIR="$PROJECT_ROOT/frontend"

BACKEND_PID=""
FRONTEND_PID=""
cleanup() {
  [[ -n "$FRONTEND_PID" ]] && kill "$FRONTEND_PID" 2>/dev/null || true
  [[ -n "$BACKEND_PID" ]] && kill "$BACKEND_PID" 2>/dev/null || true
  wait "$FRONTEND_PID" "$BACKEND_PID" 2>/dev/null || true
  exit 0
}
trap cleanup SIGTERM SIGINT EXIT

# Start backend (port 8010)
if [[ -x "$BACKEND_DIR/.venv/bin/uvicorn" ]]; then
  (cd "$BACKEND_DIR" && "$BACKEND_DIR/.venv/bin/uvicorn" main:app --host 0.0.0.0 --port 8010) &
  BACKEND_PID=$!
else
  echo "Error: backend venv not found. Run: cd backend && python3 -m venv .venv && pip install -r requirements.txt" >&2
  exit 1
fi
sleep 2

# Start frontend (port 3010) — bind 0.0.0.0 so reachable by server IP
if [[ -f "$FRONTEND_DIR/node_modules/vite/bin/vite.js" ]]; then
  (cd "$FRONTEND_DIR" && node node_modules/vite/bin/vite.js --host 0.0.0.0) &
  FRONTEND_PID=$!
else
  echo "Error: frontend deps not found. Run: cd frontend && npm install" >&2
  cleanup
fi

# Keep running until one of the children exits (or we get a signal)
wait
