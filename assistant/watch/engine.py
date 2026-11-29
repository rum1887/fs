"""The event watcher: every Flagsmith change, matched against everyone's watches, delivered once.

    Flagsmith ── AUDIT_LOG_CREATED (organisation webhook, signed) ──► ingest()
        classify (events.py) → store once (audit id = idempotency key) → match each active watch
        → permission filter (the owner must be able to see it) → hold briefly to merge bursts
        → enrich (what changed: diff against the last copy we saw, read with the owner's token)
        → one alert: title, what changed, who, where, why it fired, links, actions

No model runs here: a watch is a fixed spec decided when it was created. Data with no events (experiment results,
analytics, derived reads like stale flags) is polled instead (polled.py): the same table, ids, alerts and stop.
"""
from __future__ import annotations

import asyncio
import json
import time

from .. import store, team
from .. import flagsmith as fs
from . import events

SCHEMA = """
CREATE TABLE IF NOT EXISTS fs_events (id INTEGER PRIMARY KEY, received REAL, org INTEGER, project INTEGER, data TEXT);
CREATE TABLE IF NOT EXISTS watches (id INTEGER PRIMARY KEY, owner TEXT, project INTEGER, spec TEXT, label TEXT, text TEXT,
    active INTEGER DEFAULT 1, created REAL, expires REAL, fired INTEGER DEFAULT 0, last_fire REAL, state TEXT);
CREATE TABLE IF NOT EXISTS alerts (id INTEGER PRIMARY KEY, owner TEXT, watch INTEGER, dedupe TEXT UNIQUE, created REAL,
    severity TEXT, title TEXT, body TEXT, read INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS object_cache (key TEXT PRIMARY KEY, data TEXT, ts REAL);
"""
COALESCE_SECONDS = 8          # edits to the same thing within this window become one alert
MATCH_FIELDS = ("feature", "segment", "identity", "environment", "change_request", "pipeline", "experiment", "metric", "status")
PENDING: dict[tuple[int, str], dict] = {}
LAST_EVENT = {"ts": 0.0}       # when Flagsmith last pushed anything (health of the event feed)


_READY = set()


def conn():
    c = store.conn()
    path = getattr(store, "DB", None) or "db"
    if path not in _READY:                       # once per database: one table for every watch, old ones moved over
        _migrate(c)
        _READY.add(path)
    return c


def _has(c, table: str) -> bool:
    return bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())


def _migrate(c) -> None:
    """Earlier versions kept event watches (`event_watches`, shown as #e7) and polled watches (`watchers`, #7) apart.
    Now both are rows of `watches` with one id each; pre-approvals follow their watch to its new id."""
    if _has(c, "event_watches") and not _has(c, "watches"):
        c.execute("ALTER TABLE event_watches RENAME TO watches")
    c.executescript(SCHEMA)
    if "state" not in {r["name"] for r in c.execute("PRAGMA table_info(watches)")}:
        c.execute("ALTER TABLE watches ADD COLUMN state TEXT")
    pre = _has(c, "preapprovals")
    if _has(c, "watchers"):
        _move_polled(c, pre)
    if pre:                                      # polled refs first (moved:N), so an old "e1" and an old "1" stay apart
        c.execute("UPDATE preapprovals SET watch=substr(watch, 2) WHERE watch LIKE 'e%'")
        c.execute("UPDATE preapprovals SET watch=substr(watch, 7) WHERE watch LIKE 'moved:%'")


