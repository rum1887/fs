"""Each person's assistant: a local Ollama model with tools, plus a rule-based fallback.

The model only *proposes* changes (propose_change creates a card). Nothing changes in Flagsmith
until a person presses Apply (their own change) or Approve (someone else's request).
"""
from __future__ import annotations

import json
import os
import re

import httpx

from . import people
from . import changes, scheduler, scheduler_agent, store, team
from . import flagsmith as fs

from . import llm  # noqa: E402
from .config import CONTEXT, LLM, MEMORY  # noqa: E402

MODEL = llm.label()   # shown in the UI; the provider and model come from config.toml / LLM_* variables
MAX_STEPS = 4


def _fn(name, desc, props=None, required=None):
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": {
        "type": "object", "properties": props or {}, "required": required or []}}}


ENV = {"type": "string", "description": "an environment name in this project"}
TOOLS = [
    _fn("list_flags", "List flags in an environment with whether each is on and its value.", {"environment": ENV}, ["environment"]),
    _fn("get_flag", "Details of one flag in an environment, including segment overrides.",
        {"flag": {"type": "string"}, "environment": ENV}, ["flag", "environment"]),
    _fn("list_segments", "List segments (audiences) and their rules."),
    _fn("my_permissions", "What the user is allowed to do in each environment, according to Flagsmith."),
    _fn("propose_change", "Prepare a flag change for the user to confirm. Never claim it is done: the user must apply or send it.",
        {"flag": {"type": "string"}, "environment": ENV,
         "action": {"type": "string", "enum": ["turn_on", "turn_off", "set_value", "remove_override"]},
         "value": {"type": "string", "description": "new value, only for set_value"},
         "segment": {"type": "string", "description": "optional audience, e.g. 'beta testers', 'staff', '10% of users'"},
         "reason": {"type": "string", "description": "why, in the user's words"}}, ["flag", "environment", "action"]),
    _fn("who_is_on_call", "Which SRE is on call right now."),
    _fn("who_can_approve", "Rank the people who can make a change in an environment (on call, active, expertise).",
        {"environment": ENV, "flag": {"type": "string"}}, ["environment"]),
    _fn("my_requests", "Status of the user's recent change requests."),
    _fn("schedule_task", "Schedule a recurring or one-off task: 'stale_flags' (find stale flags, report, prepare archive cards), "
        "'digest' (summary of changes and pending requests) or 'flag_change' (make a flag change at a time).",
        {"task": {"type": "string", "enum": ["stale_flags", "digest", "flag_change"]},
         "repeat": {"type": "string", "enum": ["daily", "weekdays", "weekly", "once"]},
         "time": {"type": "string", "description": "time of day in the user's time zone, e.g. 09:00 or 6pm"},
         "day": {"type": "string", "description": "for weekly: mon..sun"}, "date": {"type": "string", "description": "for once: YYYY-MM-DD"},
         "flag": {"type": "string"}, "environment": ENV,
         "action": {"type": "string", "enum": ["turn_on", "turn_off", "set_value", "remove_override", "archive"]},
         "value": {"type": "string"}, "segment": {"type": "string"}}, ["task", "repeat", "time"]),
    _fn("list_schedules", "List the user's scheduled tasks with their next run and last result."),
    _fn("cancel_schedule", "Delete a scheduled task by its id.", {"id": {"type": "integer"}}, ["id"]),
    _fn("run_schedule_now", "Run a scheduled task immediately (by id), or run a task type once right now.",
        {"id": {"type": "integer"}, "task": {"type": "string", "enum": ["stale_flags", "digest"]}}),
    _fn("remember", "Save a note for later. scope 'team' is shared with everyone's assistant, 'personal' is private.",
        {"note": {"type": "string"}, "scope": {"type": "string", "enum": ["personal", "team"]}}, ["note"]),
]


CHANGE_TOOLS = {"list_flags", "get_flag", "list_segments", "my_permissions", "propose_change", "who_can_approve"}


