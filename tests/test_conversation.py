"""Conversation quality: small talk, 'what can you do', direct answers, follow-ups, 'is it safe', reactions.

Run with tests/run_tests.sh (its own app on :8899). Needs MCP 8030, Flagsmith (8010), Ollama.
"""
import re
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
from assistant import flagsmith as fs  # noqa: E402

fails = 0


def check(cond, msg):
    global fails
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    fails += 0 if cond else 1


db = sqlite3.connect(TEST_DB)
db.execute("UPDATE cards SET status='cancelled' WHERE status IN ('proposed','sent')"); db.commit()
c = httpx.Client(base_url=URL, timeout=120)
c.post("/api/login", json={"email": fs.CFG["FLAG_EMAIL"], "password": fs.CFG["FLAG_PASSWORD"]})


def send(text):
    m = c.get("/api/state?chat=self").json()["messages"]
    since = m[-1]["id"] if m else 0
    t0 = time.time()
    c.post("/api/chats/self/send", json={"text": text})
    while time.time() - t0 < 300:
        st = c.get(f"/api/state?chat=self&after={since}").json()
        if any(x["role"] in ("assistant", "card") for x in st["messages"]) and not st["typing"]:
            break
        time.sleep(0.7)
    mine = next(x for x in st["messages"] if x["role"] == "user")
    reply = "\n".join(x["content"] for x in st["messages"] if x["role"] == "assistant")
    sys_ = [x["content"] for x in st["messages"] if x["role"] == "system"]
    print(f"   > {text!r} ({time.time() - t0:.0f}s) {st['reactions'].get(str(mine['id']))} {sys_} {reply[:140]!r}")
    return reply, sys_, st, st["reactions"].get(str(mine["id"]))


r, *_ = send("how are u")
r2, *_ = send("how can u help me?")
check("Things you can ask me" in r2 and "doing great" not in r2.lower(), "“how can u help me?” lists what it can do (not “I'm doing great”)")
check("Development" in r2, "…and says where Flag can change flags himself")
r3, *_ = send("u are so wrong")
check(r3 and r3 != r2 and "doing great" not in r3.lower(), "“u are so wrong” gets a different, sensible reply")
r4, *_ = send("hi")
r5, *_ = send("hi")
check(r5 and r4.strip().lower() != r5.strip().lower(), "saying “hi” twice doesn't get the identical reply")

r, s, st, rx = send("is dark mode on in prod?")
check(r.startswith(("No.", "Yes.")) and "dark_mode" in r and "Production" in r and "•" not in r, "direct answer: " + r)
check(not r.startswith("⏰"), "no ⏰ on an answer you asked for now")
r, s, *_ = send("what about dev?")
check(s and "Development" in r and "dark_mode" in r, f"“what about dev?” → {s} {r}")
r, *_ = send("show flags in dev")
check(not r.startswith("⏰") and "•" in r, "a report asked for now has no ⏰")
r, s, st, rx = send("turn the second one on")
card = next(iter(st["cards"].values()), None)
check(card and card["spec"]["flag"] == "dark_mode" and card["spec"]["env"] == "Development",
      f"“turn the second one on” → {s} → card {card and card['summary']}")
r, s, st, rx = send("actually turn it off")
card = next(iter(st["cards"].values()), None)
check(card and card["spec"]["flag"] == "dark_mode" and card["spec"]["action"] == "turn_off", f"“turn it off” → {s} → {card and card['summary']}")
r, s, st, rx = send("is new_checkout safe to roll out?")
check(r.split("\n")[0].startswith(("Looks safe", "Probably", "Not yet")) and "Checkout" in r and "On call" in r, "safety verdict: " + r.split("\n")[0])
check(rx in ("✅", "👀"), f"requests get a 👀 → ✅ reaction ({rx})")
t0 = time.time()
r, s, st, rx = send("can u turn dark mode on?")
card = next(iter(st["cards"].values()), None)
check(card and card["spec"]["flag"] == "dark_mode" and time.time() - t0 < 120, f"“can u turn dark mode on?” → card in {time.time() - t0:.0f}s")
r, s, *_ = send("what environements am i on")
check("Development" in r and "Production" in r and "watch" not in r.lower(), "“what environments am i on” → your access per environment: " + r.split(chr(10))[0])