def _move_polled(c, pre: bool) -> None:
    cols = {r["name"] for r in c.execute("PRAGMA table_info(watchers)")}
    for r in [dict(x) for x in c.execute("SELECT * FROM watchers WHERE active=1")]:
        snap = json.loads(r["snapshot"] or "{}")
        exp = r.get("expires") if "expires" in cols else None
        if r["kind"] == "flagsmith":
            spec = {"source": "poll", "call": snap.get("call"), "when": r["condition"] or ""}
            label, state = snap.get("label") or r["flag"], {k: v for k, v in snap.items() if k not in ("call", "label")}
        elif r["kind"] == "flag":
            spec = {"source": "poll", "flag": r["flag"], "env": r["env"], "change": r["condition"] or "any"}
            label, state = f"when {r['flag']} changes in {r['env']}", snap
        else:                                    # "someone asks me to approve": always delivered now, no watch needed
            continue
        new = c.execute("INSERT INTO watches(owner, project, spec, label, text, active, created, expires, fired, state) "
                        "VALUES (?,?,?,?,?,1,?,?,?,?)", (r["owner"], None, json.dumps(spec), label, r["text"], r["created"], exp,
                                                       r["fired"] or 0, json.dumps(state, default=str))).lastrowid
        if pre:
            c.execute("UPDATE preapprovals SET watch=? WHERE owner=? AND watch=?", (f"moved:{new}", r["owner"], str(r["id"])))
    c.execute("UPDATE watchers SET active=0 WHERE active=1")


# ---------------- watches ----------------

def create(owner: str, project: int | None, spec: dict, label: str, text: str, expires: float | None,
           state: dict | None = None) -> int:
    """One watch. `spec.source` is "events" (the default: matched against Flagsmith's change feed) or "poll"."""
    with conn() as c:
        return c.execute("INSERT INTO watches(owner, project, spec, label, text, created, expires, state) VALUES (?,?,?,?,?,?,?,?)",
                         (owner, project, json.dumps(spec), label, text, time.time(), expires,
                          json.dumps(state, default=str) if state is not None else None)).lastrowid


def source(w: dict) -> str:
    return w["spec"].get("source") or "events"


def active(owner: str | None = None, source: str | None = None) -> list[dict]:
    with conn() as c:
        q = "SELECT * FROM watches WHERE active=1" + (" AND owner=?" if owner else "") + " ORDER BY id"
        rows = [dict(r) for r in c.execute(q, (owner,) if owner else ())]
    for r in rows:
        r["spec"] = json.loads(r["spec"])
        r["state"] = json.loads(r["state"]) if r.get("state") else {}
    return [r for r in rows if not source or (r["spec"].get("source") or "events") == source]


def last_id(owner: str) -> int | None:
    with conn() as c:
        return c.execute("SELECT MAX(id) FROM watches WHERE owner=?", (owner,)).fetchone()[0]


def parse_id(ref) -> int | None:
    """#7, 7, or the older #e7: one id scheme for every watch."""
    s = str(ref).strip().lstrip("#").lower()
    s = s[1:] if s.startswith("e") else s
    return int(s) if s.isdigit() else None


def stop(owner: str, wid) -> bool:
    n = parse_id(wid)
    if n is None:
        return False
    with conn() as c:
        return c.execute("UPDATE watches SET active=0 WHERE id=? AND owner=? AND active=1", (n, owner)).rowcount > 0


LABEL = {"flag": "flags", "flag_state": "flag on/off and values", "segment_override": "segment overrides",
         "identity_override": "user overrides", "variation": "variations and splits", "segment": "segments",
         "environment": "environments", "change_request": "change requests", "version": "flag versions",
         "release_pipeline": "release pipelines", "phased_rollout": "phased rollouts", "experiment": "experiments",
         "metric": "experiment metrics", "warehouse": "the experiment warehouse", "dependency": "flag dependencies",
         "health": "Feature Health", "auth": "sign-ins"}


def describe_spec(spec: dict) -> str:
    """e.g. "segments: updated (beta testers)", "Feature Health: new_checkout unhealthy in Production"."""
    kinds = list(spec.get("kinds") or [])
    if {"flag", "flag_state", "segment_override", "variation"} <= set(kinds):      # the whole of "a flag"
        kinds = [k for k in kinds if k not in ("flag_state", "segment_override", "variation")]
        LABEL_FLAG = "flags (on/off, values, overrides, splits)"
    else:
        LABEL_FLAG = LABEL["flag"]
    what = " and ".join(LABEL_FLAG if k == "flag" else LABEL.get(k, k) for k in kinds) if kinds else "any change"
    detail = [spec[k] for k in ("feature", "segment", "experiment", "pipeline", "change_request", "identity") if spec.get(k)]
    if spec.get("status"):
        detail.append(spec["status"])
    out = what + (": " + ", ".join(a.replace("_", " ") for a in spec["actions"]) if spec.get("actions") else "")
    if detail:
        out += f" ({' '.join(detail)})"
    if spec.get("environment"):
        out += f" in {spec['environment']}"
    if spec.get("author"):
        out += f", by {spec['author']}"
    if spec.get("not_me"):
        out += ", not by me"
    return out