async def respond_change(me: str, token: str, perms: dict, text: str) -> None:
    """The Change agent: clear commands instantly, otherwise the local model with only the change tools."""
    t = text.strip().rstrip(".!?")
    for rx, kind in PATTERNS:
        if kind in ("toggle", "set") and rx.search(t):
            await fallback(me, token, perms, text)
            return
    names = [f["name"] for f in await fs.flags(token, fs.prod())]
    # fast path 0: "show one_page to 20% in dev", "roll out new_checkout one_page to 30% of users in prod" on a multivariate flag
    low = t.lower()
    pm = re.search(r"(\d{1,3}(?:\.\d+)?)\s*%", low)
    mv_hits = [n for n in names if n in low]
    if pm and len(mv_hits) == 1:
        env0 = fs.env_from_text(low)
        sp = await fs.split(token, env0 or fs.dev(), mv_hits[0])
        if sp["options"]:
            if not env0:
                mine = [e for e in fs.ENVS if perms.get(e, {}).get("admin") or "UPDATE_FEATURE_STATE" in perms.get(e, {}).get("permissions", [])]
                env0 = mine[0] if len(mine) == 1 else None
            if not env0:
                store.add_message(me, "self", "assistant", f"In which environment?\n⟨options:" + "|".join(f"{t} in {e}" for e in fs.ENVS) + "⟩")
                return
            val = next((o["string_value"] for o in sp["options"].values() if (o.get("string_value") or "").lower() in low), None)
            r = await propose(me, token, perms, {"flag": mv_hits[0], "environment": env0, "action": "set_split", "value": val, "percent": pm.group(1)})
            store.add_message(me, "self", "assistant", r.get("say") or r.get("error") or "")
            return
    # fast path 1: "turn dark_mode on", "enable new_checkout for staff", "switch it off in prod" -> no model needed
    low = t.lower()
    act = ("turn_on" if re.search(r"\b(turn|switch|flip|put)\b.*\bon\b|\benable\b|\bon\b.*\bplease\b|\blaunch\b", low)
           else "turn_off" if re.search(r"\b(turn|switch|flip|put)\b.*\boff\b|\bdisable\b|\bkill\b", low) else None)
    hits = [n for n in names if n in low]
    if act and len(hits) == 1 and not re.search(r"\b(at|tomorrow|tonight|every|next|in \d)\b", low):
        env = fs.env_from_text(low)
        if not env:   # not said: the environment you can change yourself; if both or neither, ask
            mine = [e for e in fs.ENVS if perms.get(e, {}).get("admin") or "UPDATE_FEATURE_STATE" in perms.get(e, {}).get("permissions", [])]
            if len(mine) != 1:
                store.add_message(me, "self", "assistant", f"In which environment should I {act.replace('_', ' ')} {hits[0]}?\n⟨options:"
                                  + "|".join(f"{act.replace('_', ' ')} {hits[0]} in {e}" for e in fs.ENVS) + "⟩")
                return
            env = mine[0]
        seg = re.search(r"\bfor (?:the )?([a-z0-9% ]+?)(?: in \w+)?$", low)
        r = await propose(me, token, perms, {"flag": hits[0], "environment": env, "action": act,
                                             "segment": seg.group(1).strip() if seg and seg.group(1).strip() not in ("everyone", "all", "me") else None,
                                             "reason": ""})
        store.add_message(me, "self", "assistant", r.get("say") or r.get("error") or "")
        return
    # fast path 2: one structured extraction (1-2s), same as the Scheduler agent uses
    segs = [x["name"] for x in await fs.segments(token)]
    intent = await scheduler_agent.model_intent(text, names, segs)
    if intent and intent.get("task") == "flag_change":
        cands = scheduler_agent.resolve_flag(intent.get("flag"), text, names)
        if len(cands) == 1 and intent.get("action") and (intent.get("environment") or intent["action"] == "archive"):
            r = await propose(me, token, perms, intent | {"flag": cands[0]})
            store.add_message(me, "self", "assistant", r.get("say") or r.get("error") or "")
            return
        if len(cands) > 1:
            store.add_message(me, "self", "assistant", "Which flag do you mean?\n⟨options:" + "|".join(cands) + "⟩")
            return
    # last resort: the model with the change tools only
    await model_loop(me, token, perms, [x for x in TOOLS if x["function"]["name"] in CHANGE_TOOLS])


