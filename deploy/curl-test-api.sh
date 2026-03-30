#!/usr/bin/env bash
# Curl the backend API with dummy data. Usage: ./curl-test-api.sh [BASE_URL]
# Example: ./curl-test-api.sh http://98.70.41.227:8010

BASE="${1:-http://98.70.41.227:8010}"
SESSION="curl-test-$$"

# Dummy base64: minimal 1x1 PNG
B64='iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=='
# Dummy base64: minimal single-page PDF
PDF_B64='JVBERi0xLjQKMSAwIG9iajw8L1R5cGUvQ2F0YWxvZy9QYWdlcyAyIDAgUj4+ZW5kb2JqCjIgMCBvYmo8PC9UeXBlL1BhZ2VzL0tpZHNbMyAwIFJdL0NvdW50IDE+PmVuZG9iagozIDAgb2JqPDwvVHlwZS9QYWdlL01lZGlhQm94WzAgMCA2MTIgNzkyXS9QYXJlbnQgMiAwIFI+PmVuZG9iagp4cmVmCjAgNAowMDAwMDAwMDAwIDY1NTM1IGYgCjAwMDAwMDAwMDkgMDAwMDAgbiAKMDAwMDAwMDA1MiAwMDAwMCBuIAowMDAwMDAwMTAxIDAwMDAwIG4gCnRyYWlsZXI8PC9TaXplIDQvUm9vdCAxIDAgUj4+CnN0YXJ0eHJlZgoxNzgKJSVFT0YK'

echo "=== 1. GET /health ==="
curl -s "$BASE/health" | head -c 500
echo -e "\n"

echo "=== 2. POST /ingest-frame (dummy PNG) ==="
RESP2="$(curl -s -X POST "$BASE/ingest-frame" \
  -H "Content-Type: application/json" \
  -d "{\"frame\": \"$B64\", \"session_id\": \"$SESSION\", \"timestamp\": \"$(date -Iseconds)\"}")"
echo "$RESP2" | head -c 500
echo -e "\n--- summary ---"
python3 - <<'PY' "$RESP2"
import json,sys
s=sys.argv[1]
try:
  d=json.loads(s)
  print("success:", d.get("success"))
  data=d.get("data") or {}
  print("has data.AI:", isinstance(data.get("AI"), dict))
  print("has data.visitpad:", isinstance(data.get("visitpad"), dict))
  print("status:", d.get("status"))
except Exception as e:
  print("parse_error:", e)
PY
echo -e "\n"

echo "=== 3. POST /ingest-frame (dummy PDF) ==="
RESP3="$(curl -s -X POST "$BASE/ingest-frame" \
  -H "Content-Type: application/json" \
  -d "{\"frame\": \"$PDF_B64\", \"session_id\": \"$SESSION\", \"timestamp\": \"$(date -Iseconds)\"}")"
echo "$RESP3" | head -c 500
echo -e "\n--- summary ---"
python3 - <<'PY' "$RESP3"
import json,sys
s=sys.argv[1]
try:
  d=json.loads(s)
  print("success:", d.get("success"))
  data=d.get("data") or {}
  print("has data.AI:", isinstance(data.get("AI"), dict))
  print("has data.visitpad:", isinstance(data.get("visitpad"), dict))
  print("status:", d.get("status"))
except Exception as e:
  print("parse_error:", e)
PY
echo -e "\n"

echo "=== 4. GET /state/json?session_id=$SESSION ==="
curl -s "$BASE/state/json?session_id=$SESSION" | head -c 800
echo -e "\n"

echo "=== 5. POST /consultations/end (dummy PDF) ==="
RESP5="$(curl -s -X POST "$BASE/consultations/end" \
  -H "Content-Type: application/json" \
  -d "{\"session_id\": \"$SESSION\", \"pages\": [{\"page_id\": \"1\", \"data_base64\": \"$PDF_B64\", \"mime\": \"application/pdf\"}]}")"
echo "$RESP5" | head -c 800
echo -e "\n--- summary ---"
python3 - <<'PY' "$RESP5"
import json,sys
s=sys.argv[1]
try:
  d=json.loads(s)
  print("success:", d.get("success"))
  data=d.get("data") or {}
  print("has data.AI:", isinstance(data.get("AI"), dict))
  print("has data.visitpad:", isinstance(data.get("visitpad"), dict))
except Exception as e:
  print("parse_error:", e)
PY
echo -e "\n"

echo "=== 6. GET /control?session_id=$SESSION ==="
curl -s "$BASE/control?session_id=$SESSION"
echo -e "\n"

echo "Done. Base URL used: $BASE"
