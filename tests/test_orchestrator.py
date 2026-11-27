"""Orchestrator routing + the tool gateway.

Run with tests/run_tests.sh (its own app on :8899). Needs MCP 8030, Flagsmith (8010), Ollama (for the free-form and unclear checks).
"""
import asyncio
import sqlite3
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
from assistant import flagsmith as fs, gateway  # noqa: E402

CFG = fs.CFG
fails = 0


def check(cond, msg):
    global fails
    print(("PASS " if cond else "FAIL ") + msg)
    fails += 0 if cond else 1


# 1. every agent may use every Flagsmith tool; Flagsmith (the person's own token) is the only limit
tok = fs.login(CFG["FLAG_EMAIL"], CFG["FLAG_PASSWORD"])


async def try_write(agent):
    with gateway.acting_as(agent):
        try:
            await fs.mcp_call(tok, "update_feature_state", {"id__path": 0, "environment": 0, "feature": 0})
            return "called"
        except gateway.NotAllowed:
            return "blocked"
        except fs.FlagsmithError:
            return "reached Flagsmith"
check(asyncio.run(try_write("insights")) == "reached Flagsmith", "any agent can call any tool; Flagsmith decides (no allow-list)")
check(len(asyncio.run(fs.catalog(tok))) >= 50, f"the agent sees all {len(asyncio.run(fs.catalog(tok)))} Flagsmith MCP tools")

# 2. routing
db = sqlite3.connect(TEST_DB)
db.execute("UPDATE cards SET status='cancelled' WHERE status IN ('proposed','sent')")
db.execute("DELETE FROM schedules"); db.commit()
c = httpx.Client(base_url=URL, timeout=180)
c.post("/api/login", json={"email": CFG["FLAG_EMAIL"], "password": CFG["FLAG_PASSWORD"]})


def last(chat="self"):
    m = c.get(f"/api/state?chat={chat}").json()["messages"]
    return m[-1]["id"] if m else 0


def send(text, chat="self", timeout=300):
    since = last(chat)
    c.post(f"/api/chats/{chat}/send", json={"text": text})
    end = time.time() + timeout
    while time.time() < end:
        st = c.get(f"/api/state?chat={chat}&after={since}").json()
        if any(m["role"] in ("assistant", "card") for m in st["messages"]) and not st["typing"]:
            return st
        time.sleep(1)
    return c.get(f"/api/state?chat={chat}&after={since}").json()


def routed(st):
    return next((m["content"].replace("→ ", "") for m in st["messages"] if m["role"] == "system"), None)


cases = [
    ("Turn on dark_mode in Production for beta testers", "Change agent"),
    ("every day at 9am clean up stale flags", "Scheduler agent"),
    ("clean up stale flags", "Cleanup agent"),
    ("show flags in dev", "Insights agent"),
    ("who can approve dark_mode changes in production?", "Delegation agent"),
    ("what does the lifecycle look like?", "Insights agent"),
    ("can you get the checkout thing going for staff in dev please", "Change agent"),
]
for text, want in cases:
    t0 = time.time()
    st = send(text)
    got = routed(st)
    extra = ""
    if want == "Change agent":
        card = next(iter(st["cards"].values()), None)
        extra = f" → card: {card['summary']}" if card else " → no card"
        ok = got == want and card is not None
    elif want == "Scheduler agent":
        sc = st["cards"]
        ok = got == want and any(x.get("kind") == "schedule" and x["status"] == "proposed" for x in sc.values())
        extra = " → plan card in My agent" if ok else ""
    elif want == "Cleanup agent":
        ok = got == want and len(st["cards"]) >= 2
        extra = f" → {len(st['cards'])} archive cards"
    else:
        ok = got == want and any(m["role"] == "assistant" for m in st["messages"])
    check(ok, f"{text!r} → {got} ({time.time() - t0:.0f}s){extra}")

for small in ("hi", "how are u", "banana"):
    st = send(small)
    reply = next((m["content"] for m in st["messages"] if m["role"] == "assistant"), "")
    check(routed(st) is None and reply and not reply.lower().startswith(("okay", "the user", "what should i watch")),
          f"small talk {small!r} → a real reply, not routed to a working agent: {reply[:60]!r}")
mid = c.get("/api/state?chat=self").json()["messages"]
mid = [m for m in mid if m["role"] == "user"][-1]["id"]
check(c.get("/api/state?chat=self").json()["reactions"].get(str(mid)) in ("👀", "✅", "👋", "😊"), "each message gets an instant reaction")

# the Flagsmith tools agent: any MCP tool from plain words
st = send("list the segments")
r = "\n".join(m["content"] for m in st["messages"] if m["role"] == "assistant")
check("beta" in r.lower() and "staff" in r.lower(), f"“list the segments” → the real segments: {r[:90]!r}")
st = send("create a segment called german_users for users whose country is Germany")
card = next((x for x in st["cards"].values() if x.get("kind") == "tool"), None)
check(card and card["tool"] == "create_project_segment" and card["status"] == "proposed",
      f"“create a segment …” → an approval card for {card and card['tool']} {card and card['args']}, nothing run yet")
st = send("show me the experiments")
exp = "\n".join(m["content"] for m in st["messages"] if m["role"] == "assistant")
check(routed(st) == "Flagsmith tools agent" and "experiment" in exp.lower(), f"“show me the experiments” → asked Flagsmith: {exp[:90]!r}")

ag = c.get("/api/agents").json()
check(len(ag["agents"]) == 11, "Agents panel lists 11 agents")

db.execute("UPDATE cards SET status='cancelled' WHERE status IN ('proposed','sent')"); db.execute("DELETE FROM schedules"); db.commit()
print(f"\n{'ALL PASSED' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
