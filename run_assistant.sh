#!/usr/bin/env bash
# Start Flagsmith's official MCP server (HTTP mode, no admin key: each assistant sends its person's
# own token) and the assistants web app. Ctrl-C stops both.
#   App:  http://localhost:8800
set -euo pipefail
cd "$(dirname "$0")"
curl -sf -o /dev/null "http://localhost:8010/health/" || { echo "Flagsmith isn't running on http://localhost:8010"; exit 1; }
if [ "${LLM_PROVIDER:-ollama}" = "ollama" ]; then
  curl -sf -o /dev/null "${OLLAMA_URL:-http://localhost:11434}/api/tags" || echo "warning: Ollama isn't reachable; assistants fall back to simple commands"
fi
mkdir -p data
REF="${FLAGSMITH_MCP_REF:-899aa383636d28d426e8e0645d0f06c9e63f60f0}"
env TRANSPORT=http FLAGSMITH_API_URL=http://localhost:8010 MCP_SERVER_URL=http://127.0.0.1:8030 \
    FASTMCP_HOST=127.0.0.1 FASTMCP_PORT=8030 LOG_LEVEL=WARNING \
    uvx --quiet --from "git+https://github.com/Flagsmith/flagsmith.git@${REF}#subdirectory=mcp" flagsmith-mcp \
    >> data/flagsmith-mcp.log 2>&1 &
MCP=$!
for i in $(seq 1 60); do curl -sf -o /dev/null http://127.0.0.1:8030/health && break; sleep 1; done
.venv/bin/python -m uvicorn assistant.server:app --host 127.0.0.1 --port 8800 --log-level warning &
APP=$!
trap 'kill $MCP $APP 2>/dev/null' EXIT INT TERM
echo "Personal Flagsmith agents: http://localhost:8800   (model: $(.venv/bin/python -c 'from assistant import llm; print(llm.label())'))"
wait