def system_prompt(me: str, perms: dict) -> str:
    p = team.PEOPLE.get(me, {"name": team.name(me), "role": ""})
    can = [e for e in fs.ENVS if changes.allowed(perms, {"env": e, "segment": None})]
    notes = store.memories(me)
    mem = "\n".join(f"- ({m['scope']}) {m['text']}" for m in notes[-MEMORY['notes_in_change_prompt']:]) or "- (none yet)"
    return f"""You are the personal Flagsmith assistant of {p['name']} ({p['role']}).
Project "shipyard" has environments Development and Production. The store "Harbor" reads these flags.
{first(me)} can change flags in: {', '.join(can) or 'nowhere'}. Flagsmith enforces this; you cannot go around it.
Time zone: {p['timezone']}. You can schedule tasks (schedule_task) such as a daily stale-flag check or digest.
Rules:
- Use tools to look things up. For any change call propose_change; it makes a card the user confirms.
- If the user lacks permission, propose_change still works: the card offers to send it to the right SRE.
- Never say a change is done. Be brief and concrete: one or two sentences.
- When useful, mention who is affected and what it touches. Do not invent numbers.
Notes you remember:
{mem}"""


def first(k):
    return team.first(k)


# ---------------- tools ----------------

async def run_tool(me: str, token: str, perms: dict, name: str, args: dict) -> dict:
    if name == "list_flags":
        env = fs.env_alias(str(args.get("environment", ""))) or fs.prod()
        return {"environment": env, "flags": [{k: f[k] for k in ("name", "enabled", "value", "overrides")} for f in await fs.flags(token, env)]}
    if name == "get_flag":
        env = fs.env_alias(str(args.get("environment", ""))) or fs.prod()
        f = await fs.flag(token, env, changes._s(args.get("flag")) or "")
        return {k: f[k] for k in ("name", "description", "enabled", "value", "segment_overrides")} | {"environment": env}
    if name == "list_segments":
        return {"segments": [{"name": s["name"], "rule": fs.describe_segment(s)} for s in await fs.segments(token)]}
    if name == "my_permissions":
        return {env: ("admin" if perms[env].get("admin") else ", ".join(perms[env].get("permissions", [])) or "none")
                for env in fs.ENVS}
    if name == "who_is_on_call":
        return {"on_call_now": [team.name(k) for k in team.on_call_now()]}
    if name == "who_can_approve":
        env = fs.env_alias(str(args.get("environment", ""))) or fs.prod()
        r = team.rank_approvers(env, changes._s(args.get("flag")) or "", me, store.directory(), people.presence(), store.pending_counts())
        return {"environment": env, "ranked": [{"name": x["name"], "why": ", ".join(x["why"])} for x in r[:4]]}
    if name == "my_requests":
        mine, _ = store.cards_for(me)
        return {"requests": [{"id": c["id"], "change": c["summary"], "status": c["status"],
                              "approver": team.name(c["approver"]) if c["approver"] else None} for c in mine[:8]]}
    if name == "remember":
        scope = "team" if args.get("scope") == "team" else "personal"
        store.remember(me, changes._s(args.get("note")) or "", scope)
        return {"saved": True, "scope": scope}
    if name == "propose_change":
        return await propose(me, token, perms, args)
    if name == "schedule_task":
        await scheduler_agent.handle(me, token, perms, " ".join(str(v) for v in args.values() if v), via_assistant=True)
        return {"ok": True, "say": ""}
    if name == "list_schedules":
        return {"schedules": [{"id": x["id"], "what": x["describe"], "enabled": bool(x["enabled"]),
                               "last": x["last_summary"]["summary"] if x["last_summary"] else None} for x in scheduler.list_for(me)]}
    if name == "cancel_schedule":
        scheduler.delete(me, int(args.get("id")))
        return {"deleted": True, "say": f"Deleted schedule #{int(args.get('id'))}."}
    if name == "run_schedule_now":
        return await run_now(me, token, perms, args)
    return {"error": f"unknown tool {name}"}


