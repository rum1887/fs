"""Free Flagsmith features in use: analytics, multivariate split, tags, webhooks.

Run with tests/run_tests.sh test_flagsmith_features (its own app on :8899). Needs Flagsmith (8010, with the task
processor and webhooks from scripts/flagsmith_extras.py), MCP 8030, Harbor (8700/8701). Restores what it changes.
"""
import asyncio
import hashlib
import hmac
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
from assistant import flagsmith as fs, gateway  # noqa: E402

fails = 0


def check(cond, msg):
    global fails
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    fails += 0 if cond else 1


c = httpx.Client(base_url=URL, timeout=120)
for _ in range(10):
    if c.post("/api/login", json={"email": fs.CFG["FLAG_EMAIL"], "password": fs.CFG["FLAG_PASSWORD"]}).status_code == 200:
        break
    time.sleep(5)
TOK = fs.login(fs.CFG["FLAG_EMAIL"], fs.CFG["FLAG_PASSWORD"])


def send(text):
    m = c.get("/api/state?chat=self").json()["messages"]
    since = m[-1]["id"] if m else 0
    c.post("/api/chats/self/send", json={"text": text})
    for _ in range(300):
        st = c.get(f"/api/state?chat=self&after={since}").json()
        if any(x["role"] in ("assistant", "card") for x in st["messages"]) and not st["typing"]:
            break
        time.sleep(1)
    return st, "\n".join(x["content"] for x in st["messages"] if x["role"] == "assistant"), since


def run(coro):
    with gateway.acting_as("insights"):
        return asyncio.run(coro)


# 1. analytics: Flagsmith knows which flags the store reads
nc = next(f for f in run(fs.flags(TOK, "Production")) if f["name"] == "new_checkout")
n = run(fs.reads(TOK, nc["id"], "Production"))
check(n is not None and n > 0, f"Flagsmith analytics: new_checkout read {n} times in Production (7 days)")
st, r, _ = send("clean up stale flags")
check("Flagsmith analytics (" in r and "Production" in r.split("Flagsmith analytics (")[1].split(")")[0],
      "the stale-flag check uses Flagsmith's analytics where it has counts: " + r.split("\n")[0][:160])

# 2. tags
check("🔒" in r and "free_shipping_banner" in r.split("🔒")[1], "a flag tagged permanent is never proposed for deletion")
st, r, _ = send("is free_shipping_banner on in prod?")
check("tagged" in r and "permanent" in r, f"answers mention tags: {r}")

# 3. multivariate: Flagsmith's own percentage split
st, r, _ = send("show one_page to 30% of users in dev")
card = next((x for x in st["cards"].values() if x["spec"].get("action") == "set_split"), None)
check(card and card["spec"]["percent"] == 30 and card["can_apply"], f"split card: {card and card['summary']}")
c.post(f"/api/cards/{card['id']}/apply")
time.sleep(2)
sp = run(fs.split(TOK, "Development", "new_checkout"))
check(any(v["value"] == "one_page" and v["percent"] == 30 for v in sp["values"]), f"Flagsmith now splits new_checkout: {sp['values']}")
got = []
for i in range(40):   # 40 different shoppers on the Development store
    h = httpx.Client(base_url="http://localhost:8701")
    h.post("/api/viewing-as", json={"role": "customer", "plan": "standard"})
    got.append(h.get("/api/context").json()["flags"]["checkout"])
share = got.count("one_page") / len(got)
check(0.1 <= share <= 0.55, f"…and the store follows it: {got.count('one_page')} of {len(got)} shoppers got one_page")
send("show one_page to 0% of users in dev")
last = next((x for x in c.get("/api/state?chat=self").json()["cards"].values() if x["spec"].get("percent") == 0 and x["status"] == "proposed"), None)
if last:
    c.post(f"/api/cards/{last['id']}/apply")

# 4. webhooks: Flagsmith says who changed a flag; the watch reacts at once and names them
send("tell me if anyone changes dark_mode in dev for the next 1 hour")
before = next(f for f in run(fs.flags(TOK, "Development")) if f["name"] == "dark_mode")["enabled"]
_, _, since = send("thanks")
subprocess.run([sys.executable, str(ROOT / "scripts/fs_as.py"), "patch", "set", "dark_mode", "Development", "--enabled", str(not before).lower()], capture_output=True)
# Flagsmith's real webhook goes to the main app (:8800); deliver the same signed payload to this test app
payload = json.dumps({"event_type": "FLAG_UPDATED", "data": {"changed_by": fs.CFG["PATCH_EMAIL"],
          "new_state": {"feature": {"name": "dark_mode"}, "environment": {"id": fs.ENVS["Development"]["id"]}, "enabled": not before}}}).encode()
sig = hmac.new(fs.CFG["WEBHOOK_SECRET"].encode(), payload, hashlib.sha256).hexdigest()
t0 = time.time()
check(c.post("/api/hooks/flagsmith", content=payload, headers={"X-Flagsmith-Signature": sig}).status_code == 200, "signed webhook accepted")
check(c.post("/api/hooks/flagsmith", content=payload, headers={"X-Flagsmith-Signature": "nope"}).status_code == 401, "unsigned webhook rejected")
hit = None
for _ in range(20):
    hit = next((m["content"] for m in c.get(f"/api/state?chat=self&after={since}").json()["messages"] if m["content"].startswith("🔔")), None)
    if hit:
        break
    time.sleep(0.5)
check(hit and "Patch Hotfixley, directly in Flagsmith" in hit and time.time() - t0 < 8, f"watch fired in {time.time() - t0:.1f}s, naming who: {hit}")
subprocess.run([sys.executable, str(ROOT / "scripts/fs_as.py"), "flag", "set", "dark_mode", "Development", "--enabled", str(before).lower()], capture_output=True)

print(f"\n{'ALL PASSED' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
