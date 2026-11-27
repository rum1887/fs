"""The Watcher agent: background watches on Flagsmith that message you when something happens.

    "tell me if anyone changes new_checkout in Production"
    "alert me when dark_mode turns on in prod"
    "let me know if free_shipping_banner changes value in dev"
    "notify me when someone asks me to approve something"

Read-only (gateway): it polls Flagsmith with your own token and compares snapshots. If a change came
through the assistants it says who; otherwise it says it happened outside them (Flagsmith UI or API).
"""
from __future__ import annotations

import asyncio
import json
import re
import time

from . import changes, gateway, store, team
from . import flagsmith as fs

SCHEMA = """CREATE TABLE IF NOT EXISTS watchers (id INTEGER PRIMARY KEY, owner TEXT, kind TEXT, flag TEXT, env TEXT,
  condition TEXT, snapshot TEXT, active INTEGER, created REAL, fired INTEGER DEFAULT 0, once INTEGER DEFAULT 0, text TEXT)"""


def conn():
    c = store.conn()
    c.execute(SCHEMA)
    if "expires" not in {r["name"] for r in c.execute("PRAGMA table_info(watchers)")}:
        c.execute("ALTER TABLE watchers ADD COLUMN expires REAL")
    return c


DURATION_OPTIONS = ["Until end of today", "Next 2 days", "Next week", "Until I say stop"]


def parse_duration(text: str, tz) -> tuple[bool, float | None, str]:
    """(found, expires_ts or None for 'until stopped', label). Only what the user said; nothing is assumed."""
    import datetime as dt
    low = text.lower()
    now = dt.datetime.now(tz)
    if re.search(r"until i (say )?stop|until (it'?s )?stopped|until it (ends|finishes|completes)|forever|indefinitely|no end", low):
        return True, None, "until you stop it"
    m = re.search(r"\b(?:for|next|over)\s+(?:the\s+)?(?:next\s+)?(\d+|a|an|one|two|three)\s*(min(?:ute)?s?|hours?|hrs?|days?|weeks?)\b", low) or \
        re.search(r"\bnext\s+(\d+)\s*(min(?:ute)?s?|hours?|days?|weeks?)\b", low) or \
        re.fullmatch(r"\W*(\d+|a|an|one|two|three)\s*(min(?:ute)?s?|hours?|hrs?|days?|weeks?)\W*", low)   # a bare answer: "2 days"
    if m:
        n = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3}.get(m.group(1), None) or int(m.group(1))
        unit = m.group(2)
        delta = dt.timedelta(minutes=n) if unit.startswith("min") else dt.timedelta(hours=n) if unit.startswith("h") else \
            dt.timedelta(weeks=n) if unit.startswith("w") else dt.timedelta(days=n)
        end = now + delta
        return True, end.timestamp(), f"until {end.strftime('%a %d %b %H:%M')}"
    if re.search(r"\b(today|end of (the )?day|until tonight)\b", low):
        end = now.replace(hour=23, minute=59, second=0)
        return True, end.timestamp(), "until the end of today"
    if re.search(r"\b(this week|next week|a week)\b", low):
        end = now + dt.timedelta(days=7)
        return True, end.timestamp(), f"until {end.strftime('%a %d %b')}"
    m = re.search(r"\buntil\s+(monday|tuesday|wednesday|thursday|friday|saturday|sunday|tomorrow)\b", low)
    if m:
        days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
        ahead = 1 if m.group(1) == "tomorrow" else ((days.index(m.group(1)) - now.weekday()) % 7 or 7)
        end = (now + dt.timedelta(days=ahead)).replace(hour=23, minute=59, second=0)
        return True, end.timestamp(), f"until {end.strftime('%a %d %b')}"
    return False, None, ""


def say(owner: str, text: str):
    store.add_message(owner, "self", "assistant", text)


async def snapshot(token: str, flag: str, env: str) -> dict:
    f = await fs.flag(token, env, flag)
    return {"enabled": f["enabled"], "value": f["value"], "overrides": sorted(o["segment"] or "" for o in f["segment_overrides"])}


