"""End-to-end: Flag asks his assistant for a Production change; the on-call SRE approves; Harbor changes.

Run with tests/run_tests.sh (its own app on :8899). Needs: Flagsmith (8010), MCP 8030, run_harbor.sh (8700), Ollama (11434).
    .venv/bin/python tests/e2e.py            # uses the local model
    .venv/bin/python tests/e2e.py --rules    # deterministic phrasing only (fast)
Leaves Flagsmith as it found it (removes the override it creates).
"""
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
from assistant import team  # noqa: E402

CFG = dict(l.split("=", 1) for l in (ROOT / ".flagsmith-users.env").read_text().splitlines() if "=" in l and not l.startswith("#"))
A = URL
fails = 0


def check(cond, msg):
    global fails
    print(("PASS " if cond else "FAIL ") + msg)
    fails += 0 if cond else 1


def session(key):
    c = httpx.Client(base_url=A, timeout=30)
    r = c.post("/api/login", json={"email": CFG[f"{key.upper()}_EMAIL"], "password": CFG[f"{key.upper()}_PASSWORD"]})
    assert r.status_code == 200, r.text
    return c


def wait(pred, timeout=240, step=1.0):
    end = time.time() + timeout
    while time.time() < end:
        if (v := pred()):
            return v
        time.sleep(step)
    return None


def harbor(plan):
    c = httpx.Client(base_url="http://localhost:8700")
    c.post("/api/viewing-as", json={"role": "customer", "plan": plan})
    return c.get("/api/context").json()["flags"]


# remember dark_mode's Production default, switch it off for the test, put it back at the end
from assistant import flagsmith as _fs, gateway as _gw  # noqa: E402
import asyncio as _aio  # noqa: E402
with _gw.acting_as("insights"):
    _BEFORE = next(f for f in _aio.run(_fs.flags(_fs.login(CFG["FLAG_EMAIL"], CFG["FLAG_PASSWORD"]), "Production")) if f["name"] == "dark_mode")["enabled"]
subprocess.run([sys.executable, str(ROOT / "scripts/fs_as.py"), "smith", "set", "dark_mode", "Production", "--enabled", "false"], capture_output=True)
subprocess.run([sys.executable, str(ROOT / "scripts/fs_as.py"), "smith", "clear-overrides", "dark_mode", "Production"], capture_output=True)
check(harbor("beta")["dark_mode"] is False, "before: Production dark_mode off for beta testers")

flag = session("flag")
r = flag.post("/api/login", json={"email": "nobody@shipyard.test", "password": "x"})
check(r.status_code in (401, 403), "unknown accounts can't sign in")

st = flag.get("/api/state?chat=self").json()
check(any(c["peer"] == "self" and c["pinned"] for c in st["chats"]), "own assistant chat is pinned by default")
peers = {c["peer"] for c in st["chats"]} - {"self"}
check({"commit", "merge", "debug", "smith", "patch", "hotfix", "revert"} <= peers and not any(c["peer"] == "scheduler" for c in st["chats"]),
      f"chat list: my agent + every other member of the Flagsmith organisation ({len(peers)}, discovered live)")

ask = "Turn on dark_mode in Production for beta testers" if "--rules" in sys.argv else \
      "hey, could you switch dark mode on in prod, but only for our beta testers? they asked for it"
before = max([m["id"] for m in st["messages"]] or [0])
t0 = time.time()
flag.post("/api/chats/self/send", json={"text": ask})
card = wait(lambda: next((c for c in flag.get(f"/api/state?chat=self&after={before}").json()["cards"].values()), None))
check(card is not None, f"assistant prepared a change card ({time.time() - t0:.0f}s)")
if not card:
    print("\n".join(m["content"] for m in flag.get(f"/api/state?chat=self&after={before}").json()["messages"]))
    sys.exit(1)
sp = card["spec"]
check(sp["flag"] == "dark_mode" and sp["env"] == "Production" and sp["segment"] == "beta testers" and sp["action"] == "turn_on",
      f"card is exactly right: {card['summary']}")
check(card["needs"] == "approval" and card["can_send"] and not card["can_apply"], "Flag can't apply it himself: card offers to send for approval")
oncall = set(team.on_call_now())
top = card["candidates"][0]
check(top["role"] == "sre" and (top["key"] in oncall or not oncall), f"top approver is the on-call SRE: {top['name']} ({', '.join(top['why'])})")
check("beta" in card["impact"]["audience"] and card["impact"]["journey"], f"impact: {card['impact']['audience']} · journey {card['impact']['journey']}")

check(flag.post(f"/api/cards/{card['id']}/apply").status_code == 400, "applying it directly is refused")
flag.post(f"/api/cards/{card['id']}/send", json={"approver": top["key"], "reason": "beta testers asked for dark mode"})

sre = session(top["key"])
inbox = sre.get(f"/api/state?chat=flag").json()
rc = next((c for c in inbox["cards"].values() if c["id"] == card["id"]), None)
check(rc and rc["can_decide"], f"{top['name']} sees the request in the chat with Flag's assistant, with Approve/Decline")
peer_msg = next((m for m in inbox["messages"] if m["role"] == "peer" and m["card"] == card["id"]), None)
check(peer_msg and "Flag would like" in peer_msg["content"], "Flag's assistant wrote to them: " + (peer_msg["content"][:90] if peer_msg else ""))
check(harbor("beta")["dark_mode"] is False, "nothing changed in Production before approval")

r = sre.post(f"/api/cards/{card['id']}/decide", json={"approve": True, "note": "fine for beta"})
check(r.status_code == 200 and r.json().get("ok"), "approved, executed with the SRE's own Flagsmith access")
check(wait(lambda: harbor("beta")["dark_mode"], 15), "Harbor Production: beta testers now get dark mode")
check(harbor("standard")["dark_mode"] is False, "Harbor Production: other customers don't")
self_msgs = flag.get("/api/state?chat=self").json()["messages"]
check(any("approved it" in m["content"] for m in self_msgs), "Flag's own assistant told him it's live")
peer_side = flag.get(f"/api/state?chat={top['key']}").json()["messages"]
check(any(m["role"] == "peer" and "approved" in m["content"] for m in peer_side), f"Flag's chat with {top['name'].split()[0]}'s assistant shows the approval")
check(flag.post(f"/api/cards/{card['id']}/decide", json={"approve": True}).status_code == 400, "Flag can't approve his own request")

subprocess.run([sys.executable, str(ROOT / "scripts/fs_as.py"), "smith", "clear-overrides", "dark_mode", "Production"], capture_output=True)
subprocess.run([sys.executable, str(ROOT / "scripts/fs_as.py"), "smith", "set", "dark_mode", "Production", "--enabled", str(_BEFORE).lower()], capture_output=True)
print(f"\n{'ALL PASSED' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