async def propose(me: str, token: str, perms: dict, args: dict, chat: str = "self") -> dict:
    try:
        spec = await changes.normalize(token, args)
    except changes.InvalidChange as e:
        return {"error": str(e)}
    notes = [m["text"] for m in store.memories(me)]
    imp = await changes.impact(token, spec, notes)
    ok = changes.allowed(perms, spec)
    cands = [] if ok else team.rank_approvers(spec["env"], spec["flag"], me, store.directory(), people.presence(), store.pending_counts(),
                                              changes.required_permission(spec))
    cid = store.create_card(me, spec, changes.summary(spec), imp, "self" if ok else "approval", cands,
                            reason=changes._s(args.get("reason")) or "")
    store.add_message(me, chat, "card", "", card=cid)
    if ok:
        return {"card": cid, "status": "waiting for the user to press Apply", "say": "Here it is. Press Apply when you're ready."}
    top = cands[0] if cands else None
    return {"card": cid, "status": "user lacks permission; card offers to send it for approval",
            "suggested_approver": top and f"{top['name']} ({', '.join(top['why'])})",
            "say": (f"You can't make this change yourself. I suggest asking {top['name'].split()[0]} ({', '.join(top['why'])})."
                    if top else "You can't make this change yourself, and I found nobody who can.")}


# ---------------- the model ----------------

def history(me: str, n: int = 0) -> list[dict]:
    n = n or CONTEXT["model_history_messages"]
    out = []
    for m in store.messages(me, "self")[-n:]:
        if m["role"] == "user":
            out.append({"role": "user", "content": m["content"]})
        elif m["role"] == "assistant" and m["content"]:
            out.append({"role": "assistant", "content": m["content"]})
        elif m["card"]:
            c = store.card(m["card"])
            if c:
                out.append({"role": "assistant", "content": f"[card #{c['id']}: {c['summary']} — {c['status']}]"})
    return out


async def respond(me: str, token: str, perms: dict, text: str) -> None:
    """Answer one user message in the 'self' chat. Writes replies and cards to the store.
    Clear commands are handled instantly by rules; anything else goes to the local model."""
    if scheduler_agent.is_scheduling(text, scheduler.tz_of(me)) or re.search(r"(what'?s|what is|show|list|my)\b.*\bschedul", text.lower()):
        await scheduler_agent.handle(me, token, perms, text, via_assistant=True)
        return
    if await fallback(me, token, perms, text, quiet_miss=True):
        return
    await model_loop(me, token, perms, TOOLS)


async def model_loop(me: str, token: str, perms: dict, tools: list) -> None:
    allowed = {x["function"]["name"] for x in tools}
    msgs = [{"role": "system", "content": system_prompt(me, perms)}] + history(me)
    try:
        for _ in range(MAX_STEPS):
            m = await llm.chat(msgs, tools or TOOLS)
            calls = m["tool_calls"]
            if not calls:
                reply = re.sub(r"<think>.*?</think>", "", m["content"] or "", flags=re.S).strip()
                # small models sometimes narrate their own reasoning ("Okay, let's see. The user wants...")
                if re.match(r"(okay|ok|alright|hmm|let me|let's see|so,? the user)\b", reply, re.I) or re.search(r"\bthe user\b", reply, re.I):
                    reply = ""
                if reply:
                    store.add_message(me, "self", "assistant", reply)
                return
            msgs.append(m["message"])
            for call in calls:
                name, args = call["name"], call["arguments"] or {}
                try:
                    result = await run_tool(me, token, perms, name, args) if name in allowed else \
                        {"error": f"{name} isn't available to this agent"}
                except fs.FlagsmithError as e:
                    result = {"error": str(e)[:300]}
                msgs.append({"role": "tool", "content": json.dumps(result, default=str)[:4000], "tool_call_id": call["id"], "name": name})
                if name in ("propose_change", "schedule_task") and isinstance(result, dict) and "error" not in result:
                    done = result.get("say")
                    if done:
                        store.add_message(me, "self", "assistant", done)
                    return
        store.add_message(me, "self", "assistant", "I've prepared what I could above.")
    except (llm.LLMError, httpx.HTTPError, KeyError) as e:
        store.add_message(me, "self", "assistant", f"(The model is unavailable: {str(e)[:80]}.) "
                          "Try a direct command like “turn on dark_mode in Production for beta testers”.")


# ---------------- scheduling ----------------