def describe(w: dict) -> str:
    if w["kind"] == "flagsmith":
        what = json.loads(w["snapshot"]).get("label") or w["flag"]
        return f"{what}" + (f": when {w['condition']}" if w.get("condition") else ": when it changes")
    if w["kind"] == "requests":
        return "when someone asks you to approve something"
    cond = {"any": "changes", "on": "turns on", "off": "turns off", "value": "changes value"}[w["condition"]]
    return f"when {w['flag']} {cond} in {w['env']}"


def parse(text: str, names: list[str]) -> dict | None:
    low = text.lower()
    if not re.search(r"\b(tell|notify|alert|ping|let)\b.*\b(me|us)\b|\bwatch\b|\bkeep an eye\b|\bwhen(ever)?\b.*\b(changes?|turns?|flips?)\b", low):
        return None
    if re.search(r"\b(ask(s|ed)? me|approv|request(s)? (for|to) me|waiting (for|on) me)\b", low):
        return {"kind": "requests", "flag": None, "env": None, "condition": "any"}
    flag = next((n for n in names if n in low or n.replace("_", " ") in low), None)
    if not flag:
        words = set(re.findall(r"[a-z]{4,}", low))
        cands = [n for n in names if words & set(n.split("_"))]
        flag = cands[0] if len(cands) == 1 else ("?" + "|".join(cands or names))
    env = fs.env_from_text(low)
    cond = "on" if re.search(r"\b(turns?|goes|switch\w*|flips?) on\b|\benabled?\b", low) else \
           "off" if re.search(r"\b(turns?|goes|switch\w*|flips?) off\b|\bdisabled?\b", low) else \
           "value" if re.search(r"\bvalue\b|\btext\b", low) else "any"
    return {"kind": "flag", "flag": flag, "env": env, "condition": cond}


async def create(owner: str, token: str, w: dict, text: str) -> str:
    expires, until = w.get("expires"), w.get("until") or "until you stop it"
    snap = await snapshot(token, w["flag"], w["env"]) if w["kind"] == "flag" else {"seen": [c["id"] for c in store.cards_for(owner)[1] if c["status"] == "sent"]}
    with conn() as c:
        cur = c.execute("INSERT INTO watchers(owner, kind, flag, env, condition, snapshot, active, created, text, expires) VALUES (?,?,?,?,?,?,1,?,?,?)",
                        (owner, w["kind"], w["flag"], w["env"], w["condition"], json.dumps(snap), time.time(), text, expires))
        wid = cur.lastrowid
    now = ""
    if w["kind"] == "flag":
        now = f" Right now it's {'on' if snap['enabled'] else 'off'}" + (f" with value “{snap['value']}”" if snap["value"] not in (None, "") else "") + \
              (f" and overrides for {', '.join(snap['overrides'])}" if snap["overrides"] else "") + "."
    return f"🔔 Watching #{wid} {until}: I'll message you {describe(w | {'id': wid})}.{now} Say “stop watching #{wid}” to end it sooner."


async def create_read(owner: str, token: str, call: dict, label: str, tell_me_when: str, expires: float | None,
                      until: str, text: str) -> str:
    """Watch any Flagsmith read (segments, experiments, change requests, health events...): baseline now, compare later."""
    from . import fs_reads
    value = fs_reads.stable(await fs_reads.run(token, call))
    snap = {"call": call, "label": label, "value": value, "digest": fs_reads.digest(value), "checked": time.time(), "errors": 0}
    if "items" in value:                         # an item set: what's already there counts, report it on the first check
        snap.update(value={"items": {}}, digest="", checked=0)
    with conn() as c:
        cur = c.execute("INSERT INTO watchers(owner, kind, flag, env, condition, snapshot, active, created, text, expires) VALUES (?,?,?,?,?,?,1,?,?,?)",
                        (owner, "flagsmith", call["tool"], None, tell_me_when or "", json.dumps(snap, default=str), time.time(), text, expires))
        wid = cur.lastrowid
    when = (f"when {tell_me_when}." if tell_me_when else
            "once for each match (and right away if something matches now)." if "items" in value else "when it changes.")
    return (f"🔔 Watching #{wid} {until}: {label}. I'll check Flagsmith every {fs_reads.POLL_SECONDS // 60} minutes and message you "
            + when + f" Say “stop watching #{wid}” to end it sooner.")