# side chat with the on-call SRE's agent: their agent answers, the person gets your message too
sre = next(x["peer"] for x in c.get("/api/state?chat=self").json()["chats"] if x["peer"] != "self")


def side(text):
    n = len(c.get(f"/api/state?chat={sre}").json()["messages"])
    c.post(f"/api/chats/{sre}/send", json={"text": text})
    end = time.time() + 60
    while time.time() < end:
        st = c.get(f"/api/state?chat={sre}").json()
        if len(st["messages"]) >= n + 2 and not st["typing"]:
            break
        time.sleep(0.7)
    print(f"   [side] > {text!r} → {st['messages'][-1]['content'][:150]!r}")
    return st["messages"][-1]


m = side("is there a reason you'd hold off on dark mode?")
check(m["role"] == "peer" and m["content"], "a question in a side chat is answered by the other person's agent")
m = side("are you around right now?")
check(m["role"] == "peer" and m["content"], "…and it can say whether they're around")
# creating flags
r, s_, st, _ = send("can u create a new flag for me?")
check("what should" in r.lower() and "→ Insights agent" not in s_, f"“can u create a new flag for me?” asks what it's for, not a report: {r[:70]!r}")
r, s_, st, _ = send("a banner for the winter sale")
check("winter_sale" in r and "⟨options:" in r, f"…suggests a name: {r.split(chr(10))[0]}")
sug = re.search(r"Create (\w+)", r).group(1)
r, s_, st, _ = send(f"Create {sug}")
card = next(iter(st["cards"].values()), None)
check(card and card["spec"]["action"] == "create" and card["spec"]["flag"] == sug, f"…card: {card and card['summary']}")
r, s_, st, _ = send("create a flag called test_temp_flag_xyz")
card = next(iter(st["cards"].values()), None)
check(card and card["can_apply"], "Flag can create flags himself (project permission)")
c.post(f"/api/cards/{card['id']}/apply")
time.sleep(2)
with __import__("assistant.gateway", fromlist=["x"]).acting_as("insights"):
    tok = fs.login(fs.CFG["FLAG_EMAIL"], fs.CFG["FLAG_PASSWORD"])
    made = [f for f in __import__("asyncio").run(fs.flags(tok, "Development")) if f["name"] == "test_temp_flag_xyz"]
check(made and not made[0]["enabled"], "…applied: the flag exists in Flagsmith, off")
__import__("subprocess").run([sys.executable, str(ROOT / "scripts/delete_flag.py"), "test_temp_flag_xyz"], capture_output=True)   # remove it again
r, *_ = send("i want to create a new flag")
check("→ Insights" not in str(_) and "what should" in r.lower(), "“i want to create a new flag” asks too")
create_agent_reset = send("never mind")
# live "last seen": from Flagsmith sign-ins, flag changes and use of this app, never from a config file
time.sleep(2)
chats = c.get("/api/state?chat=self").json()["chats"]
seen = [x["last_seen"] for x in chats if x["peer"] != "self"]
check(any(x and ("signed in to Flagsmith" in x or "in the assistant" in x or "changed" in x) for x in seen),
      f"chat headers show a live last seen: {[x for x in seen if x][:3]}")
r, s_, st, _ = send("turn on dark_mode in Production for beta testers")
card = next(iter(st["cards"].values()), None)
whys = [w for cand in (card or {}).get("candidates", []) for w in cand["why"]]
check(whys and not any(("working hours" in w or w.startswith("knows ")) for w in whys) and any("last seen" in w or "not seen" in w for w in whys),
      f"approver suggestions use live activity only: {whys[:4]}")
_, _, _, rx = send("thanks!")
check(rx == "❤️", "thanks gets ❤️")

db.execute("UPDATE cards SET status='cancelled' WHERE status IN ('proposed','sent')"); db.commit()
print(f"\n{'ALL PASSED' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
