"""The Workflow agent: long, multi-step tasks that run on their own once a person approves the plan.

    "roll out dark_mode in production: staff first, then 10% of users tomorrow, then everyone on friday"
    "set new_checkout to one_page in dev for staff, then beta testers, then everyone, 2 minutes apart"

Steps run at their times without check-ins. Before every step after the first, a health gate compares
Harbor's checkout completion rate on the new value against everyone else; if it's worse, the workflow
pauses and asks. The last "everyone" step also removes the step-by-step overrides.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import time

from .config import THRESHOLDS
from . import people
from . import changes, gateway, scheduler, store, team
from . import flagsmith as fs

SCHEMA = """CREATE TABLE IF NOT EXISTS workflows (id INTEGER PRIMARY KEY, owner TEXT, executor TEXT, flag TEXT, env TEXT,
  action TEXT, value TEXT, steps TEXT, status TEXT, card INTEGER, created REAL, text TEXT)"""
AUDIENCES = [("staff", "staff"), ("beta", "beta testers"), ("10%", "10% of users"), ("everyone", None), ("all users", None),
             ("everybody", None), ("100%", None)]
PENDING: dict[str, int] = {}          # owner -> workflow id waiting for "Continue" / "Stop"


def conn():
    c = store.conn()
    c.execute(SCHEMA)
    return c


def say(owner: str, text: str, card: int | None = None):
    store.add_message(owner, "self", "assistant", text, card=card)


def is_workflow(text: str) -> bool:
    low = text.lower()
    return bool(re.search(r"\b(roll ?out|ramp|gradual\w*|step by step|in stages|phased)\b", low) or
                (low.count(" then ") >= 1 and re.search(r"\b(staff|beta|\d+%|everyone)\b", low)))


# ---------------- parsing ----------------

def parse(text: str, names: list[str], tz) -> dict:
    low = text.lower()
    flag = next((n for n in names if n in low or n.replace("_", " ") in low), None)
    env = fs.env_from_text(low) or fs.prod()
    vm = re.search(r"\bto ([a-z0-9_]+)\b(?! (?:staff|beta|everyone|\d+%))", low)
    action, value = ("set_value", vm.group(1)) if vm and vm.group(1) not in ("staff", "beta", "everyone", "users", "all", "production", "prod", "dev", "development") \
        and not vm.group(1).isdigit() else ("turn_on", None)
    # audiences in the order they're mentioned
    found = []
    for m in re.finditer(r"staff|beta(?: testers)?|\d+\s*%|everyone|everybody|all users|100%", low):
        key = m.group(0)
        seg = "staff" if key == "staff" else "beta testers" if key.startswith("beta") else None if key in ("everyone", "everybody", "all users", "100%") \
            else "10% of users" if key.replace(" ", "") == "10%" else ("?" + key)
        if seg not in [f[0] for f in found]:
            found.append((seg, m.start()))
    if not found or found[-1][0] is not None:
        found.append((None, len(low)))        # always finish with everyone
    # times: "N minutes/hours/days apart", or a time phrase in each step's chunk, or a default ladder
    apart = re.search(r"(\d+)\s*(min(?:ute)?s?|hours?|days?)\s+apart", low)
    now = dt.datetime.now(tz)
    steps = []
    for i, (seg, pos) in enumerate(found):
        if apart:
            n, unit = int(apart.group(1)), apart.group(2)
            delta = dt.timedelta(minutes=n) if unit.startswith("min") else dt.timedelta(hours=n) if unit.startswith("h") else dt.timedelta(days=n)
            at = now + delta * i if i else now + dt.timedelta(seconds=5)
        else:
            nxt = found[i + 1][1] if i + 1 < len(found) else len(low)
            chunk = low[pos:nxt]
            from .scheduler_agent import parse_when
            w = parse_when(chunk, tz) if re.search(r"\d|tomorrow|today|tonight|monday|tuesday|wednesday|thursday|friday|saturday|sunday", chunk) else None
            if w and w["repeat"] == "once":
                at = dt.datetime.fromisoformat(w["date"] + "T" + w["time"]).replace(tzinfo=tz)
            elif i == 0:
                at = now + dt.timedelta(seconds=5)
            else:   # default ladder: next day at 10:00 after the previous step
                prev = dt.datetime.fromtimestamp(steps[-1]["at"], tz)
                at = (prev + dt.timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
        steps.append({"i": i, "segment": seg, "at": at.timestamp(), "label": at.strftime("%a %d %b %H:%M") if i or apart else "right after approval",
                      "status": "pending"})
    return {"flag": flag, "env": env, "action": action, "value": value, "steps": steps}


def step_calls(wf: dict, s: dict) -> list[str]:
    v = f", value=“{wf['value']}”" if wf["action"] == "set_value" else ""
    if s["segment"]:
        return [f"create_segment_override(feature={wf['flag']}, environment={wf['env']}, segment={s['segment']}, enabled=true{v})"]
    earlier = [x["segment"] for x in wf["steps"] if x["segment"]]
    return [f"update_feature_state(feature={wf['flag']}, environment={wf['env']}, enabled=true{v})"] + \
           [f"delete_feature_segment(override for {sg})" for sg in earlier]


# ---------------- the health gate ----------------

async def gate(wf: dict, token: str) -> tuple[bool, str]:
    """Before each step: does Flagsmith Feature Health say this flag is unhealthy in this environment (last hour)?"""
    from . import obo
    with obo.grant(wf["executor"], "workflow", ["read"], ttl=60, reason=f"rollout #{wf.get('id')} health check"):
        h = await fs.health(token, wf["flag"], wf["env"])
    if not h:
        return True, "no health reports in Flagsmith for this flag yet"
    if h["status"] == "unhealthy" and time.time() - h["at"] < 3600:
        return False, f"Flagsmith Feature Health says unhealthy: {h['reason']}"
    return True, f"Flagsmith Feature Health: {h['status']} ({h['reason']})"


# ---------------- create / approve / run ----------------

async def handle(owner: str, token: str, perms: dict, text: str) -> None:
    low = text.lower()
    if owner in PENDING and low.strip() in ("continue", "stop"):
        await decide_paused(owner, PENDING.pop(owner), low.strip() == "continue")
        return
    m = re.search(r"\b(pause|resume|cancel|stop)\b\s+(?:workflow|rollout)\s*#?(\d+)", low)
    if m:
        set_status(owner, int(m.group(2)), {"pause": "paused", "resume": "running", "cancel": "cancelled", "stop": "cancelled"}[m.group(1)])
        say(owner, f"Workflow #{m.group(2)} {m.group(1)}d." if m.group(1) != "stop" else f"Workflow #{m.group(2)} stopped.")
        return
    if re.search(r"(status|show|list|my)\b.*\b(workflows?|rollouts?)\b", low):
        with conn() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM workflows WHERE owner=? ORDER BY id DESC LIMIT 5", (owner,))]
        say(owner, "No workflows yet." if not rows else "\n".join(
            f"#{r['id']} {r['flag']} in {r['env']}: {r['status']} · " + ", ".join(
                f"{s['segment'] or 'everyone'} {'✓' if s['status'] == 'done' else '…' if s['status'] == 'pending' else s['status']}"
                for s in json.loads(r["steps"])) for r in rows))
        return
    tz = scheduler.tz_of(owner)
    names = [f["name"] for f in await fs.flags(token, fs.prod())]
    wf = parse(text, names, tz)
    if not wf["flag"]:
        say(owner, "Which flag should I roll out?\n⟨options:" + "|".join(names) + "⟩")
        return
    bad = [s["segment"][1:] for s in wf["steps"] if s["segment"] and s["segment"].startswith("?")]
    if bad:
        say(owner, f"I only know these audiences: staff, beta testers, 10% of users, everyone. What should replace {', '.join(bad)}?")
        return
    spec_env = {"env": wf["env"], "segment": "x", "action": wf["action"]}
    ok = changes.allowed(perms, spec_env) and changes.allowed(perms, {**spec_env, "segment": None})
    for s in wf["steps"]:
        s["calls"] = step_calls(wf, s)
    spec = {"kind": "workflow", "flag": wf["flag"], "env": wf["env"], "action": "workflow", "segment": None,
            "wf": wf, "task": "workflow", "when": {"label": wf["steps"][0]["label"]},
            "calls": [c for s in wf["steps"] for c in s["calls"]]}
    cands = [] if ok else team.rank_approvers(wf["env"], wf["flag"], owner, store.directory(), people.presence(), store.pending_counts())
    what = f"set to “{wf['value']}”" if wf["action"] == "set_value" else "turn on"
    summary = f"Roll out {wf['flag']} ({what}) in {wf['env']}: " + " → ".join(s["segment"] or "everyone" for s in wf["steps"])
    cid = store.create_card(owner, spec, summary, {"audience": "step by step", "reach": "", "journey": None, "now": "", "after": "",
                                                   "existing_overrides": [], "notes": [], "source": "Flagsmith MCP + Harbor (health gate)"},
                            "self" if ok else "approval", cands, reason=text)
    lead = "Here's the plan. Approve it once and I'll run every step on time, checking health before each one."
    if not ok:
        top = cands[0] if cands else None
        lead = ("Here's the plan. You can't change " + wf["env"] + " yourself, so it needs approval"
                + (f"; I suggest {top['name']} ({', '.join(top['why'])})" if top else "") + ". Once approved, the steps run as them.")
    say(owner, lead, card=cid)


def start(card: dict, executor: str) -> int:
    wf = card["spec"]["wf"]
    with conn() as c:
        cur = c.execute("INSERT INTO workflows(owner, executor, flag, env, action, value, steps, status, card, created, text) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (card["owner"], executor, wf["flag"], wf["env"], wf["action"], wf["value"], json.dumps(wf["steps"]), "running",
                         card["id"], time.time(), card["reason"]))
        return cur.lastrowid


def set_status(owner: str, wid: int, status: str):
    with conn() as c:
        c.execute("UPDATE workflows SET status=? WHERE id=? AND owner=?", (status, wid, owner))


async def decide_paused(owner: str, wid: int, go_on: bool):
    with conn() as c:
        r = c.execute("SELECT * FROM workflows WHERE id=? AND owner=?", (wid, owner)).fetchone()
        if not r:
            return
        steps = json.loads(r["steps"])
        if go_on:
            for s in steps:
                if s["status"] == "gate_failed":
                    s["status"], s["override"] = "pending", True
            c.execute("UPDATE workflows SET status='running', steps=? WHERE id=?", (json.dumps(steps), wid))
    say(owner, f"Continuing workflow #{wid}." if go_on else f"Stopped workflow #{wid}. Steps already done stay as they are.")
    if not go_on:
        set_status(owner, wid, "cancelled")


async def run_step(wf: dict, s: dict, token: str) -> str:
    base = {"env": wf["env"], "flag": wf["flag"], "action": wf["action"], "value": wf["value"]}
    if s["segment"]:
        return await changes.execute(token, base | {"segment": s["segment"]})
    out = await changes.execute(token, base | {"segment": None})
    for st in wf["steps"]:
        if st["segment"] and st["status"] == "done":
            await changes.execute(token, {"env": wf["env"], "flag": wf["flag"], "action": "remove_override", "value": None, "segment": st["segment"]})
    return out + " (step overrides removed)"


async def loop(get_auth, every: float = 5):
    while True:
        try:
            with conn() as c:
                rows = [dict(r) for r in c.execute("SELECT * FROM workflows WHERE status='running'")]
            for r in rows:
                steps = json.loads(r["steps"])
                s = next((x for x in steps if x["status"] == "pending"), None)
                if not s:
                    with conn() as c:
                        c.execute("UPDATE workflows SET status='done' WHERE id=?", (r["id"],))
                    say(r["owner"], f"🧭 Workflow #{r['id']} finished: {r['flag']} is live for everyone in {r['env']}.")
                    continue
                if s["at"] > time.time():
                    continue
                auth = get_auth(r["executor"])
                fs.use_workspace((auth or {}).get("ws"))   # run in that person's project
                if not auth:
                    continue
                wf = {**r, "steps": steps}
                if s["i"] > 0 and not s.get("override"):
                    ok, why = await gate(wf, auth["token"])
                    s["gate"] = why
                    if not ok:
                        s["status"] = "gate_failed"
                        with conn() as c:
                            c.execute("UPDATE workflows SET status='paused', steps=? WHERE id=?", (json.dumps(steps), r["id"]))
                        PENDING[r["owner"]] = r["id"]
                        say(r["owner"], f"🧭 Workflow #{r['id']} paused before “{s['segment'] or 'everyone'}”: {why}. Continue anyway, or stop here?"
                                        "\n⟨options:Continue|Stop⟩")
                        continue
                try:
                    from . import obo
                    with gateway.acting_as("workflow"), obo.grant(r["executor"], "workflow", ["read", f"write:{r['env']}"], ttl=300,
                                                                  card=r["card"], for_whom=r["owner"] if r["executor"] != r["owner"] else None,
                                                                  reason=f"rollout #{r['id']} step"):
                        await run_step(wf, s, auth["token"])
                    s["status"], s["done_at"] = "done", time.time()
                    msg = f"🧭 Workflow #{r['id']}, step {s['i'] + 1}/{len(steps)}: {r['flag']} on for {s['segment'] or 'everyone'} in {r['env']}." \
                          + (f" Health: {s['gate']}." if s.get("gate") else "")
                except Exception as e:
                    s["status"] = "failed"
                    msg = f"🧭 Workflow #{r['id']} step {s['i'] + 1} failed: {str(e)[:150]}. Paused."
                with conn() as c:
                    c.execute("UPDATE workflows SET steps=?, status=? WHERE id=?",
                              (json.dumps(steps), "paused" if s["status"] == "failed" else "running", r["id"]))
                say(r["owner"], msg)
                if r["executor"] != r["owner"]:
                    store.add_message(r["executor"], "self", "assistant", f"{msg} (ran with your access for {team.first(r['owner'])})")
        except Exception as e:
            print("workflow error:", e, flush=True)
        await asyncio.sleep(every)
