"""Pre-approved guardrails: "if checkout completion drops below 60% in prod, turn new_checkout off".

The approval happens once, up front (by you, or by someone who can change that environment). From then on the
guard checks the metric every 30 s; if it breaks the threshold it runs the pre-approved action straight away with
the approver's Flagsmith access, tells everyone, and stops. Nobody has to be awake for the rollback.

Metrics come from the app's own events (Harbor writes checkout_started / checkout_completed per variant).
"""
from __future__ import annotations

import asyncio
import json
import re
import time

from . import flagsmith as fs
from . import changes, gateway, scheduler, store, team, watcher_agent
from .config import THRESHOLDS

METRICS = {"checkout completion": "from Flagsmith Feature Health events, reported by the store's checkout monitor"}
say = lambda me, t: store.add_message(me, "self", "assistant", t)


def conn():
    c = store.conn()
    c.execute("""CREATE TABLE IF NOT EXISTS guards (id INTEGER PRIMARY KEY, owner TEXT, card INTEGER, executor TEXT, flag TEXT, env TEXT,
                 metric TEXT, op TEXT, threshold REAL, action TEXT, expires REAL, active INTEGER, fired REAL, last_value REAL, created REAL)""")
    return c


def is_guard(text: str) -> bool:
    low = text.lower()
    return bool(re.search(r"\b(if|when|whenever|once)\b.{0,80}\b(drops?|falls?|goes (down|below|under)|below|under|less than|lower than|"
                          r"above|over|exceeds?|more than|higher than|rises?)\b", low)
                and re.search(r"\b(turn|switch|kill|disable|roll ?back|revert|shut)\b.{0,30}\b(off|it|back|down)?|\bkill\b|\bdisable\b|\broll ?back\b", low))


def parse(text: str, names: list[str]) -> dict:
    low = text.lower()
    flag = next((n for n in names if n in low), None) or ("new_checkout" if "checkout" in low else None)
    env = fs.env_from_text(low)
    m = re.search(r"(\d+(?:\.\d+)?)\s*(%|percent|pc)", low)
    thr = float(m.group(1)) if m else None
    op = "above" if re.search(r"\b(above|over|exceeds?|more than|higher than|rises?)\b", low) else "below"
    metric = "checkout completion" if re.search(r"\b(checkout|completion|conversion|convert)", low) else None
    action = "turn_on" if re.search(r"\b(turn|switch)\b.{0,20}\bon\b", low) else "turn_off"
    return {"flag": flag, "env": env, "threshold": thr, "op": op, "metric": metric, "action": action}


def metric_value(env: str, metric: str, flag: str) -> tuple[None, str]:
    """(kept for old callers) Health is read from Flagsmith Feature Health now: see flagsmith.health()."""
    return None, "see Flagsmith Feature Health"


def describe(g: dict) -> str:
    act = "turn it off" if g["action"] == "turn_off" else "turn it on"
    return f"if {g['metric']} in {g['env']} goes {g['op']} {g['threshold']:g}%, {act} ({g['flag']})"


async def handle(me: str, token: str, perms: dict, text: str, names: list[str], propose_card) -> None:
    g = parse(text, names)
    missing = [k for k in ("flag", "env", "threshold", "metric") if not g[k]]
    if "metric" in missing:
        say(me, "Which number should I watch? Right now I can watch checkout completion from the store "
                "(e.g. “if checkout completion drops below 60% in prod, turn new_checkout off”).")
        return
    if missing:
        ask = {"flag": "which flag to switch", "env": "which environment (Development or Production)", "threshold": "the threshold (e.g. 60%)"}
        say(me, "To set that guard I need " + " and ".join(ask[k] for k in missing if k in ask) + ".")
        return
    found, exp, label = watcher_agent.parse_duration(text, scheduler.tz_of(me))
    if not found:
        exp, label = time.time() + 7 * 86400, "for the next 7 days"
    spec = {"kind": "guard", "env": g["env"], "flag": g["flag"], "action": g["action"], "segment": None, "value": None,
            "guard": {**g, "expires": exp, "until": label}}
    await propose_card(me, token, perms, spec, f"Guard {label}: {describe(g)}", text)


