#!/usr/bin/env bash
# Run Harbor twice: on Shipyard's Production flags (8700) and Development flags (8701). Ctrl-C stops both.
set -euo pipefail
cd "$(dirname "$0")"
curl -sf -o /dev/null "http://localhost:8010/health/" || { echo "Flagsmith isn't running on http://localhost:8010"; exit 1; }
[[ -f .flagsmith-users.env ]] || .venv/bin/python scripts/setup_flagsmith.py
HARBOR_ENV=production  .venv/bin/python -m uvicorn harbor.main:app --port 8700 --log-level warning &
P=$!
HARBOR_ENV=development .venv/bin/python -m uvicorn harbor.main:app --port 8701 --log-level warning &
D=$!
trap 'kill $P $D 2>/dev/null' EXIT INT TERM
echo "Harbor (Production flags):  http://localhost:8700"
echo "Harbor (Development flags): http://localhost:8701"
wait
