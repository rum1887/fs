"""Replay tests for the event watcher: Flagsmith audit records in, alerts out. No model, app or network.

    .venv/bin/python tests/test_watch_engine.py
"""
import asyncio
import json
import base64
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ["ASSISTANT_DB"] = str(Path(tempfile.mkdtemp()) / "unit.db")
os.environ["AGENT_VAULT_KEY"] = base64.b64encode(b"k" * 32).decode()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from assistant import store, team  # noqa: E402
from assistant.watch import engine, events  # noqa: E402

fails = 0


def check(cond, msg):
    global fails
    print(("PASS " if cond else "FAIL ") + msg)
    fails += 0 if cond else 1


# ---- every Flagsmith template parses back into its fields ----
bad = []
for kind, action, tmpl, fields in events.TEMPLATES:
    sample = tmpl.replace("%%", "%")
    vals = {f: f"v_{f}" for f in fields}
    for f in fields:
        sample = sample.replace("%s", vals[f], 1)
    ev = events.classify({"id": 1, "log": sample})
    if ev["kind"] != kind or any(ev.get(f) != v for f, v in vals.items()):
        bad.append((tmpl, ev["kind"], {f: ev.get(f) for f in fields}))
check(not bad, f"events: all {len(events.TEMPLATES)} Flagsmith templates parse to the right kind and fields {bad[:2]}")
h = events.classify({"id": 2, "log": "Health status changed to UNHEALTHY for feature new_checkout in environment Production.\n\n"
                                      "Provided by Grafana\n\nReason:\ncheckout completion 41% < 70%"})
check(h["kind"] == "health" and h["status"] == "unhealthy" and "41%" in h["reason"] and h["provider"] == "Grafana",
      "events: Feature Health status, provider and reason")
check(events.classify({"id": 3, "log": "Something Flagsmith adds next year", "related_object_type": "SEGMENT"})["kind"] == "segment",
      "events: an unknown message still gets its kind from the object type")

# ---- people and permissions ----
team.PEOPLE.clear()
team.PEOPLE.update({"flag": {"name": "Flag Shipworth", "email": "flag@x.test"}, "smith": {"name": "Smith R", "email": "smith@x.test"},
                    "admin": {"name": "Admin", "email": "admin@x.test", "org_role": "admin"}})
team.ENV_ACCESS.clear()
team.ENV_ACCESS.update({"Development": {"flag": {"admin": True}}, "Production": {"smith": {"admin": True}}})
PROJ = {"id": 1, "name": "shipyard"}


def rec(i, log, env=None, author="smith@x.test"):
    return {"id": i, "log": log, "project": PROJ, "environment": {"name": env, "api_key": "k"} if env else None,
            "author": {"email": author, "first_name": author.split("@")[0].title()}, "created_date": "2026-11-27T10:00:00Z"}


def alerts_for(owner):
    with engine.conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM alerts WHERE owner=? ORDER BY id", (owner,))]


no_auth = lambda _o: None
flush = lambda: asyncio.run(engine.flush(no_auth, now=time.time() + 60))

w_seg = engine.create("flag", 1, {"kinds": ["segment"], "actions": ["updated"]}, "segment edits", "tell me if anyone edits a segment", None)
w_prod = engine.create("flag", 1, {"kinds": ["flag_state"], "feature": "dark_mode", "environment": "Production"}, "dark_mode prod", "", None)
w_del = engine.create("smith", 1, {"kinds": ["flag"], "actions": ["deleted"], "not_me": True}, "flag deletions", "", None)
w_auth = engine.create("admin", 1, {"kinds": ["auth"], "actions": ["locked_out"]}, "lockouts", "", None)
w_old = engine.create("flag", 1, {"kinds": ["segment"]}, "expired", "", time.time() - 10)

engine.ingest(rec(100, "Segment updated: beta testers"))
engine.ingest(rec(100, "Segment updated: beta testers"))            # Flagsmith retried the same record
flush()
a = alerts_for("flag")
check(len(a) == 1 and w_seg in __import__("json").loads(a[0]["body"])["watches"] and "beta testers" in a[0]["title"],
      "engine: a segment edit → one alert, retries ignored")
check("Smith" in a[0]["title"], "engine: the alert says who did it")