# ---------------- matching ----------------

# what a person means by "edited": every way Flagsmith says something about an existing thing changed
EDITS = {"updated", "value_updated", "rules_updated", "split_changed", "scheduled", "went_live", "published", "unpublished",
         "rollout_applied", "feature_added", "feature_removed", "status_changed"}


PART_OF_A_FLAG = {"segment_override", "identity_override", "variation", "dependency", "phased_rollout"}


def action_family(action: str | None, kind: str | None = None) -> set[str]:
    """The asked-for actions an event's action satisfies: a 'value_updated' event counts as 'updated', and adding or
    removing an override (part of a flag) counts as editing the flag."""
    a = action or ""
    edit = a in EDITS or (kind in PART_OF_A_FLAG and a in ("created", "deleted", "added", "removed"))
    return {a} | ({"updated"} if edit else set())


def matches(spec: dict, ev: dict, owner_email: str | None = None) -> bool:
    if spec.get("kinds") and ev["kind"] not in spec["kinds"]:
        return False
    if spec.get("actions") and not (set(spec["actions"]) & action_family(ev.get("action"), ev.get("kind"))):
        return False
    for k in MATCH_FIELDS:
        want = spec.get(k)
        if want and str(ev.get(k) or "").lower() != str(want).lower():
            return False
    if spec.get("author"):
        a = spec["author"].lower()
        if a not in (ev.get("author") or "").lower() and a not in (ev.get("author_email") or "").lower():
            return False
    if spec.get("not_me") and owner_email and (ev.get("author_email") or "").lower() == owner_email.lower():
        return False
    if spec.get("text") and spec["text"].lower() not in (ev.get("log") or "").lower():
        return False
    return True


def visible(owner: str, ev: dict) -> bool:
    """Never tell someone about a change they couldn't see in Flagsmith themselves."""
    if ev["kind"] == "auth":           # sign-ins: organisation admins, or the person themself
        return team.PEOPLE.get(owner, {}).get("org_role") == "admin" or \
            (ev.get("user") or "").lower() == (team.PEOPLE.get(owner, {}).get("email") or "").lower()
    env = ev.get("environment")
    if env:
        perms = (store.directory().get(owner) or {}).get(env) or team.ENV_ACCESS.get(env, {}).get(owner)
        return bool(perms) or team.PEOPLE.get(owner, {}).get("org_role") == "admin"
    return True                        # project-level (flags, segments, pipelines): every project member can see these


# ---------------- intake ----------------

def ingest(rec: dict) -> dict | None:
    """One audit record from Flagsmith. Safe to call twice with the same record (stored once, matched once)."""
    ev = events.classify(rec)
    LAST_EVENT["ts"] = time.time()
    if ev["id"] is None:
        return None
    with conn() as c:
        try:
            c.execute("INSERT INTO fs_events(id, received, org, project, data) VALUES (?,?,?,?,?)",
                      (ev["id"], time.time(), ev.get("org_id"), ev.get("project_id"), json.dumps(ev)))
        except Exception:
            return None                # already seen: Flagsmith retried
    for w in active(source="events"):
        if w["expires"] and w["expires"] < time.time():
            continue
        if ev.get("project_id") and w["project"] and ev["project_id"] != w["project"]:
            continue
        email = team.PEOPLE.get(w["owner"], {}).get("email")
        if not matches(w["spec"], ev, email) or not visible(w["owner"], ev):
            continue
        # one alert per person per change, however many of their watches match it
        key = (w["owner"], f"{ev['kind']}:{ev.get('feature') or ev.get('segment') or ev.get('experiment') or ev.get('pipeline') or ''}:{ev.get('environment') or ''}")
        p = PENDING.setdefault(key, {"watches": {}, "events": [], "first": time.time()})
        p["watches"][w["id"]] = w
        if all(e["id"] != ev["id"] for e in p["events"]):
            p["events"].append(ev)
    return ev


