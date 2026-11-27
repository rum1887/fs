"""Pre-approved actions: "when this watch fires, do that", approved up front by someone with the access, valid until a
time you choose.

    fs watch "when legacy_search_v1 has no reads for 3 days, archive it, pre-approved for 2 days"

The watch is created as usual. The action becomes a card (kind "preapproval") that says exactly what will run, on which
watch, how many times, and until when. Someone who may make that change approves it: you, or an approver. Then:
  - the watch fires inside the window → the action runs once, with the approver's own Flagsmith access, under a signed
    grant for that card, logged; the owner (and approver) are told
  - the window has passed → it never runs; the owner gets the alert and the exact `fs do` to run by hand
  - `fs revoke <card>` (owner or approver) or `fs stop <watch>` disarms it at once
Permanent deletes can't be pre-approved (archive can be undone; delete can't). Permissions are re-checked when it runs.
"""
from __future__ import annotations

import json
import re
import time

from . import changes, store
from . import flagsmith as fs

MAX_VALID_SECONDS = 30 * 24 * 3600     # a pre-approval can't outlive a month
SCHEMA = """CREATE TABLE IF NOT EXISTS preapprovals (id INTEGER PRIMARY KEY, owner TEXT, watch TEXT, card INTEGER, action TEXT,
    approver TEXT, approved_at REAL, valid_until REAL, runs_left INTEGER, status TEXT, created REAL, last_result TEXT)"""

# "…, archive it" / "then turn it off" / "and set new_checkout to one_page in production" / "roll out the winner"
ACTION = re.compile(
    r"(?:,|\bthen\b|\band\b|→|;)\s*(?:please\s+)?(?P<act>archive|unarchive|delete|remove|turn\s+(?:it\s+|\w+\s+)?(?:off|on)|switch\s+(?:it\s+|\w+\s+)?(?:off|on)|"
    r"disable|enable|set\s+\w+\s+to\s+\S+|roll\s*out\s+the\s+winner)\b(?P<rest>.*)$", re.I)
VALIDITY = re.compile(r"\b(?:pre-?approv\w*|approval\s+(?:is\s+)?valid|valid)\s+(?:for|until)\s+(?P<span>.+?)(?:[,.;]|$)", re.I)


def conn():
    c = store.conn()
    c.execute(SCHEMA)
    return c


def split(words: str) -> tuple[str, dict | None, str | None]:
    """'<watch part>, <action part>[, pre-approved for <span>]' → (watch words, action, validity words)."""
    validity = None
    m = VALIDITY.search(words)
    if m:
        validity = m.group("span")
        words = (words[:m.start()] + words[m.end():]).strip(" ,;")
    m = ACTION.search(words)
    if not m:
        return words, None, validity
    act, rest = m.group("act").lower(), m.group("rest")
    watch_words = words[:m.start()].strip(" ,;")
    a: dict = {"flag": None, "env": fs.env_from_text(rest) if rest else None, "value": None}
    if act.startswith(("delete", "remove")):
        a["action"] = "delete"
    elif act == "archive":
        a["action"] = "archive"
    elif act == "unarchive":
        a["action"] = "unarchive"
    elif act.startswith(("roll", "set")):
        a["action"] = "set_value"
        sm = re.match(r"set\s+(\w+)\s+to\s+(\S+)", act + rest, re.I)
        if act.startswith("roll"):
            a["value"] = "{winner}"
        elif sm:
            a["flag"] = None if sm.group(1).lower() == "it" else sm.group(1)
            a["value"] = sm.group(2).strip(",.;")
    else:
        a["action"] = "turn_off" if re.search(r"\boff\b|disable", act) else "turn_on"
        fm = re.match(r"(?:turn|switch)\s+(\w+)\s+(?:off|on)", act, re.I)
        if fm and fm.group(1).lower() != "it":
            a["flag"] = fm.group(1)
    return watch_words, a, validity


def describe(a: dict, watch_label: str) -> str:
    flag = a.get("flag") or "the flag it fires about"
    what = {"archive": f"archive {flag}", "unarchive": f"unarchive {flag}", "turn_off": f"turn {flag} off",
            "turn_on": f"turn {flag} on",
            "set_value": f"set {flag} to {'the winning variation' if a.get('value') == '{winner}' else a.get('value')}"}.get(a["action"], a["action"])
    return what + (f" in {a['env']}" if a.get("env") and a["action"] not in changes.PROJECT_ACTIONS else "") + f", when {watch_label} fires"