async def _check_read(w: dict, token: str, get_auth=None) -> None:
    from . import fs_reads
    snap = json.loads(w["snapshot"])
    if time.time() - snap.get("checked", 0) < fs_reads.POLL_SECONDS:
        return
    snap["checked"] = time.time()
    try:
        value = fs_reads.stable(await fs_reads.run(token, snap["call"]))
    except Exception as e:                      # report once after repeated failures, then keep trying
        snap["errors"] = snap.get("errors", 0) + 1
        if snap["errors"] == 3:
            say(w["owner"], f"🔔 I couldn't check watch #{w['id']} ({snap['label']}) three times in a row: {str(e)[:160]}. I'll keep trying.")
        with conn() as cx:
            cx.execute("UPDATE watchers SET snapshot=? WHERE id=?", (json.dumps(snap, default=str), w["id"]))
        return
    snap["errors"] = 0
    d = fs_reads.digest(value)
    fired = 0
    from .watch import engine
    if "items" in value:                         # an item set: one alert per item that newly appears, no model
        before = set((snap["value"] or {}).get("items", {}))
        for key, item in value["items"].items():
            if key in before:
                continue
            fired += 1
            engine.record_alert(w["owner"], item["title"], item.get("lines") or [], kind="item",
                                label=f"watch #{w['id']}: {snap['label']}", why=w.get("text") or "", key=f"item:{w['id']}:{key}",
                                extra={"subject": item.get("subject")})
            if get_auth:
                from . import preapproved
                await preapproved.on_fire(w["owner"], str(w["id"]), item.get("subject"), get_auth)
        snap.update(value=value, digest=d)
    elif d != snap["digest"]:
        changes = fs_reads.diff(snap["value"], value)
        hit, msg = await fs_reads.judge(w.get("condition") or "", snap["value"], value, changes)
        if hit:
            fired = 1
            engine.record_alert(w["owner"], f"{snap['label']}: {msg}", changes[:6], kind="read", label=f"watch #{w['id']}",
                                why=w.get("text") or "", extra={"call": snap["call"]})
            if get_auth:
                from . import preapproved
                await preapproved.on_fire(w["owner"], str(w["id"]), None, get_auth)
        snap.update(value=value, digest=d)
    with conn() as cx:
        cx.execute("UPDATE watchers SET snapshot=?, fired=fired+? WHERE id=?", (json.dumps(snap, default=str), fired, w["id"]))


def list_for(owner: str) -> list[dict]:
    with conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM watchers WHERE owner=? AND active=1 ORDER BY id", (owner,))]


def stop(owner: str, wid: int) -> bool:
    with conn() as c:
        return c.execute("UPDATE watchers SET active=0 WHERE id=? AND owner=?", (wid, owner)).rowcount > 0


# Flagsmith's webhooks tell us who changed a flag: (flag, env) -> (email, time)
CHANGED_BY: dict[tuple[str, str], tuple[str, float]] = {}


def who_did(flag: str, env: str, since: float) -> str:
    with store.conn() as c:
        r = c.execute("SELECT * FROM cards WHERE status='executed' AND updated>=? AND spec LIKE ? AND spec LIKE ? ORDER BY updated DESC LIMIT 1",
                      (since - 5, f'%"{flag}"%', f'%"{env}"%')).fetchone()
    if r:
        by = r["decided_by"] or r["owner"]
        asked = f", asked by {team.first(r['owner'])}" if r["owner"] != by else ""
        return f"{team.first(by)} through the assistants{asked}"
    with store.conn() as c:
        sch = c.execute("SELECT 1 FROM schedules WHERE last_run>=? AND params LIKE ? AND params LIKE ?",
                        (since - 5, f'%"{flag}"%', f'%"{env}"%')).fetchone() if c.execute(
            "SELECT name FROM sqlite_master WHERE name='schedules'").fetchone() else None
    if sch:
        return "a scheduled job"
    hook = CHANGED_BY.get((flag, env))
    if hook and hook[1] >= since - 5 and hook[0]:
        k = team.email_to_key(hook[0])
        return f"{team.name(k) if k else hook[0]}, directly in Flagsmith (from Flagsmith's webhook)"
    return "someone outside the assistants (Flagsmith UI or API)"