async def flush(get_auth, now: float | None = None) -> list[int]:
    """Turn held events into alerts once their burst window has passed."""
    now = now or time.time()
    out = []
    for key in [k for k, p in PENDING.items() if now - p["first"] >= COALESCE_SECONDS]:
        p = PENDING.pop(key)
        aid = await _alert(list(p["watches"].values()), p["events"], get_auth)
        if aid:
            out.append(aid)
    return out


# ---------------- alerts ----------------

def severity(evs: list[dict], spec: dict) -> str:
    if spec.get("severity"):
        return spec["severity"]
    for e in evs:
        if e["kind"] == "health" and e.get("status") == "unhealthy" or e["kind"] == "auth" and e["action"] in ("locked_out",) \
                or e["kind"] in ("flag", "segment") and e["action"] == "deleted":
            return "critical"
    prod = fs.prod() if fs.ENVS else None
    return "warn" if any(e.get("environment") == prod for e in evs) else "info"


async def _alert(ws: list[dict], evs: list[dict], get_auth) -> int | None:
    w, first = ws[0], evs[0]
    owner = w["owner"]
    who = sorted({e.get("author") or e.get("author_email") or ("Flagsmith" if e.get("system") else "someone") for e in evs})
    changes = await _what_changed(owner, evs, get_auth)
    title = events.describe(first) if len(evs) == 1 else f"{len(evs)} changes: " + events.describe(first).split(" by ")[0]
    tags = ", ".join(f"#{x['id']}" for x in ws)
    body = {"watches": [x["id"] for x in ws], "watch": w["id"], "label": w["label"], "why": [x["text"] or x["label"] for x in ws],
            "events": [events.describe(e) for e in evs], "what": changes, "who": who,
            "where": {"project": first.get("project"), "environment": first.get("environment")}, "when": first.get("ts"),
            "kind": first["kind"], "ids": [e["id"] for e in evs], "links": _links(first),
            "actions": ["show_diff", "open_flagsmith", "snooze", "stop_watch"]}
    sev = max((severity(evs, x["spec"]) for x in ws), key=["info", "warn", "critical"].index)
    dedupe = f"{owner}:" + ",".join(str(e["id"]) for e in evs)
    with conn() as c:
        try:
            aid = c.execute("INSERT INTO alerts(owner, watch, dedupe, created, severity, title, body) VALUES (?,?,?,?,?,?,?)",
                            (owner, w["id"], dedupe, time.time(), sev, title, json.dumps(body, default=str))).lastrowid
        except Exception:
            return None
        for x in ws:
            c.execute("UPDATE watches SET fired=fired+1, last_fire=? WHERE id=?", (time.time(), x["id"]))
    icon = {"critical": "🚨", "warn": "🔔", "info": "🔔"}[sev]
    lines = [f"{icon} {title}"] + ([f"  • {x}" for x in body["events"][1:6]] if len(evs) > 1 else []) + \
            [f"  {x}" for x in changes[:6]] + [f"  (watch {tags}" + (f": {w['label']}" if len(ws) == 1 else "") + ")"]
    store.add_message(owner, "self", "assistant", "\n".join(lines))
    from .. import preapproved                   # "…then do X", approved up front: run it now if still valid
    for x in ws:
        await preapproved.on_fire(owner, str(x['id']), {"name": first.get("feature"), "env": first.get("environment")}, get_auth)
    return aid