def card(owner: str, perms: dict, watch_ref: str, watch_label: str, a: dict, valid_until: float, runs: int, words: str) -> int:
    """The card a person approves up front. Nothing is armed until then."""
    from . import people, team
    if a["action"] == "delete":
        raise ValueError("Deleting can't be pre-approved: it can't be undone. Pre-approve archive instead, "
                         "and delete by hand later (fs do \"delete …\").")
    valid_until = min(valid_until, time.time() + MAX_VALID_SECONDS)
    env = "Project" if a["action"] in changes.PROJECT_ACTIONS else (a.get("env") or fs.prod())
    spec = {"kind": "preapproval", "env": env, "flag": a.get("flag"), "action": a["action"], "value": a.get("value"),
            "segment": None, "watch": watch_ref, "valid_until": valid_until, "runs": runs, "template": a}
    until = time.strftime("%a %d %b %H:%M", time.localtime(valid_until))
    summary = f"pre-approve: {describe(a, f'watch #{watch_ref}')} · valid until {until} · at most {runs} time{'s' if runs != 1 else ''}"
    ok = changes.allowed(perms, {"env": env, "action": a["action"], "segment": None})
    cands = [] if ok else team.rank_approvers(env if env != "Project" else fs.prod(), a.get("flag") or "", owner, store.directory(),
                                              people.presence(), store.pending_counts(),
                                              perm=changes.required_permission({"env": env, "action": a["action"], "segment": None}))
    impact = {"audience": "runs on its own when the watch fires", "now": "nothing armed", "after": f"armed until {until}",
              "reach": f"at most {runs} run(s), each with the approver's own Flagsmith access", "journey": None,
              "existing_overrides": [], "source": "fs pre-approval",
              "notes": [f"Trigger: watch #{watch_ref} ({watch_label})", f"Action: {describe(a, 'it')}",
                        f"Valid until {until}; after that it never runs (you get the alert and a card instead).",
                        "Revoke any time: fs revoke <this card>, or stop the watch."]}
    cid = store.create_card(owner, spec, summary[:200], impact, "self" if ok else "approval", cands, reason=words)
    with conn() as c:
        c.execute("INSERT INTO preapprovals(owner, watch, card, action, valid_until, runs_left, status, created) VALUES (?,?,?,?,?,?,?,?)",
                  (owner, watch_ref, cid, json.dumps(a), valid_until, runs, "pending", time.time()))
    return cid


def arm(card_id: int, approver: str) -> str:
    """The card was approved (by its owner, or by an approver): the action may now run, until it expires."""
    with conn() as c:
        r = c.execute("SELECT * FROM preapprovals WHERE card=?", (card_id,)).fetchone()
        if not r:
            raise ValueError("no such pre-approval")
        if r["valid_until"] < time.time():
            c.execute("UPDATE preapprovals SET status='expired' WHERE id=?", (r["id"],))
            raise ValueError("this pre-approval had already expired when it was approved")
        c.execute("UPDATE preapprovals SET status='armed', approver=?, approved_at=? WHERE id=?", (approver, time.time(), r["id"]))
    return time.strftime("%a %d %b %H:%M", time.localtime(r["valid_until"]))


def revoke(who: str, card_id: int) -> bool:
    with conn() as c:
        return c.execute("UPDATE preapprovals SET status='revoked' WHERE card=? AND (owner=? OR approver=?) AND status IN ('pending','armed')",
                         (card_id, who, who)).rowcount > 0


def revoke_for_watch(owner: str, watch_ref: str) -> int:
    with conn() as c:
        return c.execute("UPDATE preapprovals SET status='revoked' WHERE owner=? AND watch=? AND status IN ('pending','armed')",
                         (owner, watch_ref)).rowcount


def for_person(who: str) -> list[dict]:
    with conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM preapprovals WHERE (owner=? OR approver=?) AND status IN ('pending','armed') "
                                           "ORDER BY id", (who, who))]
    for r in rows:
        r["action"] = json.loads(r["action"])
        if r["status"] == "armed" and r["valid_until"] < time.time():
            r["status"] = "expired"
    return rows


