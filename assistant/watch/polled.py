"""Watches that poll Flagsmith instead of waiting for its change feed: any Flagsmith read (segments, experiments,
change requests...), a derived read (`fs_reads.DERIVED`: stale flags, experiment winners), or one flag's state.

They live in the same `watches` table as event watches (same ids, same alerts, same stop, same pre-approvals); only
`spec.source = "poll"` differs. Each check runs with the owner's own token under a short read grant.

    read     {"source": "poll", "call": {"tool", "args"}, "when": "<what to be told about>"}
             item sets ({"items": {...}}): one alert per newly appearing item, no model
             anything else: alert when it changes (and matches `when`, if given)
    flag     {"source": "poll", "flag": "dark_mode", "env": "Production", "change": "any" | "on" | "off" | "value"}
             checked at once when Flagsmith's environment webhook says that flag changed (`poke`)
"""
from __future__ import annotations

import asyncio
import json
import time

from .. import flagsmith as fs, gateway, store, team
from . import engine

CHANGE = {"any": "changes", "on": "turns on", "off": "turns off", "value": "changes value"}

# Flagsmith's environment webhooks say who changed a flag: (flag, env) -> (email, time)
CHANGED_BY: dict[tuple[str, str], tuple[str, float]] = {}


def flag_label(flag: str, env: str, change: str = "any") -> str:
    return f"when {flag} {CHANGE[change]} in {env}"


async def flag_state(token: str, flag: str, env: str) -> dict:
    f = await fs.flag(token, env, flag)
    return {"enabled": f["enabled"], "value": f["value"], "overrides": sorted(o["segment"] or "" for o in f["segment_overrides"])}


def _save(wid: int, state: dict, fired: int = 0) -> None:
    with engine.conn() as c:
        c.execute("UPDATE watches SET state=?, fired=fired+?, last_fire=CASE WHEN ?>0 THEN ? ELSE last_fire END WHERE id=?",
                  (json.dumps(state, default=str), fired, fired, time.time(), wid))


# ---------------- create ----------------

async def create_read(owner: str, token: str, call: dict, label: str, tell_me_when: str, expires: float | None,
                      until: str, text: str) -> str:
    """Watch any Flagsmith read: baseline now, compare at every check."""
    from .. import fs_reads
    value = fs_reads.stable(await fs_reads.run(token, call))
    state = {"value": value, "digest": fs_reads.digest(value), "checked": time.time(), "errors": 0}
    if "items" in value:                         # an item set: what's already there counts, report it on the first check
        state.update(value={"items": {}}, digest="", checked=0)
    wid = engine.create(owner, None, {"source": "poll", "call": call, "when": tell_me_when or ""}, label, text, expires, state)
    when = (f"when {tell_me_when}." if tell_me_when else
            "once for each match (and right away if something matches now)." if "items" in value else "when it changes.")
    return (f"🔔 Watching #{wid} {until}: {label}. I'll check Flagsmith every {fs_reads.POLL_SECONDS // 60} minutes and message you "
            + when + f" Say “stop watching #{wid}” to end it sooner.")


async def create_flag(owner: str, token: str, flag: str, env: str, change: str, expires: float | None, until: str, text: str) -> str:
    snap = await flag_state(token, flag, env)
    label = flag_label(flag, env, change)
    wid = engine.create(owner, None, {"source": "poll", "flag": flag, "env": env, "change": change}, label, text, expires, snap)
    now = f" Right now it's {'on' if snap['enabled'] else 'off'}" + (f" with value “{snap['value']}”" if snap["value"] not in (None, "") else "") + \
          (f" and overrides for {', '.join(snap['overrides'])}" if snap["overrides"] else "") + "."
    return f"🔔 Watching #{wid} {until}: I'll message you {label}.{now} Say “stop watching #{wid}” to end it sooner."


# ---------------- check ----------------

async def _check_read(w: dict, token: str, get_auth=None) -> None:
    from .. import fs_reads, preapproved
    spec, state = w["spec"], w["state"]
    if time.time() - state.get("checked", 0) < fs_reads.POLL_SECONDS:
        return
    state["checked"] = time.time()
    try:
        value = fs_reads.stable(await fs_reads.run(token, spec["call"]))
    except Exception as e:                      # report once after repeated failures, then keep trying
        state["errors"] = state.get("errors", 0) + 1
        if state["errors"] == 3:
            store.add_message(w["owner"], "self", "assistant",
                              f"🔔 I couldn't check watch #{w['id']} ({w['label']}) three times in a row: {str(e)[:160]}. I'll keep trying.")
        _save(w["id"], state)
        return
    state["errors"] = 0
    d = fs_reads.digest(value)
    fired = 0
    if "items" in value:                         # an item set: one alert per item that newly appears, no model
        before = set((state.get("value") or {}).get("items", {}))
        for key, item in value["items"].items():
            if key in before:
                continue
            fired += 1
            engine.record_alert(w["owner"], item["title"], item.get("lines") or [], kind="item",
                                label=f"watch #{w['id']}: {w['label']}", why=w.get("text") or "", key=f"item:{w['id']}:{key}",
                                extra={"subject": item.get("subject"), "watch": w["id"]})
            if get_auth:
                await preapproved.on_fire(w["owner"], str(w["id"]), item.get("subject"), get_auth)
        state.update(value=value, digest=d)
    elif d != state.get("digest"):
        changes = fs_reads.diff(state.get("value"), value)
        hit, msg = await fs_reads.judge(spec.get("when") or "", state.get("value"), value, changes)
        if hit:
            fired = 1
            engine.record_alert(w["owner"], f"{w['label']}: {msg}", changes[:6], kind="read", label=f"watch #{w['id']}",
                                why=w.get("text") or "", extra={"call": spec["call"], "watch": w["id"]})
            if get_auth:
                await preapproved.on_fire(w["owner"], str(w["id"]), None, get_auth)
        state.update(value=value, digest=d)
    _save(w["id"], state, fired)


