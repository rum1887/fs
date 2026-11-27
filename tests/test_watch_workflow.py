"""Background watchers and multi-step workflows, end to end (~4 minutes of real time).

Run with tests/run_tests.sh (its own app on :8899). Needs MCP 8030, Harbor (8700/8701), Flagsmith (8010). Restores flags afterwards.
"""
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx

# Never the real app: tests/run_tests.sh starts a separate app on :8899 with its own database.
import os as _os  # noqa: E402
URL = _os.environ.get("ASSISTANT_URL", "http://localhost:8899")
TEST_DB = _os.environ.get("ASSISTANT_DB", str(Path(__file__).resolve().parent.parent / "data" / "test-assistant.db"))
if URL.rstrip("/").endswith(":8800"):
    raise SystemExit("Refusing to run tests against the real app on :8800 — use tests/run_tests.sh")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from assistant import flagsmith as fs, team  # noqa: E402

CFG = fs.CFG
fails = 0
PY = sys.executable


def check(cond, msg):
    global fails
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    fails += 0 if cond else 1


def session(key):
    c = httpx.Client(base_url=URL, timeout=120)
    assert c.post("/api/login", json={"email": CFG[f"{key.upper()}_EMAIL"], "password": CFG[f"{key.upper()}_PASSWORD"]}).status_code == 200
    return c


def wait(pred, timeout=60, step=2):
    end = time.time() + timeout
    while time.time() < end:
        if (v := pred()):
            return v
        time.sleep(step)
    return None


def last(c):
    m = c.get("/api/state?chat=self").json()["messages"]
    return m[-1]["id"] if m else 0


def msgs(c, since):
    return c.get(f"/api/state?chat=self&after={since}").json()


def send(c, text, timeout=300):
    since = last(c)
    c.post("/api/chats/self/send", json={"text": text})
    wait(lambda: (x := msgs(c, since)) and any(m["role"] in ("assistant", "card") for m in x["messages"]) and not x["typing"], timeout, 1)
    return since


def fs_as(who, *args):
    subprocess.run([PY, str(ROOT / "scripts/fs_as.py"), who, *args], capture_output=True)


def harbor(port, role="customer", plan="standard"):
    h = httpx.Client(base_url=f"http://localhost:{port}")
    h.post("/api/viewing-as", json={"role": role, "plan": plan})
    return h.get("/api/context").json()["flags"]


def restore():
    db = sqlite3.connect(TEST_DB)
    for t in ("UPDATE cards SET status='cancelled' WHERE status IN ('proposed','sent')", "UPDATE watchers SET active=0",
              "UPDATE workflows SET status='cancelled' WHERE status IN ('running','paused')", "DELETE FROM schedules"):
        try:
            db.execute(t)
        except sqlite3.OperationalError:
            pass
    db.commit()
    for env, who in (("Development", "flag"), ("Production", "smith")):
        for f in ("dark_mode", "new_checkout"):
            fs_as("smith", "clear-overrides", f, env)
        fs_as(who, "set", "dark_mode", env, "--enabled", "false")


from assistant import gateway as _gw  # noqa: E402
import asyncio as _aio  # noqa: E402
with _gw.acting_as("insights"):   # what dark_mode was before the test, to put back at the very end
    _tk = fs.login(CFG["FLAG_EMAIL"], CFG["FLAG_PASSWORD"])
    BEFORE = {e: next(f for f in _aio.run(fs.flags(_tk, e)) if f["name"] == "dark_mode")["enabled"] for e in ("Development", "Production")}
restore()
flag, sre_key = session("flag"), next(k for k in team.on_call_now() if team.PEOPLE[k]["role"] == "sre")
sre = session(sre_key)
print(f"(on-call SRE: {team.PEOPLE[sre_key]['name']})")

# ---------------- watchers ----------------
since = send(flag, "tell me if anyone changes dark_mode in Production for the next 2 days")
st = msgs(flag, since)
check(any(m["content"] == "→ Watcher agent" for m in st["messages"]) and any("Watching #" in m["content"] for m in st["messages"]),
      "routed to the Watcher agent and started a 2-day watch")
