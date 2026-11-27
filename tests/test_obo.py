"""On-behalf-of authorization: every Flagsmith call needs a signed, scoped, short-lived grant.

Run with tests/run_tests.sh test_obo. The first part runs the broker in this process with enforcement ON.
"""
import asyncio
import os
import sqlite3
import sys
import time
from pathlib import Path

os.environ["AGENT_OBO_ENFORCE"] = "1"
import httpx  # noqa: E402

URL = os.environ.get("ASSISTANT_URL", "http://localhost:8899")
if URL.rstrip("/").endswith(":8800"):
    raise SystemExit("Refusing to run tests against the real app on :8800 — use tests/run_tests.sh")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from assistant import flagsmith as fs, gateway, obo, store  # noqa: E402

fails = 0


def check(cond, msg):
    global fails
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    fails += 0 if cond else 1


def refused(coro_fn) -> str | None:
    try:
        asyncio.run(coro_fn())
        return None
    except obo.NotDelegated as e:
        return str(e)


flag_tok = fs.login(fs.CFG["FLAG_EMAIL"], fs.CFG["FLAG_PASSWORD"])
smith_tok = fs.login(fs.CFG["SMITH_EMAIL"], fs.CFG["SMITH_PASSWORD"])
obo.register("flag", flag_tok)
obo.register("smith", smith_tok)
dev = fs.ENVS["Development"]
write = lambda tok: (lambda: fs.mcp_call(tok, "update_feature_state", {"id__path": 0, "environment": dev["id"], "feature": 0}))

with gateway.acting_as("change"):
    check(refused(lambda: fs.flags(flag_tok, "Development")), "no grant → refused")
    with obo.grant("flag", "agent", ["read"]):
        check(asyncio.run(fs.flags(flag_tok, "Development")) is not None, "read grant → reads work")
        e = refused(write(flag_tok))
        check(e and "write:Development" in e, f"read grant → a write is refused ({e})")
    with obo.grant("flag", "change", ["read", "write:Development"]):
        e = refused(write(flag_tok))
        check(e is not None, "write scope without an approved card → refused")
    with obo.grant("smith", "change", ["read"], card=1):
        e = refused(lambda: fs.flags(flag_tok, "Development"))
        check(e and "not for the holder" in e, "a grant for Smith can't be used with Flag's token")
    with obo.grant("flag", "agent", ["read"], ttl=-1):
        check("expired" in (refused(lambda: fs.flags(flag_tok, "Development")) or ""), "expired grant → refused")
    g = obo.issue("flag", "agent", ["read"])
    sqlite3.connect(store.DB).execute("UPDATE grants SET revoked=1 WHERE id=?", (g["id"],)).connection.commit()
    t = obo.CURRENT.set(g)
    check("revoked" in (refused(lambda: fs.flags(flag_tok, "Development")) or ""), "revoked grant → refused")
    obo.CURRENT.reset(t)
    g = obo.issue("flag", "agent", ["read"])
    forged = dict(g, scopes=["read", "write:Production"], card=99)
    body, _, sig = g["token"].partition(".")
    import base64, json  # noqa: E401,E402
    forged["token"] = base64.urlsafe_b64encode(json.dumps({k: forged[k] for k in ("id", "sub", "act", "for", "scopes", "card", "exp")},
                                                          sort_keys=True).encode()).decode() + "." + sig
    t = obo.CURRENT.set(forged)
    check("signature" in (refused(lambda: fs.flags(flag_tok, "Production")) or ""), "a grant edited to add write access → signature refused")
    obo.CURRENT.reset(t)

# the app: chat turns are read-only; an approval acts as the approver, on behalf of the requester, for that card
c = httpx.Client(base_url=URL, timeout=300)
sre = httpx.Client(base_url=URL, timeout=60)
for cl, who in ((c, "FLAG"), (sre, "SMITH")):
    for _ in range(10):
        if cl.post("/api/login", json={"email": fs.CFG[f"{who}_EMAIL"], "password": fs.CFG[f"{who}_PASSWORD"], "tz": "Asia/Kolkata"}).status_code == 200:
            break
        time.sleep(5)
m = c.get("/api/state?chat=self").json()["messages"]
since = m[-1]["id"] if m else 0
c.post("/api/chats/self/send", json={"text": "turn on dark_mode in Production for beta testers"})
card = None
for _ in range(240):
    st = c.get(f"/api/state?chat=self&after={since}").json()
    card = next((x for x in st["cards"].values() if x["spec"].get("flag") == "dark_mode" and x["status"] == "proposed"), None)
    if card and not st["typing"]:
        break
    time.sleep(1)
db = sqlite3.connect(os.environ.get("ASSISTANT_DB"))
db.row_factory = sqlite3.Row
turn = db.execute("SELECT * FROM grants WHERE sub='flag' AND act='agent' ORDER BY created DESC LIMIT 1").fetchone()
check(turn and turn["scopes"] == '["read"]', "the chat turn ran under a read-only grant for Flag")
writes = db.execute("SELECT COUNT(*) FROM agent_calls WHERE grant_id=? AND tool IN ('update_feature_state','create_segment_override')", (turn["id"],)).fetchone()[0] if turn else -1
check(writes == 0, "…and made no writes")
if card:
    c.post(f"/api/cards/{card['id']}/send", json={"approver": "smith"})
    sre.post(f"/api/cards/{card['id']}/decide", json={"approve": True})
    time.sleep(2)
    g = db.execute("SELECT * FROM grants WHERE card=? AND sub='smith' ORDER BY created DESC LIMIT 1", (card["id"],)).fetchone()
    check(g and g["for_whom"] == "flag" and "write:Production" in g["scopes"] and g["exp"] - g["created"] <= 121,
          "approval: a 2-minute Production write grant for Smith, on behalf of Flag, for this card")
    call = db.execute("SELECT * FROM agent_calls WHERE grant_id=? AND tool='create_segment_override'", (g["id"] if g else "",)).fetchone()
    check(call and call["sub"] == "smith" and call["for_whom"] == "flag" and str(call["card"]) == str(card["id"]),
          "audit: the write is logged as Smith, for Flag, card #%s" % card["id"])
    __import__("subprocess").run([sys.executable, str(ROOT / "scripts/fs_as.py"), "smith", "clear-overrides", "dark_mode", "Production"], capture_output=True)
else:
    check(False, "the agent made a card")
print(f"\n{'ALL PASSED' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
