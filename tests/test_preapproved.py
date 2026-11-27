"""Pre-approved actions: run inside the window, never after it, stop when revoked, re-check access, run at most N
times, refuse permanent deletes, and run under a grant tied to the card. No model, app or network.

    .venv/bin/python tests/test_preapproved.py
"""
import asyncio
import base64
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ["ASSISTANT_DB"] = str(Path(tempfile.mkdtemp()) / "unit.db")
os.environ["AGENT_VAULT_KEY"] = base64.b64encode(b"k" * 32).decode()
os.environ["AGENT_OBO_ENFORCE"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from assistant import changes, obo, preapproved, store, team  # noqa: E402
from assistant import flagsmith as fs  # noqa: E402
from assistant.watch import engine  # noqa: E402

fails = 0


def check(cond, msg):
    global fails
    print(("PASS " if cond else "FAIL ") + msg)
    fails += 0 if cond else 1


team.PEOPLE.clear()
team.PEOPLE.update({"dev": {"name": "Dev One", "email": "dev@x.test"}, "sre": {"name": "Sre Two", "email": "sre@x.test"}})
WS = {"org": 1, "project": 1, "project_name": "x", "envs": {"Development": {"id": 1, "key": "d"}, "Production": {"id": 2, "key": "p"}}}
fs.use_workspace(WS)
ADMIN = {"project": {"admin": True}, "Production": {"admin": True}, "Development": {"admin": True}}
DEV = {"project": {"permissions": ["VIEW_PROJECT"]}, "Development": {"admin": True}}
ran = []


async def fake_normalize(token, raw):
    return {"env": "Project" if raw["action"] in changes.PROJECT_ACTIONS else raw["environment"], "flag": raw["flag"],
            "action": raw["action"], "value": raw.get("value"), "segment": None}


async def fake_execute(token, spec):
    g = obo.CURRENT.get() or {}
    ran.append({"spec": spec, "grant_card": g.get("card"), "sub": g.get("sub"), "for": g.get("for"), "scopes": g.get("scopes"),
                "token": token})
    return f"{changes.summary(spec)}: done"


class _Turn:
    def __init__(self, *_a):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False


changes.normalize, changes.execute, fs.turn = fake_normalize, fake_execute, _Turn
obo._TOKENS.update({"dev": "t-dev", "sre": "t-sre"})
auths = {"dev": {"token": "t-dev", "perms": DEV, "ws": WS}, "sre": {"token": "t-sre", "perms": ADMIN, "ws": WS}}
get_auth = lambda who: auths.get(who)
fire = lambda owner, ref, subject=None: asyncio.run(preapproved.on_fire(owner, ref, subject, get_auth))


def alerts(owner):
    with engine.conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM alerts WHERE owner=? ORDER BY id", (owner,))]


# ---- words ----
w, a, v = preapproved.split("when legacy_search_v1 has no reads for 3 days, archive it, pre-approved for 2 days")
check(w == "when legacy_search_v1 has no reads for 3 days" and a["action"] == "archive" and v == "2 days", "words: watch, action, validity split")
_w, a2, _v = preapproved.split("tell me when an experiment has a winner, then roll out the winner, pre-approved for a week")
check(a2 == {"flag": None, "env": None, "value": "{winner}", "action": "set_value"}, "words: 'roll out the winner' → set the winning variation")
try:
    preapproved.card("dev", ADMIN, "e1", "x", {"action": "delete", "flag": "f"}, time.time() + 60, 1, "")
    check(False, "deletes can't be pre-approved")
except ValueError as e:
    check("can't be undone" in str(e), "safety: permanent deletes can't be pre-approved")

# ---- owner can do it: approve up front, runs once inside the window, then never again ----
cid = preapproved.card("sre", ADMIN, "7", "flags going stale", {"action": "archive", "flag": "legacy_search_v1"}, time.time() + 3600, 1, "")
check(store.card(cid)["needs"] == "self", "card: the owner can make the change, so they pre-approve it themselves")
check(fire("sre", "7") == [], "nothing armed yet: a watch firing does nothing")
preapproved.arm(cid, "sre")
check(fire("sre", "7") == ["ran"] and ran[-1]["spec"]["action"] == "archive", "armed + inside the window → it runs")
check(ran[-1]["grant_card"] == cid and ran[-1]["sub"] == "sre" and "project:write" in ran[-1]["scopes"],
      "it runs under a signed grant tied to this card, with the right scope")
check(fire("sre", "7") == [], "at most once: the second firing does nothing")
check(any("Done automatically" in x["title"] for x in alerts("sre")), "the owner is told it ran")

# ---- someone else's access: needs an approver; runs as the approver, on the owner's behalf ----
cid2 = preapproved.card("dev", DEV, "e3", "new_checkout health", {"action": "turn_off", "flag": "new_checkout", "env": "Production"},
                        time.time() + 3600, 1, "")
check(store.card(cid2)["needs"] == "approval", "card: dev can't change Production, so it needs an approver")
preapproved.arm(cid2, "sre")
fire("dev", "e3")
check(ran[-1]["token"] == "t-sre" and ran[-1]["sub"] == "sre" and ran[-1]["for"] == "dev",
      "it runs with the approver's own access, on the owner's behalf")
check(any("Your pre-approval ran for Dev" in m["content"] for m in store.messages("sre", "self")), "the approver is told it ran")

# ---- expired: never runs; the owner gets the alert and the command to do it by hand ----
cid3 = preapproved.card("sre", ADMIN, "e4", "x", {"action": "turn_on", "flag": "dark_mode", "env": "Production"}, time.time() + 3600, 1, "")
preapproved.arm(cid3, "sre")
with preapproved.conn() as c:
    c.execute("UPDATE preapprovals SET valid_until=? WHERE card=?", (time.time() - 1, cid3))
before = len(ran)
check(fire("sre", "e4") == ["expired"] and len(ran) == before, "expired → it does not run")
check(any("expired" in x["title"] and any('fs do "turn on dark_mode"' in ln for ln in __import__("json").loads(x["body"])["what"])
          for x in alerts("sre")),
      "expired → the owner gets the alert and the exact fs do to run by hand")

# ---- revoked, or the watch stopped: never runs ----
cid4 = preapproved.card("sre", ADMIN, "e5", "x", {"action": "turn_off", "flag": "dark_mode", "env": "Production"}, time.time() + 3600, 3, "")
preapproved.arm(cid4, "sre")
check(preapproved.revoke("sre", cid4) and fire("sre", "e5") == [], "revoked → it does not run")
cid5 = preapproved.card("sre", ADMIN, "e6", "x", {"action": "turn_off", "flag": "dark_mode", "env": "Production"}, time.time() + 3600, 3, "")
preapproved.arm(cid5, "sre")
check(preapproved.revoke_for_watch("sre", "e6") == 1 and fire("sre", "e6") == [], "stopping the watch disarms its pre-approvals")

# ---- access re-checked when it runs ----
cid6 = preapproved.card("dev", DEV, "e8", "x", {"action": "turn_off", "flag": "new_checkout", "env": "Production"}, time.time() + 3600, 1, "")
preapproved.arm(cid6, "sre")
auths["sre"] = {"token": "t-sre", "perms": DEV, "ws": WS}          # the SRE lost Production access after approving
before = len(ran)
check(fire("dev", "e8") == ["failed"] and len(ran) == before, "access is re-checked when it runs: no longer allowed → not run")
check(any(x["severity"] == "critical" and "didn't run" in x["title"] for x in alerts("dev")), "…and the owner is told why, as critical")
auths["sre"] = {"token": "t-sre", "perms": ADMIN, "ws": WS}

# ---- "it" and "the winner" come from what the watch fired about; "at most 2 times" ----
cid7 = preapproved.card("sre", ADMIN, "9", "experiment winners", {"action": "set_value", "flag": None, "env": None, "value": "{winner}"},
                        time.time() + 3600, 2, "")
preapproved.arm(cid7, "sre")
fire("sre", "9", {"type": "flag", "name": "new_checkout", "env": "Development", "winner": "one_page"})
check(ran[-1]["spec"] == {"env": "Development", "flag": "new_checkout", "action": "set_value", "value": "one_page", "segment": None},
      "the action fills the flag, environment and winning variation from the alert")
fire("sre", "9", {"type": "flag", "name": "checkout_v2", "env": "Development", "winner": "b"})
n = len(ran)
fire("sre", "9", {"type": "flag", "name": "other", "env": "Development", "winner": "c"})
check(len(ran) == n, "at most 2 times: the third firing does nothing")

# ---- arming after it expired is refused ----
cid8 = preapproved.card("sre", ADMIN, "e10", "x", {"action": "turn_on", "flag": "f", "env": "Production"}, time.time() - 5, 1, "")
try:
    preapproved.arm(cid8, "sre")
    check(False, "an expired pre-approval can't be armed")
except ValueError:
    check(True, "an expired pre-approval can't be armed")

print(f"\n{'ALL PASSED' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