check(any("until" in m["content"] and "Watching #" in m["content"] for m in st["messages"]), "the watch says when it ends")
since = send(sre, "notify me today when someone asks me to approve something")
check(any("Watching #" in m["content"] for m in msgs(sre, since)["messages"]), f"{team.first(sre_key)} watches for approval requests")

since = last(flag)
fs_as(sre_key, "set", "dark_mode", "Production", "--enabled", "true")      # directly in Flagsmith, not via the assistants
hit = wait(lambda: next((m["content"] for m in msgs(flag, since)["messages"] if m["content"].startswith("🔔")), None), 40)
check(hit and "turned on" in hit and "outside the assistants" in hit, f"change made directly in Flagsmith → {hit}")

since, since_sre = last(flag), last(sre)
s2 = send(flag, "turn on dark_mode in Production for beta testers")
card = next(iter(msgs(flag, s2)["cards"].values()))
flag.post(f"/api/cards/{card['id']}/send", json={"approver": sre_key})
ping = wait(lambda: next((m["content"] for m in msgs(sre, since_sre)["messages"] if m["content"].startswith("🔔")), None), 30)
check(ping and "asking you to approve" in ping, f"{team.first(sre_key)} got pinged: {ping}")
sre.post(f"/api/cards/{card['id']}/decide", json={"approve": True})
hit2 = wait(lambda: next((m["content"] for m in msgs(flag, since)["messages"] if m["content"].startswith("🔔") and "beta" in m["content"]), None), 40)
check(hit2 and f"{team.first(sre_key)} through the assistants, asked by Flag" in hit2, f"change via the assistants → {hit2}")

since = send(flag, "keep an eye on the banner")
st = msgs(flag, since)
check(any("Which flag" in m["content"] and "⟨options:" in m["content"] for m in st["messages"]), "vague watch → asks which flag")
since = send(flag, "free_shipping_banner")
check(any("which environment" in m["content"] for m in msgs(flag, since)["messages"]), "…then which environment")
since = send(flag, "Production")
check(any("For how long" in m["content"] and "⟨options:" in m["content"] for m in msgs(flag, since)["messages"]), "…then for how long (no duration given)")
since = send(flag, "Next 2 days")
check(any("Watching #" in m["content"] and "free_shipping_banner" in m["content"] for m in msgs(flag, since)["messages"]), "…then watches it for 2 days")
since = send(flag, "watch new_checkout in dev for the next 1 minute")
check(any("Watching #" in m["content"] for m in msgs(flag, since)["messages"]), "a 1-minute watch")
gone = wait(lambda: next((m["content"] for m in msgs(flag, since)["messages"] if "Stopped watching" in m["content"]), None), 100, 5)
check(gone and "time you set is up" in gone, f"…stops by itself when the time is up: {gone}")
restore()

# ---------------- workflows ----------------
since = send(flag, "Roll out dark_mode in dev: staff, then beta testers, then everyone, 1 minute apart")
st = msgs(flag, since)
wc = next((c for c in st["cards"].values() if c.get("kind") == "workflow"), None)
check(any(m["content"] == "→ Workflow agent" for m in st["messages"]) and wc and [s["segment"] for s in wc["steps"]] == ["staff", "beta testers", None],
      f"rollout plan: {wc['summary'] if wc else None}")
check(wc and wc["can_apply"] and "delete_feature_segment" in " ".join(wc["steps"][2]["calls"]), "Flag can start it; last step removes the step overrides")
flag.post(f"/api/cards/{wc['id']}/apply")

since_p = send(flag, "roll out dark_mode in production: staff, then everyone, 1 minute apart")
pc = next((c for c in msgs(flag, since_p)["cards"].values() if c.get("kind") == "workflow"), None)
check(pc and pc["can_send"], "Production rollout needs the SRE's approval")
flag.post(f"/api/cards/{pc['id']}/send", json={"approver": sre_key})
sre.post(f"/api/cards/{pc['id']}/decide", json={"approve": True})

