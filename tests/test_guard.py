"""Pre-approved guardrails: approve once; when the metric breaks the threshold the flag is switched automatically.

Run with tests/run_tests.sh test_guard (its own app on :8899). Needs MCP 8030, Flagsmith (8010). Restores everything.
"""
import json
import subprocess
import sys
import time
from pathlib import Path

import httpx

import os as _os  # noqa: E402
URL = _os.environ.get("ASSISTANT_URL", "http://localhost:8899")
if URL.rstrip("/").endswith(":8800"):
    raise SystemExit("Refusing to run tests against the real app on :8800 — use tests/run_tests.sh")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from assistant import flagsmith as fs, gateway, team  # noqa: E402
import asyncio  # noqa: E402

fails = 0


def check(cond, msg):
    global fails
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    fails += 0 if cond else 1


def session(key):
    c = httpx.Client(base_url=URL, timeout=120)
    c.post("/api/login", json={"email": fs.CFG[f"{key.upper()}_EMAIL"], "password": fs.CFG[f"{key.upper()}_PASSWORD"]})
    return c


def send(c, text):
    m = c.get("/api/state?chat=self").json()["messages"]
    since = m[-1]["id"] if m else 0
    c.post("/api/chats/self/send", json={"text": text})
    for _ in range(300):
        st = c.get(f"/api/state?chat=self&after={since}").json()
        if any(x["role"] in ("assistant", "card") for x in st["messages"]) and not st["typing"]:
            return st, since
        time.sleep(1)
    return st, since


def dev_flag(name):
    with gateway.acting_as("insights"):
        return next(f for f in asyncio.run(fs.flags(TOK, "Development")) if f["name"] == name)



def report_healthy():   # leave Flagsmith Feature Health "healthy" after the simulated outage
    httpx.post(fs.CFG["HEALTH_WEBHOOK_URL"], json={"feature": "new_checkout", "environment": "Development", "status": "healthy",
               "reason": {"text_blocks": [{"title": "test cleanup", "text": "simulated outage over"}], "url_blocks": []}})


TOK = fs.login(fs.CFG["FLAG_EMAIL"], fs.CFG["FLAG_PASSWORD"])
before = dev_flag("new_checkout")["enabled"]
subprocess.run([sys.executable, str(ROOT / "scripts/fs_as.py"), "flag", "set", "new_checkout", "Development", "--enabled", "true"], capture_output=True)
flag = session("flag")

# Production: Flag can't switch it himself -> needs a pre-approval from someone who can
st, _ = send(flag, "if checkout completion drops below 50% in prod, turn new_checkout off")
pc = next((c for c in st["cards"].values() if c["spec"].get("kind") == "guard"), None)
check(pc and pc["can_send"] and pc["candidates"], f"Production guard needs a pre-approval: {pc and pc['summary']}")

# Development: Flag approves it himself; then checkouts start failing
st, since = send(flag, "if checkout completion drops below 50% in dev, turn new_checkout off")
gc = next((c for c in st["cards"].values() if c["spec"].get("kind") == "guard"), None)
check(gc and gc["can_apply"] and "below 50%" in gc["summary"], f"Development guard card: {gc and gc['summary']}")
flag.post(f"/api/cards/{gc['id']}/apply")
ev = ROOT / "data" / "harbor-development.jsonl"
now = time.time()
with open(ev, "a") as fh:
    for i in range(10):
        fh.write(json.dumps({"ts": now, "type": "checkout_started", "variant": "control", "identity": f"guardsim{i}"}) + "\n")
        if i < 3:
            fh.write(json.dumps({"ts": now, "type": "checkout_completed", "variant": "control", "identity": f"guardsim{i}"}) + "\n")
httpx.post("http://localhost:8701/api/health/check")      # the store's monitor reports to Flagsmith Feature Health now
hit = None
for _ in range(25):   # the guard checks every 30 s, reading Flagsmith
    hit = next((m["content"] for m in flag.get(f"/api/state?chat=self&after={since}").json()["messages"] if "tripped" in m["content"]), None)
    if hit:
        break
    time.sleep(3)
check(hit and "30%" in hit and "Flagsmith" in hit, f"guard tripped on Flagsmith Feature Health: {hit}")
check(not dev_flag("new_checkout")["enabled"], "…and new_checkout is now off in Development (Flagsmith)")

# restore
report_healthy()
ev.write_text("".join(l for l in ev.read_text().splitlines(True) if "guardsim" not in l))
subprocess.run([sys.executable, str(ROOT / "scripts/fs_as.py"), "flag", "set", "new_checkout", "Development", "--enabled", str(before).lower()], capture_output=True)
print(f"\n{'ALL PASSED' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
