"""The Scheduler agent, end to end: text -> plan of Flagsmith API calls -> approval -> runs on time as the approver.

Run with tests/run_tests.sh (its own app on :8899). Needs MCP 8030, Harbor (8700/8701), Flagsmith (8010), Ollama (for the free-form check).
Cleans up after itself. Takes ~3 minutes (it waits for jobs to fire).
"""
import asyncio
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
from assistant import changes, team, flagsmith as fs  # noqa: E402

CFG = fs.CFG
A = URL
fails = 0


def check(cond, msg):
    global fails
    print(("PASS " if cond else "FAIL ") + msg)
    fails += 0 if cond else 1


def session(key):
    c = httpx.Client(base_url=A, timeout=120)
    assert c.post("/api/login", json={"email": CFG[f"{key.upper()}_EMAIL"], "password": CFG[f"{key.upper()}_PASSWORD"]}).status_code == 200
    return c


def wait(pred, timeout=90, step=1.0):
    end = time.time() + timeout
    while time.time() < end:
        if (v := pred()):
            return v
        time.sleep(step)
    return None


def last(c, chat):
    m = c.get(f"/api/state?chat={chat}").json()["messages"]
    return m[-1]["id"] if m else 0


def new(c, chat, since):
    return c.get(f"/api/state?chat={chat}&after={since}").json()


def ask(c, chat, text, want_card=True, timeout=300):
    since = last(c, chat)
    c.post(f"/api/chats/{chat}/send", json={"text": text})
    if want_card:   # this request's own card (older cards can still be on screen)
        return wait(lambda: next((x for x in new(c, chat, since)["cards"].values()
                                  if x.get("reason") in (text, None, "") or x.get("reason", "").split()[:2] == text.split()[:2]), None), timeout)
    return wait(lambda: (x := new(c, chat, since)) and any(m["role"] == "assistant" for m in x["messages"]) and x, timeout)


def harbor(port, role):
    h = httpx.Client(base_url=f"http://localhost:{port}")
    h.post("/api/viewing-as", json={"role": role, "plan": "standard"})
    return h.get("/api/context").json()["flags"]


def clean():
    db = sqlite3.connect(TEST_DB)
    db.execute("UPDATE cards SET status='cancelled' WHERE status IN ('proposed','sent')")
    db.execute("DELETE FROM schedules")
    db.commit()
    for env in ("Development", "Production"):
        subprocess.run([sys.executable, str(ROOT / "scripts/fs_as.py"), "smith", "clear-overrides", "dark_mode", env], capture_output=True)
    tok = fs.login(CFG["FLAG_EMAIL"], CFG["FLAG_PASSWORD"])
    for f in asyncio.run(fs.flags(tok, "Production", archived=True)):
        asyncio.run(changes.execute(tok, {"env": "Project", "flag": f["name"], "action": "unarchive", "value": None, "segment": None}))


# remember the flags this test touches and switch them off, so it doesn't depend on (or keep) anyone's manual changes
_tok = fs.login(CFG["FLAG_EMAIL"], CFG["FLAG_PASSWORD"])
from assistant import gateway as _gw  # noqa: E402
with _gw.acting_as("insights"):
    BEFORE = {env: {f["name"]: f["enabled"] for f in asyncio.run(fs.flags(_tok, env))} for env in ("Development", "Production")}
for env, who in (("Development", "flag"), ("Production", "smith")):
    subprocess.run([sys.executable, str(ROOT / "scripts/fs_as.py"), who, "set", "dark_mode", env, "--enabled", "false"], capture_output=True)
clean()
flag = session("flag")
oncall = team.on_call_now()
sre_key = next(k for k in oncall if team.PEOPLE[k]["role"] == "sre")
sre = session(sre_key)
print(f"(on call now: {', '.join(team.PEOPLE[k]['name'] for k in oncall)})")

chats = flag.get("/api/state?chat=scheduler").json()["chats"]
check(not any(c["peer"] == "scheduler" for c in chats), "no separate Scheduler chat: plans arrive in 'My agent'")

# 1. a daily read-only job Flag can approve himself
t0 = time.time()
c1 = ask(flag, "self", "Every day at 9am clean up stale flags")
check(c1 and c1["kind"] == "schedule" and c1["task"] == "stale_flags" and c1["when"]["repeat"] == "daily" and c1["when"]["time"] == "09:00",
      f"plan card in {time.time() - t0:.1f}s: {c1['summary'] if c1 else None}")
check(c1 and any("list_project_features" in x for x in c1["calls"]) and c1["can_apply"], "plan lists the Flagsmith API calls; Flag can schedule it himself")
flag.post(f"/api/cards/{c1['id']}/apply")
sch = flag.get("/api/schedules").json()["schedules"]
check(len(sch) == 1 and "every day at 09:00 (Asia/Kolkata)" in sch[0]["describe"], f"scheduled: {sch[0]['describe'] if sch else None}")

# 2. no time given -> run it now
since = last(flag, "self")
flag.post("/api/chats/self/send", json={"text": "check stale flags"})
rep = wait(lambda: next((m["content"] for m in new(flag, "self", since)["messages"] if m["content"].lstrip("⏰ ").startswith("Stale")), None), 300)
check(rep and "holiday_banner_2025" in rep and "legacy_search_v1" in rep, "no time given: ran the check now and reported the two stale flags")
cards = wait(lambda: (x := new(flag, "self", since)["cards"]) and len(x) >= 2 and x, 30) or {}
check({c["spec"]["flag"] for c in cards.values()} == {"holiday_banner_2025", "legacy_search_v1"}, "archive cards posted in My agent")