def record_alert(owner: str, title: str, lines: list[str], *, kind: str, label: str, why: str = "", severity: str = "info",
                 key: str = "", extra: dict | None = None) -> int | None:
    """An alert from any watch (polled reads, stale flags, experiment results), stored like event alerts so the
    history page, `fs alerts --history` and VS Code all see it. `key` makes it fire once (e.g. "stale:legacy_search_v1")."""
    wid = (extra or {}).get("watch")
    body = {"watch": wid, "watches": [wid] if wid else [], "label": label, "why": why, "events": [title], "what": lines, "who": [], "where": {},
            "when": time.strftime("%Y-%m-%dT%H:%M:%S"), "kind": kind, "ids": [], "links": {}, **(extra or {})}
    with conn() as c:
        try:
            aid = c.execute("INSERT INTO alerts(owner, watch, dedupe, created, severity, title, body) VALUES (?,?,?,?,?,?,?)",
                            (owner, wid, f"{owner}:{key or title}:{int(time.time()) if not key else ''}", time.time(), severity, title,
                             json.dumps(body, default=str))).lastrowid
        except Exception:
            return None                     # already told them about this one
    subject = (extra or {}).get("subject") or {}
    icon = {"critical": "🚨", "warn": "🔔", "info": "🔔"}[severity]
    if subject.get("type") == "flag" and subject.get("name"):     # the flag's own next steps, whatever watch found it
        n = subject["name"]
        lines = list(lines) + [f"Clean it up in code: VS Code → fs: Clean up this flag ({n})"
                               + (f" · roll out the winner: fs do \"set {n} to {subject['winner']} for everyone in {subject.get('env')}\""
                                  if subject.get("winner") else f" · then: fs do \"archive {n}\"")]
    store.add_message(owner, "self", "assistant", "\n".join([f"{icon} {title}"] + [f"  {x}" for x in lines[:8]] + [f"  ({label})"]))
    return aid


def _links(ev: dict) -> dict:
    base = fs.API.rsplit("/api", 1)[0]
    if ev.get("project_id") and ev.get("environment_key"):
        return {"flagsmith": f"{base}/project/{ev['project_id']}/environment/{ev['environment_key']}/features"
                             + (f"?feature={ev['feature']}" if ev.get("feature") else "")}
    if ev.get("project_id"):
        return {"flagsmith": f"{base}/project/{ev['project_id']}" + ("/segments" if ev["kind"] == "segment" else "")}
    return {}


async def _what_changed(owner: str, evs: list[dict], get_auth) -> list[str]:
    """Flagsmith's webhook says what happened, not the old and new values. Read the object now (as the owner) and
    compare it with the copy we saw last time."""
    from .. import fs_reads, obo
    auth = get_auth(owner)
    if not auth:
        return []
    ev = evs[-1]
    fresh = FLAG_DIFFS.get((ev.get("feature"), ev.get("environment")))
    if fresh and time.time() - fresh[1] < 120 and ev["kind"] in ("flag_state", "segment_override", "identity_override"):
        diff_from_flagsmith = fresh[0]
    else:
        diff_from_flagsmith = None
    try:
        fs.use_workspace(auth.get("ws"))
        async with fs.turn(auth["token"]), obo.grant(owner, "watcher", ["read"], ttl=60, reason="what changed"):
            key, now = await _snapshot(auth["token"], ev)
    except Exception:
        return []
    if not key:
        return []
    with conn() as c:
        r = c.execute("SELECT data FROM object_cache WHERE key=?", (key,)).fetchone()
        c.execute("INSERT OR REPLACE INTO object_cache VALUES (?,?,?)", (key, json.dumps(now, default=str), time.time()))
    if diff_from_flagsmith:
        return diff_from_flagsmith
    if not r:
        return ["(first time I've seen it, so no earlier copy to compare; next time I'll show the diff)"]
    return fs_reads.diff(json.loads(r["data"]), now) or ["(no visible difference in its settings)"]