async def poke(flag: str, env: str, get_auth) -> None:
    """A webhook said this flag changed: check the matching watches now instead of at the next 10 s tick."""
    with conn() as c:
        ws = [dict(r) for r in c.execute("SELECT * FROM watchers WHERE active=1 AND kind='flag' AND flag=? AND env=?", (flag, env))]
    for w in ws:
        auth = get_auth(w["owner"])
        fs.use_workspace((auth or {}).get("ws"))   # run in that person's project
        if auth:
            from . import obo
            async with gateway.acting_as("watcher"), obo.grant(w["owner"], "watcher", ["read"], ttl=120, reason=f"watch #{w['id']}"):
                await check_one(w, auth["token"])


async def check_one(w: dict, token: str, get_auth=None) -> None:
    if w["kind"] == "flagsmith":
        return await _check_read(w, token, get_auth)
    old = json.loads(w["snapshot"])
    if w["kind"] == "requests":
        waiting = [c for c in store.cards_for(w["owner"])[1] if c["status"] == "sent"]
        new = [c for c in waiting if c["id"] not in old.get("seen", [])]
        for c in new:
            say(w["owner"], f"🔔 {team.first(c['owner'])} is asking you to approve: {c['summary']}. It's in your chat with {team.first(c['owner'])}'s assistant.")
        if new:
            with conn() as cx:
                cx.execute("UPDATE watchers SET snapshot=?, fired=fired+? WHERE id=?",
                           (json.dumps({"seen": old.get("seen", []) + [c["id"] for c in new]}), len(new), w["id"]))
        return
    try:
        cur = await snapshot(token, w["flag"], w["env"])
    except fs.FlagsmithError:
        return
    if cur == old:
        return
    parts = []
    if cur["enabled"] != old["enabled"]:
        parts.append(f"turned {'on' if cur['enabled'] else 'off'}")
    if cur["value"] != old["value"]:
        parts.append(f"value “{old['value']}” → “{cur['value']}”")
    added, removed = set(cur["overrides"]) - set(old["overrides"]), set(old["overrides"]) - set(cur["overrides"])
    if added:
        parts.append(f"new override for {', '.join(sorted(added))}")
    if removed:
        parts.append(f"override removed for {', '.join(sorted(removed))}")
    hit = {"any": bool(parts), "on": cur["enabled"] and not old["enabled"], "off": old["enabled"] and not cur["enabled"],
           "value": cur["value"] != old["value"]}[w["condition"]]
    with conn() as cx:
        cx.execute("UPDATE watchers SET snapshot=?, fired=fired+? WHERE id=?", (json.dumps(cur), int(hit), w["id"]))
    if hit:
        say(w["owner"], f"🔔 {w['flag']} in {w['env']}: {', '.join(parts)}. By {who_did(w['flag'], w['env'], time.time() - 60)}. (watch #{w['id']})")


async def loop(get_auth, every: float = 10):
    while True:
        try:
            with conn() as c:
                expired = [dict(r) for r in c.execute("SELECT * FROM watchers WHERE active=1 AND expires IS NOT NULL AND expires<=?", (time.time(),))]
                for w in expired:
                    c.execute("UPDATE watchers SET active=0 WHERE id=?", (w["id"],))
                ws = [dict(r) for r in c.execute("SELECT * FROM watchers WHERE active=1")]
            for w in expired:
                say(w["owner"], f"🔔 Stopped watching #{w['id']} ({describe(w)}): the time you set is up. "
                                + (f"It fired {w['fired']} time{'s' if w['fired'] != 1 else ''}." if w["fired"] else "Nothing happened."))
            for w in ws:
                auth = get_auth(w["owner"])
                fs.use_workspace((auth or {}).get("ws"))   # run in that person's project
                if not auth:
                    continue
                from . import obo
                with gateway.acting_as("watcher"), obo.grant(w["owner"], "watcher", ["read"], ttl=120, reason=f"watch #{w['id']}"):
                    await check_one(w, auth["token"], get_auth)
        except Exception as e:
            print("watcher error:", e, flush=True)
        await asyncio.sleep(every)


