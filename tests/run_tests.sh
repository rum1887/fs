#!/usr/bin/env bash
# Runs the test suites against a SEPARATE assistants app (:8899) with its own database,
# so tests never post into, or approve anything in, the chats people are using on :8800.
# Shares Flagsmith (8010), the MCP server (8030), Harbor (8700/8701) and Ollama; flag changes are restored afterwards.
#
#   tests/run_tests.sh                     all suites
#   tests/run_tests.sh test_conversation   one suite
set -u
cd "$(dirname "$0")/.."
export ASSISTANT_DB="$PWD/data/test-assistant.db" ASSISTANT_URL="http://localhost:8899"
export AGENT_OBO_ENFORCE=0   # the test scripts read Flagsmith directly to check results; the app under test enforces OBO
rm -f "$ASSISTANT_DB"
.venv/bin/python scripts/connect_directory.py > /dev/null   # the test app's own vault gets the directory connector
AGENT_OBO_ENFORCE=1 .venv/bin/python -m uvicorn assistant.server:app --host 127.0.0.1 --port 8899 --log-level warning > data/test-app.log 2>&1 &
APP=$!
# whatever the tests do (or if one crashes), every flag goes back to how it was
.venv/bin/python scripts/flag_snapshot.py save data/flags-before-tests.json
trap 'kill $APP 2>/dev/null; .venv/bin/python scripts/flag_snapshot.py restore data/flags-before-tests.json' EXIT
for _ in $(seq 30); do curl -s -o /dev/null localhost:8899/ && break; sleep 0.5; done

suites=("$@"); [ ${#suites[@]} -eq 0 ] && suites=(e2e test_orchestrator test_conversation test_scheduler_agent test_watch_workflow test_guard test_flagsmith_features test_connectors test_obo)
status=0
for s in "${suites[@]}"; do
  echo "=== $s"
  args=(); [ "$s" = e2e ] && args=(--rules)
  .venv/bin/python "tests/$s.py" ${args[@]+"${args[@]}"} | grep -E "FAIL|PASSED|FAILED|Refusing" || status=1
  [ "${PIPESTATUS[0]}" -ne 0 ] && status=1
done
exit $status