async def schedule(me: str, token: str, perms: dict, args: dict) -> dict:
    task = changes._s(args.get("task")) or ""
    at = scheduler.parse_time(changes._s(args.get("time")) or "")
    if not at:
        return {"error": "What time? For example 9am or 18:30."}
    repeat = (changes._s(args.get("repeat")) or "daily").lower()
    params = {}
    if task == "flag_change":
        try:
            params = await changes.normalize(token, args)
        except changes.InvalidChange as e:
            return {"error": str(e)}
        if not changes.allowed(perms, params):
            return {"error": "You can't make that change yourself, so I can't schedule it to run as you. "
                             "Ask me to send it as a request instead."}
    try:
        s = scheduler.create(me, task, repeat, at, params, (changes._s(args.get("day")) or "")[:3].lower() or None,
                             changes._s(args.get("date")))
    except ValueError as e:
        return {"error": str(e)}
    when = time_until(s["next_run"])
    extra = (" Each run posts a summary here and prepares archive cards for stale flags. Nothing is archived without your approval."
             if task == "stale_flags" else "")
    return {"schedule": s["id"], "say": f"Scheduled #{s['id']}: {scheduler.describe(s)}. Next run {when}.{extra} "
                                        f"Say “run it now” to see a report straight away."}


def time_until(ts: float) -> str:
    d = ts - __import__("time").time()
    if d < 3600:
        return f"in {max(1, round(d / 60))} min"
    if d < 86400:
        return f"in {d / 3600:.0f}h"
    return f"in {d / 86400:.1f} days"


async def run_now(me: str, token: str, perms: dict, args: dict) -> dict:
    sid = args.get("id")
    if sid:
        s = scheduler.get(int(sid))
        if not s or s["owner"] != me:
            return {"error": "No such schedule."}
    else:
        task = changes._s(args.get("task")) or "stale_flags"
        s = {"id": 0, "owner": me, "task": task, "params": {}}
    summary = await scheduler.run_one(s, lambda _o: {"token": token, "perms": perms}, propose)
    return {"ran": True, "result": summary}


DAY_WORDS = {"monday": "mon", "tuesday": "tue", "wednesday": "wed", "thursday": "thu", "friday": "fri", "saturday": "sat", "sunday": "sun"}
REPEAT_RX = r"(every\s*day|daily|each day|every morning|every weekday|weekdays|on weekdays|every (?:monday|tuesday|wednesday|thursday|friday|saturday|sunday))"
TIME_RX = r"(?:at\s*)?(\d{1,2}(?::\d{2})?\s*(?:am|pm|a\.m\.|p\.m\.)?)"


def _repeat(word: str) -> tuple[str, str | None]:
    w = word.lower()
    if "weekday" in w:
        return "weekdays", None
    for full, short in DAY_WORDS.items():
        if full in w:
            return "weekly", short
    return "daily", None


async def scheduling_rules(me: str, token: str, perms: dict, t: str) -> bool:
    low = t.lower()
    stale = re.search(r"stale|unused|old flags|clean ?up (?:the )?flags", low)
    digest = re.search(r"digest|summary|summarise|summarize|what changed", low)
    rep = re.search(REPEAT_RX, low)
    tm = re.search(TIME_RX, low) if rep else None
    if rep and tm and (stale or digest):
        repeat, day = _repeat(rep.group(1))
        r = await schedule(me, token, perms, {"task": "stale_flags" if stale else "digest", "repeat": repeat,
                                              "time": tm.group(1), "day": day})
        store.add_message(me, "self", "assistant", r.get("say") or r["error"])
        return True
    if re.search(r"(what'?s|what is|show|list|my)\s.*(scheduled|schedules)|^schedules$", low):
        items = scheduler.list_for(me)
        store.add_message(me, "self", "assistant", "Nothing scheduled yet. Try “every day at 9am clean up stale flags”." if not items else
                          "Scheduled:\n" + "\n".join(f"#{x['id']} {x['describe']}{'' if x['enabled'] else ' (paused)'}"
                                                      + (f" · last run: {x['last_summary']['summary']}" if x["last_summary"] else "")
                                                      for x in items))
        return True
    if re.search(r"(run|check|do)\b.*\bnow\b|now\b.*(check|run)", low) and (stale or digest or "it" in low.split()):
        task = "digest" if digest else "stale_flags"
        if not (stale or digest):  # "run it now": the most recent schedule
            items = scheduler.list_for(me)
            task = items[-1]["task"] if items else "stale_flags"
        await run_now(me, token, perms, {"task": task})
        return True
    m = re.search(r"(?:cancel|delete|remove|stop)\s+schedule\s*#?(\d+)", low)
    if m:
        try:
            scheduler.delete(me, int(m.group(1)))
            store.add_message(me, "self", "assistant", f"Deleted schedule #{m.group(1)}.")
        except ValueError as e:
            store.add_message(me, "self", "assistant", str(e))
        return True
    return False


