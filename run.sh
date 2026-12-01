#!/usr/bin/env bash
# One-command start. First run sets everything up.
set -e
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  python3 -m venv .venv
  .venv/bin/pip install -q -r requirements-local.txt
  .venv/bin/playwright install chromium
fi
[ -f .env ] || cp .env.example .env
echo "JobPilot → http://localhost:8000"
(sleep 2 && open http://localhost:8000 2>/dev/null || true) &
exec .venv/bin/uvicorn app.main:app --port 8000
