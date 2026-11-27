"""Live "last seen" for every teammate, from real activity only:

    1. this app        when they last had it open (store.presence)
    2. Flagsmith       their last sign-in (organisation users API, readable by any member)
    3. Flagsmith       the last flag change they made (environment webhooks report who changed what)

And live "affinity" to a flag: they own it in Flagsmith, or they changed it recently. Nothing here comes from team.toml.
"""
from __future__ import annotations

import datetime as dt
import json
import time

import httpx

from . import store, team
from . import flagsmith as fs

async def refresh(token: str, max_age: float = 60) -> None:
    """Re-read members, their last Flagsmith sign-in and environment access (at most once a minute)."""
    import asyncio
    await asyncio.to_thread(team.discover, token, max_age)


def _changes() -> dict[str, tuple[float, str, str]]:
    """key -> (time, flag, env) of the last change they made in Flagsmith, from webhooks."""
    from . import watcher_agent
    out = {}
    for (flag, env), (email, ts) in watcher_agent.CHANGED_BY.items():
        k = team.email_to_key(email or "")
        if k and ts > out.get(k, (0,))[0]:
            out[k] = (ts, flag, env)
    return out


def last_seen() -> dict[str, dict]:
    """key -> {"ago": seconds, "where": text} using the most recent real signal."""
    now, out = time.time(), {}
    for k, ago in store.presence().items():
        out[k] = {"ago": ago, "where": "in the assistant"}
    for k, ts in team.LAST_LOGIN.items():
        if k not in out or now - ts < out[k]["ago"]:
            out[k] = {"ago": now - ts, "where": "signed in to Flagsmith"}
    for k, (ts, flag, env) in _changes().items():
        if k not in out or now - ts < out[k]["ago"]:
            out[k] = {"ago": now - ts, "where": f"changed {flag} in {env}"}
    return out


def presence() -> dict[str, float]:
    """key -> seconds since last seen (drop-in for store.presence(), now with Flagsmith activity too)."""
    return {k: v["ago"] for k, v in last_seen().items()}


async def escalation_loop(every: float = 60) -> None:
    """Requests nobody has answered for a while: suggest the approver's lead (from the company directory) to the requester,
    but only someone who can actually approve it in Flagsmith."""
    import asyncio
    from . import changes
    from .config import CFG
    from .connectors import directory
    while True:
        try:
            limit = float(CFG.get("delegation", {}).get("escalate_after_minutes", 30)) * 60
            with store.conn() as c:
                c.execute("CREATE TABLE IF NOT EXISTS escalations (card INTEGER PRIMARY KEY, ts REAL)")
                rows = [dict(r) for r in c.execute("SELECT * FROM cards WHERE status='sent' AND updated < ? AND id NOT IN "
                                                   "(SELECT card FROM escalations)", (time.time() - limit,))]
            for r in rows:
                with store.conn() as c:
                    c.execute("INSERT OR IGNORE INTO escalations VALUES (?, ?)", (r["id"], time.time()))
                if not directory.connected() or not r["approver"]:
                    continue
                spec, owner, approver = json.loads(r["spec"]), r["owner"], r["approver"]
                chain = directory.manager_chain(team.PEOPLE.get(approver, {}).get("email", ""))
                able = next((m for m in chain if (k := team.email_to_key(m["email"])) and k != owner and
                             team.can_change(k, spec.get("env", ""), store.directory().get(k), changes.required_permission(spec))), None)
                waited = int((time.time() - r["updated"]) // 60)
                head = (f"⏳ {team.first(approver)} hasn't answered request #{r['id']} ({r['summary']}) for {waited} min"
                        f" ({describe(approver) or 'not seen recently'}).")
                if able:
                    first = able["name"].split()[0]
                    store.add_message(owner, "self", "assistant", f"{head} Their lead, {able['name']} ({able['title']}), can approve it."
                                                                  f"\n⟨options:Ask {first} instead|Keep waiting⟩")
                elif chain:
                    store.add_message(owner, "self", "assistant", f"{head} Their lead is {chain[0]['name']} ({chain[0]['title']}), "
                                                                  f"who can't approve it in Flagsmith, but could nudge them.")
        except Exception as e:   # keep the loop alive; say why
            print("escalation check:", e, flush=True)
        await asyncio.sleep(every)


def ago(seconds: float) -> str:
    if seconds < 90:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    return f"{int(seconds // 86400)} d ago"


def describe(key: str) -> str | None:
    s = last_seen().get(key)
    return f"last seen {ago(s['ago'])} ({s['where']})" if s else None


def affinity(key: str, flag: str) -> str | None:
    """Live reasons this person knows this flag: they own it in Flagsmith, or changed it in the last 30 days."""
    if any(team.email_to_key(e or "") == key for e in fs.FLAG_OWNERS.get(flag, [])):
        return f"owns {flag} in Flagsmith"
    since = time.time() - 30 * 86400
    with store.conn() as c:
        r = c.execute("SELECT updated FROM cards WHERE status='executed' AND (decided_by=? OR (owner=? AND approver IS NULL)) "
                      "AND updated>=? AND spec LIKE ? ORDER BY updated DESC LIMIT 1", (key, key, since, f'%"{flag}"%')).fetchone()
    if r:
        return f"changed {flag} {ago(time.time() - r['updated'])}"
    ch = _changes().get(key)
    if ch and ch[1] == flag:
        return f"changed {flag} {ago(time.time() - ch[0])}"
    return None