for i in range(101, 106):                                            # a burst: five edits in a few seconds
    engine.ingest(rec(i, "Segment updated: staff"))
flush()
a = alerts_for("flag")
check(len(a) == 2 and a[1]["title"].startswith("5 changes"), "engine: a burst of edits to one segment → one alert")

engine.ingest(rec(110, "Flag state updated for feature: dark_mode", env="Production"))
flush()
check(len(alerts_for("flag")) == 2, "engine: Flag can't see Production, so no alert even though the watch matches")
team.ENV_ACCESS["Production"]["flag"] = {"admin": False, "permissions": ["VIEW_ENVIRONMENT"]}
engine.ingest(rec(111, "Flag state updated for feature: dark_mode", env="Production"))
engine.ingest(rec(112, "Flag state updated for feature: new_checkout", env="Production"))
flush()
a = alerts_for("flag")
check(len(a) == 3 and "dark_mode" in a[2]["title"] and a[2]["severity"] in ("info", "warn"),
      "engine: once Flag can view Production, the dark_mode change alerts (and new_checkout doesn't)")

engine.ingest(rec(120, "Flag / Remote Config Deleted: legacy_search_v1", author="smith@x.test"))
engine.ingest(rec(121, "Flag / Remote Config Deleted: holiday_banner_2025", author="flag@x.test"))
flush()
s = alerts_for("smith")
check(len(s) == 1 and "holiday_banner_2025" in s[0]["title"] and s[0]["severity"] == "critical",
      "engine: not_me skips Smith's own deletion; a deletion is critical")

engine.ingest(rec(130, "User `flag@x.test` was locked out after too many failed logins."))
flush()
check(len(alerts_for("admin")) == 1 and not any("locked" in x["title"] for x in alerts_for("flag")),
      "engine: sign-in events only reach organisation admins")
check(all(w_old not in __import__("json").loads(x["body"])["watches"] for x in alerts_for("flag")), "engine: an expired watch never fires")
engine.ingest({**rec(140, "Segment updated: beta testers"), "project": {"id": 2, "name": "other"}})
flush()
check(len(alerts_for("flag")) == 3, "engine: events from another project don't reach this project's watches")
msgs = [m["content"] for m in store.messages("flag", "self")]
check(any(m.startswith("🔔") and "watch #" in m for m in msgs), "engine: alerts also land in the chat / fs alerts")

# ---- the compiler: clear words → a spec without a model; only names the person wrote ----
from assistant.watch import compiler  # noqa: E402
F, S = ["dark_mode", "new_checkout"], ["beta testers", "staff"]
P = {"smith": {"name": "Smith Rollbackson", "email": "smith@x.test"}}
cases = {
    "tell me if anyone edits a segment this week": {"kinds": ["segment"], "actions": ["updated"]},
    "alert me whenever a flag gets deleted": {"kinds": ["flag"], "actions": ["deleted"]},
    "tell me if new_checkout goes unhealthy": {"kinds": ["health"], "status": "unhealthy", "feature": "new_checkout"},
    "let me know if anyone gets locked out of Flagsmith": {"kinds": ["auth"], "actions": ["locked_out"]},
    "watch change requests being approved": {"kinds": ["change_request"], "actions": ["approved"]},
    "tell me if the beta testers rules change": {"kinds": ["segment"], "segment": "beta testers", "actions": ["updated"]},
    "tell me if smith changes anything": {"kinds": [], "author": "smith@x.test"},
    "alert me when an experiment starts": {"kinds": ["experiment"], "actions": ["started"]},
}
for words, want in cases.items():
    got = compiler.compile_words(words, F, S, P)
    check(got is not None and all(got.get(k) == v for k, v in want.items()), f"compiler: “{words}” → {got}")
check(compiler.compile_words("tell me when the experiment has a winner", F, S, P) == {"read": "fs:experiment_winners", "threshold": 0.95},
      "compiler: 'an experiment has a winner' → the experiment-winners read (a polled item set, not an event)")
got = compiler.compile_words("tell me if segments or flags get deleted", F, S, P)
check(got and set(got["kinds"]) == {"segment", "flag"} and got.get("actions") == ["deleted"], f"compiler: a list of kinds → all of them ({got})")
check(compiler.compile_words("watch flag health and experiments", F, S, P) is not None, "compiler: still decides on a list")
got = compiler.compile_words("notify me if a segment changes", F, S, P)
check(got and "segment" not in got, "compiler: no named segment → no segment filter")

