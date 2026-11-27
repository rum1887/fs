"""Scheduled tasks for each person's assistant, run in that person's time zone with their own Flagsmith access.

Tasks
  stale_flags   check every flag across environments; post a report and archive cards (never deletes,
                never changes anything without a person's Apply/Approve)
  digest        what changed in the last 24h, what's waiting on you, who's on call, lifecycle counts
  flag_change   a flag change at a set time (validated against your permissions when you schedule it)

Repeat: daily | weekdays | weekly (with day) | once (with date). Times are HH:MM in the owner's time zone.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import time
from zoneinfo import ZoneInfo

from . import changes, store, team
from . import flagsmith as fs

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
TASK_NAMES = {"stale_flags": "Stale-flag check", "digest": "Digest", "flag_change": "Scheduled change",
              "lifecycle_report": "Lifecycle report", "flag_report": "Flag status report",
              "flagsmith_report": "Summary"}
CHAT = "self"   # one conversation: results land in your agent chat
import contextlib
import contextvars
OUT = contextvars.ContextVar("out_chat", default=CHAT)
TASK_AGENT = {"stale_flags": "cleanup", "digest": "insights", "lifecycle_report": "insights", "flag_report": "insights",
              "flagsmith_report": "insights",
              "flag_change": "scheduler"}


@contextlib.contextmanager
def output_to(chat: str):
    t = OUT.set(chat)
    try:
        yield
    finally:
        OUT.reset(t)

SCHEMA = """
CREATE TABLE IF NOT EXISTS schedules (id INTEGER PRIMARY KEY, owner TEXT, task TEXT, params TEXT, repeat TEXT,
  at TEXT, day TEXT, date TEXT, tz TEXT, enabled INTEGER, next_run REAL, last_run REAL, created REAL);