async def _snapshot(token: str, ev: dict) -> tuple[str | None, object]:
    env, feat = ev.get("environment"), ev.get("feature")
    if feat and env in fs.ENVS and ev["kind"] in ("flag_state", "segment_override", "identity_override", "variation", "version", "phased_rollout"):
        f = await fs.flag(token, env, feat)
        return f"flag:{fs.PID}:{env}:{feat}", {"enabled": f["enabled"], "value": f["value"],
                                               "overrides": {o["segment"]: {"enabled": o.get("enabled"), "value": o.get("value")}
                                                             for o in f.get("segment_overrides") or []}}
    if ev["kind"] == "segment" and ev.get("segment") and ev.get("action") != "deleted":
        seg = next((s for s in await fs.segments(token) if s["name"] == ev["segment"]), None)
        if seg:
            full = await fs.mcp_call(token, "get_project_segment", {"project_pk": fs.PID, "id": seg["id"]})
            return f"segment:{fs.PID}:{ev['segment']}", {"rules": (full or {}).get("rules"), "description": (full or {}).get("description")}
    return None, None


async def prime(owner: str, token: str, spec: dict) -> None:
    """Remember the current state of everything the watch covers, so even the first alert can show what changed."""
    kinds = set(spec.get("kinds") or events.KINDS)
    todo = []
    if "segment" in kinds:
        names = [spec["segment"]] if spec.get("segment") else [x["name"] for x in await fs.segments(token)]
        todo += [{"kind": "segment", "segment": n, "action": "updated"} for n in names[:50]]
    if kinds & {"flag_state", "segment_override", "variation", "identity_override", "version", "phased_rollout"}:
        envs = [spec["environment"]] if spec.get("environment") else list(fs.ENVS)
        for env in envs:
            names = [spec["feature"]] if spec.get("feature") else [f["name"] for f in await fs.flags(token, env)]
            todo += [{"kind": "flag_state", "feature": n, "environment": env, "action": "updated"} for n in names[:50]]
    for ev in todo:
        try:
            key, now = await _snapshot(token, ev)
        except Exception:
            continue
        if key:
            with conn() as c:
                c.execute("INSERT OR REPLACE INTO object_cache VALUES (?,?,?)", (key, json.dumps(now, default=str), time.time()))


FLAG_DIFFS: dict[tuple[str, str], tuple[list[str], float]] = {}   # (flag, env) -> what Flagsmith's flag webhook said changed


def flag_webhook(data: dict) -> None:
    """Flagsmith's environment webhook carries the previous and new state: the exact diff, no cache needed."""
    from .. import fs_reads
    new, old = data.get("new_state") or {}, data.get("previous_state") or {}
    st = new or old
    feat = (st.get("feature") or {}).get("name")
    env_id = st.get("environment", {}).get("id") if isinstance(st.get("environment"), dict) else st.get("environment")
    env = next((n for n, e in fs.ENVS.items() if e["id"] == env_id), None)
    if not (feat and env):
        return
    pick = lambda x: {"enabled": x.get("enabled"), "value": x.get("feature_state_value"),
                      "segment": (x.get("feature_segment") or {}).get("segment", {}).get("name") if isinstance(x.get("feature_segment"), dict) else None,
                      "identity": (x.get("identity") or {}).get("identifier") if isinstance(x.get("identity"), dict) else x.get("identity_id")} if x else {}
    lines = fs_reads.diff(pick(old), pick(new)) if old and new else (["+ created"] if new else ["- removed"])
    FLAG_DIFFS[(feat, env)] = ([ln for ln in lines if not ln.startswith(("segment:", "identity:"))], time.time())


async def loop(get_auth, every: float = 2) -> None:
    while True:
        try:
            await flush(get_auth)
            with conn() as c:
                done = [dict(r) for r in c.execute("SELECT * FROM watches WHERE active=1 AND expires IS NOT NULL AND expires<?", (time.time(),))]
                for w in done:
                    c.execute("UPDATE watches SET active=0 WHERE id=?", (w["id"],))
            for w in done:
                store.add_message(w["owner"], "self", "assistant", f"🔔 Stopped watch #{w['id']} ({w['label']}): the time you set is up. "
                                  + (f"It fired {w['fired']} time{'s' if w['fired'] != 1 else ''}." if w["fired"] else "Nothing happened."))
        except Exception as e:
            print("watch engine error:", e, flush=True)
        await asyncio.sleep(every)