check(wait(lambda: harbor(8701, "staff")["dark_mode"], 30), "step 1 (Dev): staff get dark mode")
check(not harbor(8701, "customer", "beta")["dark_mode"] and not harbor(8701)["dark_mode"], "…beta testers and customers not yet")
check(wait(lambda: harbor(8700, "staff")["dark_mode"], 30), "Production step 1 ran as the SRE: staff get dark mode")
check(wait(lambda: harbor(8701, "customer", "beta")["dark_mode"], 90, 5), "step 2 (Dev, a minute later): beta testers too")
check(wait(lambda: harbor(8701)["dark_mode"], 90, 5), "step 3 (Dev): everyone")
check(wait(lambda: harbor(8700)["dark_mode"], 60, 5), "Production step 2 (as the SRE): everyone")
done = wait(lambda: (x := [m["content"] for m in msgs(flag, since)["messages"] if "finished" in m["content"]]) and len(x) >= 2 and x, 60)
check(done and len(done) >= 2, f"both workflows report finished ({len(done or [])})")
from assistant import gateway  # noqa: E402
with gateway.acting_as("insights"):   # the test reads Flagsmith as a read-only agent, like everything else
    f = __import__("asyncio").run(fs.flag(fs.login(CFG["FLAG_EMAIL"], CFG["FLAG_PASSWORD"]), "Development", "dark_mode"))
check(f["enabled"] and not f["segment_overrides"], "Flagsmith Dev: dark_mode on by default, step overrides removed")
restore()

# ---------------- the health gate ----------------
since = send(flag, "set new_checkout to one_page in dev for staff, then everyone, 1 minute apart")
gc = next((c for c in msgs(flag, since)["cards"].values() if c.get("kind") == "workflow"), None)
flag.post(f"/api/cards/{gc['id']}/apply")
check(wait(lambda: harbor(8701, "staff")["checkout"] == "one_page", 30), "checkout rollout step 1: staff get one_page")
ev = ROOT / "data" / "harbor-development.jsonl"      # simulated shoppers: one_page converts badly
with open(ev, "a") as fh:
    now = time.time()
    for i in range(10):
        fh.write(json.dumps({"ts": now, "type": "checkout_started", "variant": "one_page", "identity": f"sim{i}"}) + "\n")
        fh.write(json.dumps({"ts": now, "type": "checkout_started", "variant": "control", "identity": f"simc{i}"}) + "\n")
        fh.write(json.dumps({"ts": now, "type": "checkout_completed", "variant": "control", "identity": f"simc{i}"}) + "\n")
        if i < 2:
            fh.write(json.dumps({"ts": now, "type": "checkout_completed", "variant": "one_page", "identity": f"sim{i}"}) + "\n")
httpx.post("http://localhost:8701/api/health/check")      # the store's monitor reports to Flagsmith Feature Health
paused = wait(lambda: next((m["content"] for m in msgs(flag, since)["messages"] if "paused before" in m["content"]), None), 100, 5)
check(paused and "⟨options:Continue|Stop⟩" in paused, f"health gate paused the rollout: {paused.split(chr(10))[0] if paused else None}")
check(harbor(8701)["checkout"] == "control", "customers stayed on the old checkout")
since = send(flag, "Stop")
check(any("Stopped workflow" in m["content"] for m in msgs(flag, since)["messages"]), "“Stop” ends the workflow")

restore()
httpx.post(CFG["HEALTH_WEBHOOK_URL"], json={"feature": "new_checkout", "environment": "Development", "status": "healthy",
           "reason": {"text_blocks": [{"title": "test cleanup", "text": "simulated outage over"}], "url_blocks": []}})
with open(ev) as fh:  # remove the simulated events
    keep = [l for l in fh if '"identity": "sim' not in l]
ev.write_text("".join(keep))
for env, who in (("Development", "flag"), ("Production", "smith")):
    fs_as(who, "set", "dark_mode", env, "--enabled", str(BEFORE[env]).lower())
print(f"\n{'ALL PASSED' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