def _resolve(a: dict, subject: dict | None) -> dict:
    """Fill "it" / "the winner" from what the watch fired about."""
    s = subject or {}
    raw = {"action": a["action"], "flag": a.get("flag") or s.get("name") or s.get("feature"),
           "environment": a.get("env") or s.get("env") or fs.prod(), "value": a.get("value")}
    if raw["value"] == "{winner}":
        raw["value"] = s.get("winner")
    return raw


async def on_fire(owner: str, watch_ref: str, subject: dict | None, get_auth) -> list[str]:
    """A watch fired: run its pre-approved action if it's armed and still valid; otherwise say why not. Never raises."""
    from . import gateway, obo, team
    from .watch import engine
    with conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM preapprovals WHERE owner=? AND watch=? AND status='armed'", (owner, watch_ref))]
    out = []
    for p in rows:
        a = json.loads(p["action"])
        raw = _resolve(a, subject)
        label = f"pre-approved card #{p['card']}"
        if p["valid_until"] < time.time():                      # expired: never runs
            with conn() as c:
                c.execute("UPDATE preapprovals SET status='expired' WHERE id=?", (p["id"],))
            until = time.strftime("%a %d %b %H:%M", time.localtime(p["valid_until"]))
            cmd = f'fs do "{raw["action"].replace("_", " ")} {raw["flag"]}' + (f' {raw["value"]}' if raw.get("value") else "") + '"'
            engine.record_alert(owner, f"Not run: the pre-approval for watch #{watch_ref} expired {until}", [f"to do it now: {cmd}"],
                                kind="preapproval", label=label, severity="warn", key=f"pa-expired:{p['id']}")
            out.append("expired")
            continue
        auth = get_auth(p["approver"])
        if not auth:
            engine.record_alert(owner, f"Not run: {team.first(p['approver'])} needs to sign in again for {label}", [],
                                kind="preapproval", label=label, severity="warn", key=f"pa-auth:{p['id']}:{int(time.time() // 3600)}")
            out.append("no sign-in")
            continue
        try:
            fs.use_workspace(auth.get("ws"))
            async with fs.turn(auth["token"]):
                with obo.grant(p["approver"], "watcher", ["read"], ttl=60, reason=f"{label}: check"):
                    spec = await changes.normalize(auth["token"], raw)
                if not changes.allowed(auth["perms"], spec):        # access can change after approval
                    raise PermissionError(f"{team.first(p['approver'])} can't make this change any more")
                with gateway.acting_as("watcher"), obo.grant(p["approver"], "watcher", obo.scopes_for(spec), ttl=120, card=p["card"],
                                                             for_whom=owner if p["approver"] != owner else None,
                                                             reason=f"{label} for watch #{watch_ref}"):
                    result = await changes.execute(auth["token"], spec)
            left = p["runs_left"] - 1
            with conn() as c:
                c.execute("UPDATE preapprovals SET runs_left=?, status=?, last_result=? WHERE id=?",
                          (left, "used" if left <= 0 else "armed", result, p["id"]))
            by = "you" if p["approver"] == owner else team.name(p["approver"])
            lines = [f"pre-approved by {by}, valid until {time.strftime('%a %d %b %H:%M', time.localtime(p['valid_until']))}",
                     f"{left} run(s) left" if left > 0 else "that was its last run"]
            engine.record_alert(owner, f"Done automatically: {changes.summary(spec)}", lines, kind="preapproval", label=label,
                                severity="warn", key=f"pa-run:{p['id']}:{left}")
            if p["approver"] != owner:
                store.add_message(p["approver"], "self", "assistant",
                                  f"✅ Your pre-approval ran for {team.first(owner)}: {changes.summary(spec)} (card #{p['card']}).")
            out.append("ran")
        except Exception as e:
            with conn() as c:
                c.execute("UPDATE preapprovals SET last_result=? WHERE id=?", (f"failed: {str(e)[:200]}", p["id"]))
            engine.record_alert(owner, f"The pre-approved action for watch #{watch_ref} didn't run", [str(e)[:200]],
                                kind="preapproval", label=label, severity="critical", key=f"pa-fail:{p['id']}:{int(time.time())}")
            out.append("failed")
    return out