async def handle(owner: str, token: str, perms: dict, text: str) -> None:
    low = text.lower()
    m = re.search(r"(?:stop|cancel|end)\s+watch\w*\s*#?(\d+)", low)
    if m:
        say(owner, f"Stopped watching #{m.group(1)}." if stop(owner, int(m.group(1))) else "No such watch.")
        return
    if re.search(r"(what|which|list|show|my)\b.*\bwatch", low):
        ws = list_for(owner)
        say(owner, "Watching:\n" + "\n".join(f"#{w['id']} {describe(w)}" + (time.strftime(" · until %a %d %b %H:%M", time.localtime(w["expires"])) if w["expires"] else " · until you stop it")
                                         + (f" · fired {w['fired']}×" if w["fired"] else "") for w in ws)
            if ws else "Nothing is being watched. Try “tell me if anyone changes new_checkout in Production”.")
        return
    names = [f["name"] for f in await fs.flags(token, fs.prod())]
    w = parse(text, names)
    if not w:
        if not re.search(r"\b(watch|notify|alert|keep an eye|tell me|let me know|ping)\b", low):
            from . import chat_agent       # not a watch request after all
            async with __import__("assistant.gateway", fromlist=["x"]).acting_as("chat"):
                await chat_agent.converse(owner, token, perms, text)
            return
        say(owner, "What should I watch? For example “tell me if anyone changes new_checkout in Production”.")
        return
    if w["kind"] == "flag" and w["flag"].startswith("?"):
        say(owner, "Which flag should I watch?\n⟨options:" + w["flag"][1:] + "⟩")
        PENDING[owner] = {"text": text, "w": w, "missing": "flag"}
        return
    if w["kind"] == "flag" and not w["env"]:
        say(owner, f"Watch {w['flag']} in which environment?\n⟨options:Development|Production⟩")
        PENDING[owner] = {"text": text, "w": w, "missing": "env"}
        return
    await finish(owner, token, w, text)


async def finish(owner: str, token: str, w: dict, text: str):
    """Last step: how long? Ask if the user didn't say."""
    from . import scheduler
    found, exp, label = parse_duration(text, scheduler.tz_of(owner))
    if not found:
        PENDING[owner] = {"text": text, "w": w, "missing": "duration"}
        say(owner, f"For how long should I watch {describe(w)}?\n⟨options:{'|'.join(DURATION_OPTIONS)}⟩")
        return
    say(owner, await create(owner, token, w | {"expires": exp, "until": label}, text))


PENDING: dict[str, dict] = {}


async def answer(owner: str, token: str, text: str) -> bool:
    """A reply to a question the Watcher agent asked."""
    st = PENDING.pop(owner, None)
    if not st:
        return False
    w, a = st["w"], text.strip()
    if st["missing"] == "flag":
        if not re.fullmatch(r"[a-z0-9_]+", a.lower()):
            return False
        w["flag"] = a.lower()
        if not w["env"]:
            PENDING[owner] = {**st, "w": w, "missing": "env"}
            say(owner, f"Watch {w['flag']} in which environment?\n⟨options:Development|Production⟩")
            return True
    elif st["missing"] == "env":
        env = fs.env_alias(a)
        if not env:
            return False          # not an answer to the question: the orchestrator handles it as a new message
        w["env"] = env
    elif st["missing"] == "duration":
        from . import scheduler
        found, exp, label = parse_duration(a.replace("Next", "for the next").replace("Until end of today", "today"), scheduler.tz_of(owner))
        if not found:
            return False
        say(owner, await create(owner, token, w | {"expires": exp, "until": label}, st["text"]))
        return True
    await finish(owner, token, w, st["text"])
    return True