# 3. a Production change Flag can't make -> delegated to the on-call SRE, runs as them
c3 = ask(flag, "self", "turn off free_shipping_banner in prod on friday at 6pm")
check(c3 and c3["needs"] == "approval" and c3["can_send"] and c3["when"]["label"].startswith("Fri") and c3["when"]["time"] == "18:00",
      f"Friday 18:00 plan needs approval: {c3['summary'] if c3 else None}")
check(c3 and c3["calls"] == ["update_feature_state(feature=free_shipping_banner, environment=Production, enabled=false)"], f"mapped to {c3['calls'] if c3 else None}")
check(c3 and c3["candidates"][0]["key"] in oncall and team.PEOPLE[c3["candidates"][0]["key"]]["role"] == "sre",
      f"suggests an on-call SRE: {c3['candidates'][0]['name'] if c3 else None}")
flag.post(f"/api/cards/{c3['id']}/send", json={"approver": sre_key, "reason": "weekend promo ends"})
inbox = sre.get("/api/state?chat=flag").json()
rc = inbox["cards"].get(str(c3["id"])) or inbox["cards"].get(c3["id"])
check(rc and rc["can_decide"], f"{team.first(sre_key)} sees it in the chat with Flag's assistant")
sre.post(f"/api/cards/{c3['id']}/decide", json={"approve": True})
jobs = flag.get("/api/schedules").json()["schedules"]
fri = next((j for j in jobs if "free_shipping_banner" in j["describe"]), None)
check(fri and fri["enabled"], f"scheduled after approval: {fri['describe'] if fri else None}")
check(harbor(8700, "customer")["banner"], "nothing changed in Production yet (it's for Friday)")

# 4. jobs actually fire: one as Flag (Development), one as the SRE (Production)
c4 = ask(flag, "self", "in 1 minute turn on dark_mode in dev for staff")
check(c4 and c4["can_apply"], f"1-minute Development job: {c4['summary'] if c4 else None}")
flag.post(f"/api/cards/{c4['id']}/apply")
c5 = ask(flag, "self", "in 1 minute turn on dark_mode in prod for staff")
flag.post(f"/api/cards/{c5['id']}/send", json={"approver": sre_key})
sre.post(f"/api/cards/{c5['id']}/decide", json={"approve": True})
check(not harbor(8701, "staff")["dark_mode"] and not harbor(8700, "staff")["dark_mode"], "before the minute: staff don't have dark mode")
fired = wait(lambda: harbor(8701, "staff")["dark_mode"] and harbor(8700, "staff")["dark_mode"], 150, 5)
check(fired, "both jobs fired on time: staff have dark mode in Development (as Flag) and Production (as the SRE)")
check(not harbor(8700, "customer")["dark_mode"], "customers unaffected")
msgs = [m["content"] for m in flag.get("/api/state?chat=self").json()["messages"]]
check(sum("Scheduled change" in m and "Done" in m for m in msgs) >= 2, "results posted in Flag's My agent chat")
sre_msgs = [m["content"] for m in sre.get("/api/state?chat=self").json()["messages"]]
check(any("Ran Flag's scheduled job with your access" in m for m in sre_msgs), f"{team.first(sre_key)} is told their access was used")

# 5. hand-off from the personal assistant
since = last(flag, "self")
flag.post("/api/chats/self/send", json={"text": "tomorrow at 10am set free_shipping_banner to Free returns this week in dev"})
handed = wait(lambda: any(m["content"] == "→ Scheduler agent" for m in new(flag, "self", since)["messages"]), 300)
c6 = wait(lambda: next((c for c in flag.get("/api/state?chat=self").json()["cards"].values()
                        if "Free returns" in c["summary"]), None), 30)
check(handed and c6 and c6["when"]["time"] == "10:00", "the orchestrator routed it to the Scheduler agent, which made the plan")

# 6. free-form text through the local model
t0 = time.time()
c7 = ask(flag, "self", "could you flip the checkout thing on for the beta folks in development around lunch tomorrow?", timeout=300)
ok7 = c7 and c7["spec"]["params"].get("flag") == "new_checkout" and c7["spec"]["params"].get("segment") == "beta testers" and c7["when"]["time"] == "12:30"
check(ok7, f"free-form via {('model' if c7 else 'nothing')} in {time.time() - t0:.0f}s: {c7['summary'] if c7 else 'no plan'}")

# 7. any user
commit = session("commit")
c8 = ask(commit, "self", "every monday at 9 give me a lifecycle report")
check(c8 and c8["when"]["repeat"] == "weekly" and c8["when"]["day"] == "mon" and c8["can_apply"], "another user (Commit) schedules a weekly lifecycle report")

clean()
for env, who in (("Development", "flag"), ("Production", "smith")):   # put back what was there before the test
    subprocess.run([sys.executable, str(ROOT / "scripts/fs_as.py"), who, "set", "dark_mode", env, "--enabled", str(BEFORE[env]["dark_mode"]).lower()], capture_output=True)
print(f"\n{'ALL PASSED' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
