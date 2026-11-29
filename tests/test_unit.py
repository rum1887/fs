"""Fast unit tests: pure logic only. No model, no running app, no Flagsmith. Run on every change (CI).

    .venv/bin/python tests/test_unit.py
Model behaviour is measured by the evals (evals/run.py), not here.
"""
import base64
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from zoneinfo import ZoneInfo

os.environ["ASSISTANT_DB"] = str(Path(tempfile.mkdtemp()) / "unit.db")
os.environ["AGENT_VAULT_KEY"] = base64.b64encode(b"k" * 32).decode()    # no keychain needed
os.environ["AGENT_OBO_ENFORCE"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from assistant import flagsmith as fs, obo, preapproved, scheduler_agent, vault, watcher_agent  # noqa: E402
from assistant.agent import CLAIM, tools_now  # noqa: E402

fails = 0


def check(cond, msg):
    global fails
    print(("PASS " if cond else "FAIL ") + msg)
    fails += 0 if cond else 1


def refused(tool, args=None, token="t-flag"):
    try:
        obo.check(token, tool, args or {})
        return None
    except obo.NotDelegated as e:
        return str(e)


IST = ZoneInfo("Asia/Kolkata")

# ---- on-behalf-of grants ----
obo._TOKENS.update({"flag": "t-flag", "smith": "t-smith"})
check(refused("list_project_features") is not None, "obo: no grant → refused")
with obo.grant("flag", "agent", ["read"]):
    check(refused("list_project_features") is None, "obo: read grant allows reads")
    dev = next(iter(fs.ENVS.values()), {"id": 1})
    check("write:" in (refused("update_feature_state", {"environment": dev["id"]}) or ""), "obo: read grant refuses a write")
with obo.grant("flag", "change", ["read", "write:Development"]):
    check(refused("update_feature_state", {"environment": fs.ENVS.get("Development", {"id": 1})["id"]}) is not None,
          "obo: a write without an approved card is refused")
with obo.grant("flag", "change", ["read", "write:Development"], card=7):
    check(refused("update_feature_state", {"environment": fs.ENVS.get("Development", {"id": 1})["id"]}) is None,
          "obo: a write for an approved card is allowed")
with obo.grant("smith", "change", ["read"], card=1):
    check("not for the holder" in (refused("list_project_features") or ""), "obo: Smith's grant can't be used with Flag's token")
with obo.grant("flag", "agent", ["read"], ttl=-1):
    check("expired" in (refused("list_project_features") or ""), "obo: expired grants are refused")
g = obo.issue("flag", "agent", ["read"])
body, _, sig = g["token"].partition(".")
forged = json.loads(base64.urlsafe_b64decode(body)) | {"scopes": ["read", "write:Production"], "card": 9}
t = obo.CURRENT.set({**g, "token": base64.urlsafe_b64encode(json.dumps(forged, sort_keys=True).encode()).decode() + "." + sig})
check("signature" in (refused("list_project_features") or ""), "obo: an edited grant fails its signature")
obo.CURRENT.reset(t)
check(obo.needed_scope("create_feature", {}) == "project:create" and obo.needed_scope("rest:delete_feature", {}) == "project:delete",
      "obo: project-level scopes")

# ---- vault ----
vault.put("u1", "demo", {"secret": "s3cret"})
check(vault.get("u1", "demo") == {"secret": "s3cret"}, "vault: round trip")
import sqlite3  # noqa: E402
from assistant import store  # noqa: E402
raw = sqlite3.connect(store.DB).execute("SELECT secret FROM credentials WHERE owner='u1'").fetchone()[0]
check(b"s3cret" not in raw, "vault: encrypted at rest")
sqlite3.connect(store.DB).execute("INSERT INTO credentials SELECT 'u2', connector, nonce, secret, label, created, NULL FROM credentials WHERE owner='u1'").connection.commit()
try:
    vault.get("u2", "demo")
    check(False, "vault: a ciphertext moved to another owner must not decrypt")
except Exception:
    check(True, "vault: a ciphertext moved to another owner doesn't decrypt")

# ---- environments from any project ----
with fs.workspace({"org": 1, "project": 9, "project_name": "x", "envs": {"QA": {"id": 1, "key": "a"}, "Staging": {"id": 2, "key": "b"},
                                                                          "prod-eu": {"id": 3, "key": "c"}}}):
    check(fs.prod() == "prod-eu" and fs.dev() == "QA", "workspace: finds the production-like and main dev environments")
    check(fs.env_from_text("roll it out on staging") == "Staging" and fs.env_from_text("in prod") == "prod-eu", "workspace: environments from words")
    check(fs.env_from_text("for live users") is None, "workspace: 'live' alone isn't an environment")
    envs = json.dumps(tools_now())
    check('"QA", "Staging", "prod-eu"' in envs, "agent tools list this project's environments")

# ---- time and duration parsing ----
w = scheduler_agent.parse_when("every day at 9am", IST)
check(w and w["repeat"] == "daily" and w["time"] == "09:00", "schedule: every day at 9am")
w = scheduler_agent.parse_when("every weekday at 8:30", IST)
check(w and w["repeat"] == "weekdays" and w["time"] == "08:30", "schedule: every weekday at 8:30")
found, exp, _ = watcher_agent.parse_duration("for the next 2 days", IST)
check(found and exp and 47 <= (exp - time.time()) / 3600 <= 49, "watch: for the next 2 days")
found, exp, _ = watcher_agent.parse_duration("watch dark_mode in production", IST)
check(not found, "watch: no duration given → none assumed")

# ---- guardrails are watches with a pre-approved action ----
w, a, v = preapproved.split("if new_checkout goes unhealthy in production, turn it off, pre-approved until tonight")
check(a["action"] == "turn_off" and v == "tonight" and "unhealthy" in w, "guardrail: a health watch + a pre-approved turn-off")

# ---- honesty guard ----
check(CLAIM.search("I've turned on dark mode for staff") and CLAIM.search("dark_mode is now on"), "honesty: done-claims are caught")
check(not CLAIM.search("I've prepared a card to turn on dark mode; it needs approval."), "honesty: describing a card isn't a claim")

print(f"\n{'ALL PASSED' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