def who_did(flag: str, env: str, since: float) -> str:
    with store.conn() as c:
        r = c.execute("SELECT * FROM cards WHERE status='executed' AND updated>=? AND spec LIKE ? AND spec LIKE ? ORDER BY updated DESC LIMIT 1",
                      (since - 5, f'%"{flag}"%', f'%"{env}"%')).fetchone()
        sch = c.execute("SELECT 1 FROM schedules WHERE last_run>=? AND params LIKE ? AND params LIKE ?",
                        (since - 5, f'%"{flag}"%', f'%"{env}"%')).fetchone() if not r and c.execute(
            "SELECT name FROM sqlite_master WHERE name='schedules'").fetchone() else None
    if r:
        by = r["decided_by"] or r["owner"]
        asked = f", asked by {team.first(r['owner'])}" if r["owner"] != by else ""
        return f"{team.first(by)} through fs{asked}"
    if sch:
        return "a scheduled job"
    hook = CHANGED_BY.get((flag, env))
    if hook and hook[1] >= since - 5 and hook[0]:
        k = team.email_to_key(hook[0])
        return f"{team.name(k) if k else hook[0]}, directly in Flagsmith (from Flagsmith's webhook)"
    return "someone outside fs (Flagsmith UI or API)"


async def _check_flag(w: dict, token: str, get_auth=None) -> None:
    from .. import preapproved
    spec, old = w["spec"], w["state"]
    try:
        cur = await flag_state(token, spec["flag"], spec["env"])
    except fs.FlagsmithError:
        return
    if cur == old:
        return
    parts = []
    if cur["enabled"] != old.get("enabled"):
        parts.append(f"turned {'on' if cur['enabled'] else 'off'}")
    if cur["value"] != old.get("value"):
        parts.append(f"value “{old.get('value')}” → “{cur['value']}”")
    added, removed = set(cur["overrides"]) - set(old.get("overrides", [])), set(old.get("overrides", [])) - set(cur["overrides"])
    if added:
        parts.append(f"new override for {', '.join(sorted(added))}")
    if removed:
        parts.append(f"override removed for {', '.join(sorted(removed))}")
    hit = {"any": bool(parts), "on": cur["enabled"] and not old.get("enabled"), "off": bool(old.get("enabled")) and not cur["enabled"],
           "value": cur["value"] != old.get("value")}[spec.get("change", "any")]
    _save(w["id"], cur, int(bool(hit)))
    if hit:
        who = who_did(spec["flag"], spec["env"], time.time() - 60)
        engine.record_alert(w["owner"], f"{spec['flag']} in {spec['env']}: {', '.join(parts)}", [f"by {who}"], kind="flag",
                            label=f"watch #{w['id']}", why=w.get("text") or "", key=f"flag:{w['id']}:{json.dumps(cur, sort_keys=True)}:{int(time.time())}",
                            extra={"where": {"environment": spec["env"]}, "watch": w["id"]})
        if get_auth:
            await preapproved.on_fire(w["owner"], str(w["id"]), {"name": spec["flag"], "env": spec["env"]}, get_auth)


async def check(w: dict, token: str, get_auth=None) -> None:
    return await (_check_flag if w["spec"].get("flag") and not w["spec"].get("call") else _check_read)(w, token, get_auth)


async def _as_owner(w: dict, get_auth) -> None:
    auth = get_auth(w["owner"])
    if not auth:
        return
    fs.use_workspace(auth.get("ws"))           # run in that person's project
    from .. import obo
    with gateway.acting_as("watcher"), obo.grant(w["owner"], "watcher", ["read"], ttl=120, reason=f"watch #{w['id']}"):
        await check(w, auth["token"], get_auth)


async def poke(flag: str, env: str, get_auth) -> None:
    """A webhook said this flag changed: check the watches on it now instead of at the next tick."""
    for w in engine.active(source="poll"):
        if w["spec"].get("flag") == flag and w["spec"].get("env") == env and not w["spec"].get("call"):
            await _as_owner(w, get_auth)


async def loop(get_auth, every: float = 10) -> None:
    while True:
        try:
            for w in engine.active(source="poll"):
                if not w["expires"] or w["expires"] > time.time():   # expiry is the engine's job (one place for both sources)
                    await _as_owner(w, get_auth)
        except Exception as e:
            print("polled watch error:", e, flush=True)
        await asyncio.sleep(every)
