"""Clean slate for a demo: empty every chat, cancel cards/schedules/watches/workflows, and put
Shipyard's flags back to their defaults in Flagsmith (no overrides, dark_mode off, nothing archived).

    .venv/bin/python scripts/reset_demo.py        (restart run_assistant.sh afterwards)
"""
import asyncio
import sqlite3
import subprocess
import sys
from pathlib import Path

import os
os.environ.setdefault("AGENT_OBO_ENFORCE", "0")   # an admin script, not an agent
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from assistant import changes, gateway, flagsmith as fs  # noqa: E402

db = sqlite3.connect(ROOT / "data" / "assistant.db")
for table in ("messages", "cards", "schedules", "runs", "watches", "alerts", "preapprovals", "workflows", "agent_calls", "reads", "memory", "pins",
              "followups", "escalations"):
    try:
        db.execute(f"DELETE FROM {table}")
    except sqlite3.OperationalError:
        pass
db.commit()
fs_as = lambda *a: subprocess.run([sys.executable, str(ROOT / "scripts/fs_as.py"), *a], capture_output=True)
for env, who in (("Development", "flag"), ("Production", "smith")):
    for f in ("dark_mode", "new_checkout", "free_shipping_banner"):
        fs_as("smith", "clear-overrides", f, env)
    fs_as(who, "set", "dark_mode", env, "--enabled", "false")
    fs_as(who, "set", "free_shipping_banner", env, "--enabled", "true", "--value", "Free shipping over $50")
    fs_as(who, "set", "new_checkout", env, "--enabled", "true", "--value", "control")
tok = fs.login(fs.CFG["FLAG_EMAIL"], fs.CFG["FLAG_PASSWORD"])
with gateway.acting_as("cleanup"):
    for f in asyncio.run(fs.flags(tok, "Production", archived=True)):
        asyncio.run(changes.execute(tok, {"env": "Project", "flag": f["name"], "action": "unarchive", "value": None, "segment": None}))
for p in (ROOT / "data").glob("harbor-*.jsonl"):
    p.write_text("")
print("clean: chats, cards, schedules, watches, workflows cleared; Shipyard flags back to defaults")

# flags deleted during a demo (e.g. stale-flag cleanup) come back, with their tags
import importlib.util  # noqa: E402
import httpx  # noqa: E402
spec = importlib.util.spec_from_file_location("setup_flagsmith", ROOT / "scripts" / "setup_flagsmith.py")
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)
adm = dict(l.split("=", 1) for l in (Path(os.environ.get("FLAGSMITH_ADMIN_ENV", ROOT.parent / "flagshield" / ".flagsmith.env"))).read_text().splitlines() if "=" in l and not l.startswith("#"))
atok = httpx.post(fs.API + "/auth/login/", json={"email": adm["FLAGSMITH_ADMIN_EMAIL"], "password": adm["FLAGSMITH_ADMIN_PASSWORD"]}).json()["key"]
a = httpx.Client(base_url=fs.API, headers={"Authorization": f"Token {atok}"}, timeout=15)
have = {f["name"] for f in a.get(f"/projects/{fs.PID}/features/?page_size=100").json()["results"]}
for name, enabled, value, desc in setup.FLAGS:
    if name not in have:
        body = {"name": name, "default_enabled": enabled, "description": desc}
        if value is not None:
            body["initial_value"] = value
        a.post(f"/projects/{fs.PID}/features/", json=body)
        print(f"recreated {name}")
subprocess.run([sys.executable, str(ROOT / "scripts" / "flagsmith_extras.py")], capture_output=True)
print("demo flags present and tagged")