CREATE TABLE IF NOT EXISTS runs (id INTEGER PRIMARY KEY, schedule INTEGER, owner TEXT, ts REAL, ok INTEGER, summary TEXT);
"""


def conn():
    c = store.conn()
    c.executescript(SCHEMA)
    cols = {r["name"] for r in c.execute("PRAGMA table_info(schedules)")}
    for col in ("executor", "requested_by", "card"):
        if col not in cols:
            c.execute(f"ALTER TABLE schedules ADD COLUMN {col} TEXT")
    return c


def tz_of(owner: str) -> ZoneInfo:
    return ZoneInfo(team.timezone(owner))   # from their browser at sign-in


def parse_time(text: str) -> str | None:
    m = re.search(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?", text or "", re.I)
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower().replace(".", "")
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    return f"{h:02d}:{mi:02d}" if h < 24 and mi < 60 else None


def next_run(repeat: str, at: str, tz: ZoneInfo, day: str | None = None, date: str | None = None,
             after: dt.datetime | None = None) -> float | None:
    now = (after or dt.datetime.now(tz)).astimezone(tz)
    h, m = map(int, at.split(":"))
    if repeat == "once":
        d = dt.date.fromisoformat(date) if date else now.date()
        t = dt.datetime.combine(d, dt.time(h, m), tz)
        if not date and t <= now:
            t += dt.timedelta(days=1)
        return t.timestamp() if t > now else None
    t = now.replace(hour=h, minute=m, second=0, microsecond=0)
    for _ in range(8):
        if t > now and (repeat == "daily" or (repeat == "weekdays" and t.weekday() < 5)
                        or (repeat == "weekly" and DAYS[t.weekday()] == (day or "mon"))):
            return t.timestamp()
        t += dt.timedelta(days=1)
    return None


def describe(s: dict) -> str:
    when = {"daily": "every day", "weekdays": "every weekday", "weekly": f"every {(s['day'] or 'mon').title()}",
            "once": f"on {s['date']}" if s["date"] else "once"}[s["repeat"]]
    what = TASK_NAMES[s["task"]]
    if s["task"] == "flag_change":
        what += f": {changes.summary(s['params'])}"
    if s["task"] == "flag_report":
        what += f" ({s['params'].get('environment', 'Production')})"
    if s["task"] == "flagsmith_report":
        what += f": {s['params'].get('label') or s['params'].get('ask', '')}"
    return f"{what}, {when} at {s['at']} ({s['tz']})"


def _row(r) -> dict:
    d = dict(r)
    d["params"] = json.loads(d["params"] or "{}")
    return d


def create(owner: str, task: str, repeat: str, at: str, params: dict | None = None,
           day: str | None = None, date: str | None = None, executor: str | None = None, card: int | None = None) -> dict:
    if task not in TASK_NAMES:
        raise ValueError(f"unknown task {task}")
    if repeat not in ("daily", "weekdays", "weekly", "once"):
        raise ValueError("repeat must be daily, weekdays, weekly or once")
    tz = tz_of(owner)
    nr = next_run(repeat, at, tz, day, date)
    if nr is None:
        raise ValueError("that time is in the past")
    with conn() as c:
        dup = c.execute("SELECT id FROM schedules WHERE owner=? AND task=? AND repeat=? AND at=? AND enabled=1 AND task!='flag_change'",
                        (owner, task, repeat, at)).fetchone()
        if dup:
            return get(dup["id"])
        cur = c.execute("""INSERT INTO schedules(owner, task, params, repeat, at, day, date, tz, enabled, next_run, created, executor, card)
                           VALUES (?,?,?,?,?,?,?,?,1,?,?,?,?)""",
                        (owner, task, json.dumps(params or {}), repeat, at, day, date, str(tz), nr, time.time(), executor or owner, card))
        new_id = cur.lastrowid
    return get(new_id)   # read back after the insert is committed


def get(sid: int) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()
    return _row(r) if r else None


def list_for(owner: str) -> list[dict]:
    with conn() as c:
        rows = c.execute("SELECT * FROM schedules WHERE owner=? AND (enabled=1 OR repeat!='once' OR last_run IS NULL) ORDER BY next_run",
                         (owner,)).fetchall()
    out = []
    for r in rows:
        d = _row(r)
        d["describe"] = describe(d)
        with conn() as c:
            last = c.execute("SELECT * FROM runs WHERE schedule=? ORDER BY id DESC LIMIT 1", (d["id"],)).fetchone()
        d["last_summary"] = dict(last) if last else None
        out.append(d)
    return out


def set_enabled(owner: str, sid: int, on: bool):
    s = get(sid)
    if not s or s["owner"] != owner:
        raise ValueError("no such schedule")
    nr = next_run(s["repeat"], s["at"], ZoneInfo(s["tz"]), s["day"], s["date"]) if on else s["next_run"]
    with conn() as c:
        c.execute("UPDATE schedules SET enabled=?, next_run=? WHERE id=?", (1 if on else 0, nr, sid))


def delete(owner: str, sid: int):
    s = get(sid)
    if not s or s["owner"] != owner:
        raise ValueError("no such schedule")
    with conn() as c:
        c.execute("DELETE FROM schedules WHERE id=?", (sid,))


# ---------------- task runners ----------------

SCHEDULED = contextvars.ContextVar("scheduled", default=False)


def _post(owner: str, title: str, body: str):
    icon = "⏰ " if SCHEDULED.get() else ""     # only on jobs that ran on a schedule, not on reports asked for now
    store.add_message(owner, OUT.get(), "assistant", f"{icon}{title}\n{body}")


SOURCES: dict[str, set] = {}   # env -> where this run's read counts came from


async def _reads(token, f, env, days):
    """Flagsmith's own evaluation analytics first; the app's event log only where Flagsmith has no counts yet."""
    n = await fs.reads(token, f["id"], env, days)
    SOURCES.setdefault(env, set()).add("flagsmith" if n is not None else "none")
    return n or 0


def _sources() -> str:
    fsm = [e for e, s in SOURCES.items() if s == {"flagsmith"}]
    log = [e for e, s in SOURCES.items() if "none" in s]
    out = []
    if fsm:
        out.append(f"Flagsmith analytics ({', '.join(fsm)})")
    if log:
        out.append(f"no analytics yet in {', '.join(log)}")
    return " and ".join(out) or "Flagsmith analytics"


async def find_stale(token: str, days: int = 7) -> dict:
    """Which flags look stale, from Flagsmith's own data: lifecycle stage, app reads, overrides, tags, live state.
    The one definition of "stale", used by the cleanup report and by the stale-flag watch."""
    rows: dict[str, dict] = {}
    labels = await fs.tag_labels(token)
    for env in fs.ENVS:
        for f in await fs.flags(token, env):
            r = rows.setdefault(f["name"], {"name": f["name"], "envs": {}, "description": f["description"],
                                            "tags": [labels.get(t, "") for t in f.get("tags", [])]})
            r["envs"][env] = {"enabled": f["enabled"], "value": f["value"], "overrides": f["overrides"],
                              "lifecycle": f["lifecycle"], "reads": await _reads(token, f, env, days)}
    stale, rolled, active, kept = [], [], [], []
    for r in rows.values():
        if "permanent" in r["tags"]:           # Flagsmith tag: meant to stay (kill switches, config)
            kept.append(r["name"])
            continue
        e = r["envs"].values()
        reads = sum(x["reads"] for x in e)
        overrides = sum(x["overrides"] for x in e)
        stages = {x["lifecycle"] for x in e if x["lifecycle"]}
        same = len({(x["enabled"], x["value"]) for x in e}) == 1
        reasons = []
        if stages & {"stale", "to_remove"}:
            reasons.append(f"Flagsmith marks it {'/'.join(sorted(stages & {'stale', 'to_remove'}))}")
        if reads == 0 and overrides == 0:
            reasons.append(f"no app read it in {days} days")
        if reasons:
            if same:
                v = next(iter(e))
                reasons.append(f"{'on' if v['enabled'] else 'off'} everywhere, no overrides")
            stale.append((r["name"], reasons))
        elif reads and same and overrides == 0:
            v = next(iter(e))
            rolled.append((r["name"], f"{'on' if v['enabled'] else 'off'} for everyone in every environment"))
        else:
            active.append(r["name"])
    return {"rows": rows, "stale": stale, "rolled": rolled, "active": active, "kept": kept, "days": days}


async def run_stale_flags(owner: str, token: str, perms: dict, params: dict, propose) -> str:
    days = int(params.get("days", 7))
    SOURCES.clear()
    found = await find_stale(token, days)
    rows, stale, rolled, active, kept = found["rows"], found["stale"], found["rolled"], found["active"], found["kept"]
    open_cards = {c["spec"]["flag"] for c in store.cards_for(owner)[0]
                  if c["spec"].get("action") in ("archive", "delete") and c["status"] in ("proposed", "sent")}
    to_card = [(n, rs) for n, rs in stale if n not in open_cards]
    lines = [f"Checked {len(rows)} flags in {' and '.join(fs.ENVS)}: Flagsmith lifecycle stages, tags, and reads from "
             f"{_sources()} over the last {days} days."]
    if stale:
        lines.append(f"\n🧹 {len(stale)} look stale:")
        lines += [f"• {n}: {', '.join(rs)}" for n, rs in stale]
    if rolled:
        lines.append(f"\n✅ {len(rolled)} fully rolled out (keep, or remove the flag from the code):")
        lines += [f"• {n}: {why}" for n, why in rolled]
    lines.append(f"\n🟢 Active: {', '.join(active) if active else 'none'}")
    if kept:
        lines.append(f"🔒 Tagged permanent in Flagsmith, so never proposed for deletion: {', '.join(kept)}")
    if to_card:
        can = changes.allowed(perms, {"env": "Project", "action": "delete", "segment": None})
        lines.append(f"\nDelete card{'s' if len(to_card) != 1 else ''} below "
                     + ("for you to approve" if can else "to send to someone with Flagsmith's delete permission (you don't have it)")
                     + ". Deleting can't be undone, so nothing happens until someone approves it. "
                       "Remove the flag from your code first if it's still referenced.")
    elif stale:
        lines.append("\nDelete cards for these are already waiting for approval.")
    _post(owner, f"{TASK_NAMES['stale_flags']}", "\n".join(lines))
    for name, reasons in to_card:
        await propose(owner, token, perms, {"action": "delete", "flag": name,
                                            "reason": "Stale-flag check: " + "; ".join(reasons)}, chat=OUT.get())
    return f"{len(stale)} stale, {len(rolled)} fully rolled out, {len(active)} active"


async def run_digest(owner: str, token: str, perms: dict, params: dict, propose) -> str:
    since = time.time() - 86400
    with store.conn() as c:
        done = [dict(r) for r in c.execute("SELECT * FROM cards WHERE status='executed' AND updated>=? ORDER BY updated", (since,))]
        waiting_me = [dict(r) for r in c.execute("SELECT * FROM cards WHERE status='sent' AND approver=?", (owner,))]
        mine_open = [dict(r) for r in c.execute("SELECT * FROM cards WHERE status IN ('proposed','sent') AND owner=?", (owner,))]
    counts = {}
    for env, e in fs.ENVS.items():
        try:
            counts[env] = await fs.mcp_call(token, "get_feature_lifecycle_counts", {"environment_pk": e["id"]})
        except fs.FlagsmithError:
            counts[env] = {}
    lines = [f"Changes made in the last 24h: {len(done)}"]
    lines += [f"• {d['summary']} (by {team.first(d['decided_by'] or d['owner'])})" for d in done[-8:]]
    lines.append(f"\nWaiting for your decision: {len(waiting_me)}" + "".join(f"\n• #{w['id']} {w['summary']} from {team.first(w['owner'])}" for w in waiting_me))
    lines.append(f"Your open requests: {len(mine_open)}")
    lines.append("\nOn call now (team rota): " + (", ".join(team.name(k) for k in team.on_call_now()) or "nobody"))
    lines.append("Flag lifecycle (Flagsmith): " + " · ".join(
        f"{env}: " + ", ".join(f"{k} {v}" for k, v in c.items() if v) for env, c in counts.items() if c))
    _post(owner, TASK_NAMES["digest"], "\n".join(lines))
    return f"{len(done)} changes, {len(waiting_me)} waiting on you"


async def run_flag_change(owner: str, token: str, perms: dict, params: dict, propose) -> str:
    spec = params
    if not changes.allowed(perms, spec):
        _post(owner, TASK_NAMES["flag_change"], f"Skipped: Flagsmith no longer lets you make this change ({changes.summary(spec)}).")
        return "skipped: no permission"
    result = await changes.execute(token, spec)
    _post(owner, TASK_NAMES["flag_change"], f"Done at {dt.datetime.now(tz_of(owner)).strftime('%H:%M')}: {changes.summary(spec)}.")
    return result


async def run_lifecycle(owner: str, token: str, perms: dict, params: dict, propose) -> str:
    parts = []
    for env, e in fs.ENVS.items():
        c = await fs.mcp_call(token, "get_feature_lifecycle_counts", {"environment_pk": e["id"]})
        parts.append(f"{env}: " + (", ".join(f"{k} {v}" for k, v in c.items() if v) or "no flags"))
    _post(owner, TASK_NAMES["lifecycle_report"], "Flagsmith lifecycle stages\n" + "\n".join(parts))
    return "; ".join(parts)


async def run_flag_report(owner: str, token: str, perms: dict, params: dict, propose) -> str:
    env = fs.env_alias(params.get("environment")) or fs.prod()
    rows = await fs.flags(token, env)
    _post(owner, f"{TASK_NAMES['flag_report']} ({env})", "\n".join(
        f"• {f['name']}: {'on' if f['enabled'] else 'off'}" + (f" · “{f['value']}”" if f["value"] not in (None, "") else "")
        + (f" · {f['overrides']} override(s)" if f["overrides"] else "") for f in rows))
    return f"{len(rows)} flags"


async def run_flagsmith_report(owner: str, token: str, perms: dict, params: dict, propose) -> str:
    """Any Flagsmith reads, summarised in plain words for what the person asked."""
    from . import fs_reads
    results = []
    for call in params["calls"]:
        try:
            results.append((call, await fs_reads.run(token, call)))
        except fs.FlagsmithError as e:
            results.append((call, {"error": str(e)[:200]}))
    _post(owner, f"{TASK_NAMES['flagsmith_report']}: {params.get('label') or params.get('ask', '')}",
          await fs_reads.summarize(params.get("ask", ""), results))
    return f"{len(results)} read(s)"


RUNNERS = {"stale_flags": run_stale_flags, "digest": run_digest, "flag_change": run_flag_change,
           "lifecycle_report": run_lifecycle, "flag_report": run_flag_report,
           "flagsmith_report": run_flagsmith_report}


async def run_one(s: dict, get_auth, propose) -> str:
    SCHEDULED.set(bool(s.get("id")))
    executor = s.get("executor") or s["owner"]
    auth = get_auth(executor)
    fs.use_workspace((auth or {}).get("ws"))   # run in that person's project
    if not auth:
        who = "you" if executor == s["owner"] else team.first(executor)
        _post(s["owner"], TASK_NAMES[s["task"]], f"I couldn't run this: {who} need{'s' if who != 'you' else ''} to sign in again so it can run with "
                                                 f"{'your' if who == 'you' else 'their'} Flagsmith access.")
        summary, ok = "not signed in", False
    else:
        try:
            from . import gateway
            from . import obo
            scopes = ["read"] + (obo.scopes_for(s["params"]) if s["task"] == "flag_change" else [])
            with gateway.acting_as(TASK_AGENT[s["task"]]), obo.grant(executor, TASK_AGENT[s["task"]], scopes, ttl=600, card=s.get("card"),
                                                                    for_whom=s["owner"] if executor != s["owner"] else None,
                                                                    reason=f"schedule #{s['id']}: {s['task']}"):
                summary, ok = await RUNNERS[s["task"]](s["owner"], auth["token"], auth["perms"], s["params"], propose), True
            if executor != s["owner"]:
                _post(executor, TASK_NAMES[s["task"]], f"Ran {team.first(s['owner'])}'s scheduled job with your access: {summary}")
        except Exception as e:   # report, don't crash the scheduler
            _post(s["owner"], TASK_NAMES[s["task"]], f"It failed: {str(e)[:200]}")
            summary, ok = f"failed: {str(e)[:120]}", False
    with conn() as c:
        c.execute("INSERT INTO runs(schedule, owner, ts, ok, summary) VALUES (?,?,?,?,?)", (s["id"], s["owner"], time.time(), int(ok), summary))
    return summary


async def loop(get_auth, propose, every: float = 15):
    """Run due schedules forever."""
    while True:
        try:
            now = time.time()
            with conn() as c:
                due = [_row(r) for r in c.execute("SELECT * FROM schedules WHERE enabled=1 AND next_run<=?", (now,))]
            for s in due:
                await run_one(s, get_auth, propose)
                nr = next_run(s["repeat"], s["at"], ZoneInfo(s["tz"]), s["day"], s["date"],
                              after=dt.datetime.now(ZoneInfo(s["tz"])) + dt.timedelta(seconds=61))
                with conn() as c:
                    c.execute("UPDATE schedules SET last_run=?, next_run=?, enabled=? WHERE id=?",
                              (now, nr, 0 if (s["repeat"] == "once" or nr is None) else 1, s["id"]))
        except Exception as e:
            print("scheduler error:", e, flush=True)
        await asyncio.sleep(every)