# ---- "a flag" means what people mean: its state, overrides and split too; "edits" means any update ----
sp = compiler.compile_words("tell me if anyone edits a segment or a flag today", F, S, P)
toggle = {"kind": "flag_state", "action": "updated", "feature": "dark_mode", "environment": "Production"}
check(engine.matches(sp, toggle), "matching: switching a flag counts as editing a flag (the bug you hit)")
check(engine.matches(sp, toggle | {"action": "value_updated"}) and engine.matches(sp, {"kind": "segment_override", "action": "deleted"}),
      "matching: a value change or a removed override is an edit too")
check(not engine.matches(sp, {"kind": "auth", "action": "logged_in"}), "matching: sign-ins aren't edits")
sp = compiler.compile_words("tell me if someone turns a flag on or off", F, S, P)
check(sp["kinds"] == ["flag_state"], f"compiler: on/off narrows to flag state ({sp})")
check(compiler.compile_words("alert me whenever a flag gets deleted", F, S, P)["kinds"] == ["flag"], "compiler: deleting a flag stays the flag itself")

# ---- two of your watches match one change → one alert naming both ----
wa = engine.create("smith", 1, {"kinds": ["segment"]}, "segments", "", None)
wb = engine.create("smith", 1, {"kinds": ["segment"], "actions": ["updated"]}, "segment edits", "", None)
before = len(alerts_for("smith"))
engine.ingest(rec(300, "Segment updated: staff", author="flag@x.test"))
flush()
new = alerts_for("smith")[before:]
body = __import__("json").loads(new[0]["body"]) if new else {}
check(len(new) == 1 and {wa, wb} <= set(body.get("watches", [])), f"engine: overlapping watches → one alert listing both ({body.get('watches')})")
msg = [m["content"] for m in store.messages("smith", "self")][-1]
check(f"#{wa}" in msg and f"#{wb}" in msg and "#e" not in msg, f"engine: the alert names the watches as #N ({msg.splitlines()[-1]})")

# ---- item-set watches (stale flags, experiment winners, any derived read): one alert per NEW item, no model ----
from assistant import fs_reads, watcher_agent  # noqa: E402
seq = [{"items": {}},                              # the baseline read create_read makes
       {"items": {"legacy_search_v1": {"title": "legacy_search_v1 looks stale", "lines": ["no app read it in 7 days"],
                                       "subject": {"type": "flag", "name": "legacy_search_v1"}}}},
       {"items": {"legacy_search_v1": {"title": "legacy_search_v1 looks stale", "lines": []},
                  "holiday_banner_2025": {"title": "holiday_banner_2025 looks stale", "lines": [], "subject": {"type": "flag", "name": "holiday_banner_2025"}}}},
       {"items": {"holiday_banner_2025": {"title": "holiday_banner_2025 looks stale", "lines": []}}}]
calls = {"n": 0}


async def fake_run(token, call):
    v = seq[min(calls["n"], len(seq) - 1)]
    calls["n"] += 1
    return v


real_run, fs_reads.run = fs_reads.run, fake_run
call = {"tool": "fs:stale_flags", "args": {"days": 7}}
from assistant.watch import polled  # noqa: E402
msg = asyncio.run(polled.create_read("smith", "t", call, "flags going stale", "", None, "until you stop it", "tell me when a flag goes stale"))
wid = engine.last_id("smith")
check(f"#{wid}" in msg and not any(x in msg for x in ("#e", "#p")), "one id scheme: a polled watch is #N like an event watch")
check(engine.source(next(x for x in engine.active("smith") if x["id"] == wid)) == "poll", "polled watches share the watches table")


def check_once():
    row = next(x for x in engine.active("smith") if x["id"] == wid)
    row["state"]["checked"] = 0                    # due now
    asyncio.run(polled.check(row, "t"))