# ---------------- rule-based fallback ----------------

FLAG_RE = r"([a-z_ ]+?)"
PATTERNS = [
    (re.compile(rf"turn (on|off) {FLAG_RE} (?:in|on) (prod(?:uction)?|dev(?:elopment)?)(?: for (.+))?$", re.I), "toggle"),
    (re.compile(rf"set {FLAG_RE} to [\"“']?(.+?)[\"”']? (?:in|on) (prod(?:uction)?|dev(?:elopment)?)(?: for (.+))?$", re.I), "set"),
    (re.compile(r"(?:show|list) (?:the )?flags(?: (?:in|on) (prod(?:uction)?|dev(?:elopment)?))?", re.I), "list"),
    (re.compile(r"who.*on.?call", re.I), "oncall"),
    (re.compile(r"(?:what can i do|my permissions|permissions)", re.I), "perms"),
    (re.compile(r"remember (?:for the team )?(?:that )?(.+)", re.I), "remember"),
]


async def fallback(me: str, token: str, perms: dict, text: str, note: str = "", quiet_miss: bool = False) -> bool:
    t = text.strip().rstrip(".!?")
    if re.search(r"(run|check|do)\b.*\bnow\b", t.lower()) and re.search(r"stale|digest|lifecycle|it\b", t.lower()):
        await scheduler_agent.handle(me, token, perms, t.replace("now", ""), via_assistant=True)
        return True
    for rx, kind in PATTERNS:
        m = rx.search(t)
        if not m:
            continue
        if kind == "toggle":
            r = await propose(me, token, perms, {"action": "turn_" + m.group(1).lower(), "flag": m.group(2),
                                                 "environment": m.group(3), "segment": m.group(4)})
        elif kind == "set":
            r = await propose(me, token, perms, {"action": "set_value", "flag": m.group(1), "value": m.group(2),
                                                 "environment": m.group(3), "segment": m.group(4)})
        elif kind == "list":
            r = await run_tool(me, token, perms, "list_flags", {"environment": fs.env_alias(m.group(1)) or fs.prod()})
            store.add_message(me, "self", "assistant", f"{r['environment']}: " + "; ".join(
                f"{f['name']} {'on' if f['enabled'] else 'off'}" + (f" ({f['value']})" if f["value"] else "") for f in r["flags"]))
            return True
        elif kind == "oncall":
            store.add_message(me, "self", "assistant", "On call now: " + (", ".join((await run_tool(me, token, perms, "who_is_on_call", {}))["on_call_now"]) or "nobody"))
            return True
        elif kind == "perms":
            r = await run_tool(me, token, perms, "my_permissions", {})
            store.add_message(me, "self", "assistant", " · ".join(f"{k}: {v}" for k, v in r.items()))
            return True
        else:
            store.remember(me, m.group(1), "team" if "team" in t.lower() else "personal")
            store.add_message(me, "self", "assistant", "Noted.")
            return
        if "error" in r:
            store.add_message(me, "self", "assistant", r["error"])
        elif r.get("say"):
            store.add_message(me, "self", "assistant", r["say"])
        return True
    if quiet_miss:
        return False
    store.add_message(me, "self", "assistant", (note + " " if note else "") +
                      "Try: “turn on dark_mode in Production for beta testers”, “set free_shipping_banner to Free returns in Development”, "
                      "“show flags in Production”, “who is on call?”, “every day at 9am clean up stale flags”")
    return True