def start(card: dict, executor: str) -> int:
    g = card["spec"]["guard"]
    with conn() as c:
        cur = c.execute("""INSERT INTO guards(owner, card, executor, flag, env, metric, op, threshold, action, expires, active, created)
                           VALUES (?,?,?,?,?,?,?,?,?,?,1,?)""", (card["owner"], card["id"], executor, g["flag"], g["env"], g["metric"],
                                                                 g["op"], g["threshold"], g["action"], g["expires"], time.time()))
        return cur.lastrowid


async def loop(get_auth, every: float = 30):
    while True:
        try:
            with conn() as c:
                rows = [dict(r) for r in c.execute("SELECT * FROM guards WHERE active=1")]
            for g in rows:
                if g["expires"] and time.time() > g["expires"]:
                    with conn() as c:
                        c.execute("UPDATE guards SET active=0 WHERE id=?", (g["id"],))
                    say(g["owner"], f"🛡️ Guard #{g['id']} ended: the time you set is up. It never had to act.")
                    continue
                # health comes from Flagsmith Feature Health (reported by the app's monitor), read as the executor
                auth = get_auth(g["executor"])
                fs.use_workspace((auth or {}).get("ws"))   # run in that person's project
                if not auth:
                    continue
                from . import obo
                with gateway.acting_as("guard"), obo.grant(g["executor"], "guard", ["read"], ttl=60, reason=f"guard #{g['id']} check"):
                    h = await fs.health(auth["token"], g["flag"], g["env"])
                if not h or h["at"] < g["created"] or h["status"] != "unhealthy":
                    continue
                val, why = h["value"], f"Flagsmith Feature Health: {h['reason']}"
                with conn() as c:
                    c.execute("UPDATE guards SET last_value=? WHERE id=?", (val, g["id"]))
                if val is not None and not ((val < g["threshold"]) if g["op"] == "below" else (val > g["threshold"])):
                    continue
                spec = {"env": g["env"], "flag": g["flag"], "action": g["action"], "value": None, "segment": None}
                if not auth:
                    say(g["owner"], f"🛡️ Guard #{g['id']} tripped ({why}) but {team.first(g['executor'])} isn't signed in, so I couldn't act. "
                                    f"Please {changes.summary(spec)} now.")
                    continue
                try:
                    from . import obo
                    with gateway.acting_as("guard"), obo.grant(g["executor"], "guard", ["read", f"write:{g['env']}"], ttl=120,
                                                               card=g["card"], for_whom=g["owner"] if g["executor"] != g["owner"] else None,
                                                               reason=f"guard #{g['id']} tripped"):
                        await changes.execute(auth["token"], spec)
                    result = f"Done, with {team.first(g['executor'])}'s pre-approval: {changes.summary(spec)}."
                except Exception as e:   # tell people; don't crash the loop
                    result = f"I tried ({changes.summary(spec)}) but Flagsmith refused: {str(e)[:120]}"
                with conn() as c:
                    c.execute("UPDATE guards SET active=0, fired=? WHERE id=?", (time.time(), g["id"]))
                msg = (f"🛡️ Guard #{g['id']} tripped: Flagsmith reports {g['flag']} unhealthy in {g['env']}"
                       + (f", {g['metric']} {val:g}%, {g['op']} your {g['threshold']:g}%" if val is not None else "")
                       + f" ({why}). {result}")
                say(g["owner"], msg)
                if g["executor"] != g["owner"]:
                    say(g["executor"], msg.replace("your", f"{team.first(g['owner'])}'s"))
        except Exception:
            pass
        await asyncio.sleep(every)