items_alerts = lambda: [a for a in alerts_for("smith") if __import__("json").loads(a["body"]).get("kind") == "item"]
check_once()
first = items_alerts()
check_once()
second = items_alerts()
check_once()
third = items_alerts()
check(len(first) == 1 and "legacy_search_v1" in first[0]["title"], "items: what's already stale is reported on the first check")
check(len(second) == 2 and "holiday_banner_2025" in second[-1]["title"], "items: a newly stale flag → one new alert; the old one isn't repeated")
check(len(third) == 2, "items: a flag that stops being stale doesn't alert")
body = __import__("json").loads(first[0]["body"])
check(body["subject"] == {"type": "flag", "name": "legacy_search_v1"}, "items: the alert carries its subject (a flag), so its actions follow")
check(body["watch"] == wid and first[0]["watch"] == wid, "items: the alert names its watch, like event alerts do")
last = [m["content"] for m in store.messages("smith", "self") if "legacy_search_v1 looks stale" in m["content"]][-1]
check("fs: Clean up this flag (legacy_search_v1)" in last and 'fs do "archive legacy_search_v1"' in last,
      "items: a flag subject offers code clean-up and archive")
fs_reads.run = real_run
check(set(fs_reads.DERIVED) >= {"fs:stale_flags", "fs:experiment_winners"}, "derived reads: stale flags and experiment winners are registered")

# ---- recipes can't rot: every watch in recipes/*/watches.txt compiles without a model ----
from assistant.agent import watcher_agent as _wa  # noqa: E402
import tempfile as _tf  # noqa: E402,F401
for f in sorted((Path(__file__).resolve().parent.parent / "recipes").glob("*/watches.txt")):
    for line in [x.strip() for x in f.read_text().splitlines() if x.strip()]:
        from assistant import preapproved as _pa, agent as _ag  # noqa: E402
        watch_words, action, validity = _pa.split(line)
        spec = compiler.compile_words(watch_words, ["legacy_search_v1", "new_checkout", "dark_mode"], ["beta testers"], {})
        when = _ag._span(validity) if validity else _ag._without_read_window(line)
        found, _e, _u = _wa.parse_duration(when, __import__("zoneinfo").ZoneInfo("UTC"))
        check(spec is not None and found, f"recipe {f.parent.name}: “{line}” → {spec}")

# ---- experiment results: Flagsmith's real format (saved from a running experiment) ----
from assistant import experiments as _ex, flagsmith as fs  # noqa: E402
REAL = json.load(open(Path(__file__).parent / "fixtures" / "experiment_results.json"))
r = _ex.parse_results(REAL)
m = r["metrics"][0]
check(m["users"] == {"control": 205, "one_page": 195} and abs(m["inference"]["one_page"]["chance"] - 0.847) < 0.001,
      "results: users and chance to win read from Flagsmith's real payload")
d = _ex._describe(None, REAL)
check("85% chance to win" in d and "+31.4%" in d and "includes no effect" in d, f"results: plain words ({d[:120]}…)")


async def _fake_exps(token, env):
    return [{"id": 5, "name": "new_checkout: one page vs control", "status": "running"}] if env == "Development" else []


async def _fake_metrics(token, env):
    return [{"id": 1, "name": "purchase_completed"}]


def _with(chance, n=195):
    x = json.loads(json.dumps(REAL))
    x["results"]["payload"]["metrics"][0]["inference"]["one_page"]["chance_to_win"] = chance
    x["results"]["payload"]["metrics"][0]["variants"]["one_page"]["n"] = n
    return x


_real_run_tool, _real_exps, _real_metrics = fs_reads._run_tool, _ex.experiments, _ex.metrics
_ex.experiments, _ex.metrics = _fake_exps, _fake_metrics
ENVS2 = {"Development": {"id": 1, "key": "dev"}, "Production": {"id": 2, "key": "prod"}}
for chance, n, want, label in ((0.85, 195, 0, "85% < 95%: no winner yet"), (0.97, 195, 1, "97%: a winner"),
                               (0.97, 30, 0, "97% but only 30 users: Flagsmith's 50-user floor, no winner yet")):
    async def _fake_tool(token, call, _c=chance, _n=n):
        return _with(_c, _n)
    fs_reads._run_tool = _fake_tool
    with fs.workspace({"org": 1, "project": 1, "project_name": "x", "envs": ENVS2}):
        out = asyncio.run(fs_reads.run("t", {"tool": "fs:experiment_winners", "args": {"threshold": 0.95}}))
    items = list(out["items"].values())
    ok = len(items) == want and (not want or (items[0]["subject"]["winner"] == "one_page" and items[0]["subject"]["name"] == "new_checkout"
                                              and "purchase_completed" in items[0]["lines"][0]))
    check(ok, f"winners: {label} ({[i['title'] for i in items]})")
fs_reads._run_tool, _ex.experiments, _ex.metrics = _real_run_tool, _real_exps, _real_metrics

# ---- an older database: event watches (#e…) and polled watches (#…) in two tables become one ----
import sqlite3  # noqa: E402
old_db = Path(tempfile.mkdtemp()) / "old.db"
o = sqlite3.connect(old_db)
o.executescript("""
CREATE TABLE event_watches (id INTEGER PRIMARY KEY, owner TEXT, project INTEGER, spec TEXT, label TEXT, text TEXT,
    active INTEGER DEFAULT 1, created REAL, expires REAL, fired INTEGER DEFAULT 0, last_fire REAL);
CREATE TABLE watchers (id INTEGER PRIMARY KEY, owner TEXT, kind TEXT, flag TEXT, env TEXT, condition TEXT, snapshot TEXT,
    active INTEGER, created REAL, fired INTEGER DEFAULT 0, once INTEGER DEFAULT 0, text TEXT, expires REAL);
CREATE TABLE preapprovals (id INTEGER PRIMARY KEY, owner TEXT, watch TEXT, card INTEGER, action TEXT, approver TEXT,
    approved_at REAL, valid_until REAL, runs_left INTEGER, status TEXT, created REAL, last_result TEXT);
""")
o.execute("INSERT INTO event_watches(id, owner, project, spec, label, text, created) VALUES (1,'smith',1,'{\"kinds\":[\"segment\"]}','segments','t',0)")
o.execute("INSERT INTO watchers VALUES (1,'smith','flagsmith','fs:stale_flags',NULL,'',?,1,0,2,0,'stale',NULL)",
          (json.dumps({"call": {"tool": "fs:stale_flags", "args": {"days": 7}}, "label": "flags going stale", "value": {"items": {}}, "digest": "", "checked": 0}),))
o.execute("INSERT INTO watchers VALUES (2,'smith','flag','dark_mode','Production','on',?,1,0,0,0,'dm',NULL)",
          (json.dumps({"enabled": False, "value": None, "overrides": []}),))
o.execute("INSERT INTO watchers VALUES (3,'smith','requests',NULL,NULL,'any','{}',1,0,0,0,'asks',NULL)")
o.execute("INSERT INTO preapprovals(owner, watch, status) VALUES ('smith','e1','armed'), ('smith','1','armed'), ('smith','2','armed')")
o.commit(); o.close()
_db, store.DB = store.DB, old_db
ws = {w["label"]: w for w in engine.active("smith")}
check(set(ws) == {"segments", "flags going stale", "when dark_mode changes in Production"},
      f"migration: both kinds of watch are now rows of one table ({sorted(ws)}); the approvals watch is gone (always delivered)")
check(ws["segments"]["id"] == 1 and engine.source(ws["segments"]) == "events", "migration: event watches keep their number (#e1 → #1)")
stale, dm = ws["flags going stale"], ws["when dark_mode changes in Production"]
check(engine.source(stale) == "poll" and stale["spec"]["call"]["tool"] == "fs:stale_flags" and stale["fired"] == 2 and "call" not in stale["state"],
      "migration: a polled read keeps its call, its state and its count")
check(dm["spec"] == {"source": "poll", "flag": "dark_mode", "env": "Production", "change": "on"}, "migration: a polled flag keeps its condition")
with engine.conn() as c:
    pa = sorted(r["watch"] for r in c.execute("SELECT watch FROM preapprovals"))
check(pa == sorted(["1", str(stale["id"]), str(dm["id"])]), f"migration: pre-approvals follow their watch to its new id ({pa})")
check(engine.parse_id("#e7") == 7 == engine.parse_id("7") and engine.parse_id("x") is None, "ids: #e7 (older) and 7 mean the same watch")
store.DB = _db

print(f"\n{'ALL PASSED' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
