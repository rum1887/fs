"""The Scheduler agent: turns plain text from any user into a scheduled plan of Flagsmith API calls.

    text ──► when  (recurrence rules + dateparser, in the user's time zone)
         ──► what  (rules first; the local Ollama model with a strict JSON schema for anything else)
         ──► plan  (the exact Flagsmith MCP tools it will call, resolved against live Flagsmith data)
         ──► card  (approve it yourself, or send it to someone who has the Flagsmith rights)
         ──► run   (at the time, with the approver's own Flagsmith access; results posted back)

Every user has a "Scheduler agent" chat; their own assistant also hands scheduling requests to it.
"""
from __future__ import annotations

import datetime as dt
import json
import re

import dateparser
import httpx
from dateparser.search import search_dates

from . import people
from . import changes, scheduler, store, team
from . import flagsmith as fs

CHAT = "self"   # one conversation: results land in your agent chat
OLLAMA_SCHEMA = {
    "type": "object",
    "properties": {
        "task": {"type": "string", "enum": ["flag_change", "stale_flags", "digest", "lifecycle_report", "flag_report", "none"]},
        "flag": {"type": "string"}, "environment": {"type": "string", "description": "an environment name, or empty"},
        "action": {"type": "string", "enum": ["turn_on", "turn_off", "set_value", "remove_override", "archive", ""]},
        "value": {"type": "string"}, "segment": {"type": "string"},
    },
    "required": ["task"],
}
TASK_LABEL = {"flag_change": "Flag change", "stale_flags": "Stale-flag check", "digest": "Digest",
              "lifecycle_report": "Lifecycle report", "flag_report": "Flag status report", "flagsmith_report": "Summary"}
READ_TASKS = {"stale_flags", "digest", "lifecycle_report", "flag_report", "flagsmith_report"}

REPEAT_RX = re.compile(r"\b(every\s*day|daily|each day|every morning|every evening|every weekday|weekdays|on weekdays|"
                       r"every (?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|"
                       r"(?:on )?(?:mondays|tuesdays|wednesdays|thursdays|fridays|saturdays|sundays))\b", re.I)
DAYS = {"monday": "mon", "tuesday": "tue", "wednesday": "wed", "thursday": "thu", "friday": "fri", "saturday": "sat", "sunday": "sun"}


def say(owner: str, text: str, card: int | None = None):
    store.add_message(owner, CHAT, "assistant", text, card=card)


# ---------------- when ----------------

def parse_when(text: str, tz) -> dict | None:
    """{'repeat': daily|weekdays|weekly|once, 'time': 'HH:MM', 'day', 'date', 'label'} or None."""
    low = text.lower()
    rep = REPEAT_RX.search(low)
    if rep:
        w = rep.group(1)
        repeat, day = ("weekdays", None) if "weekday" in w else ("daily", None)
        for full, short in DAYS.items():
            if full in w:
                repeat, day = "weekly", short
        at = scheduler.parse_time(re.sub(r"\d+\s*%", "", low[rep.end():]) or "") or scheduler.parse_time(re.sub(r"\d+\s*%", "", low[:rep.start()]) or "")
        if not at:
            at = "09:00" if "morning" in w else "18:00" if "evening" in w else None
        if not at:
            return None
        label = {"daily": "every day", "weekdays": "every weekday", "weekly": f"every {(day or '').title()}"}[repeat]
        return {"repeat": repeat, "time": at, "day": day, "date": None, "label": f"{label} at {at}"}
    clean = re.sub(r"\b\w*_\w*\b", " ", low)             # flag names like holiday_banner_2025 aren't dates
    clean = re.sub(r"\d+\s*%", " ", clean)                  # "10%" isn't a time
    base = dt.datetime.now(tz)
    m = re.search(r"\bin (\d+)\s*(min(?:ute)?s?|hours?|hrs?|days?)\b", clean)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = dt.timedelta(minutes=n) if unit.startswith("min") else dt.timedelta(hours=n) if unit.startswith("h") else dt.timedelta(days=n)
        t = (base + delta).replace(second=0, microsecond=0)
        return {"repeat": "once", "time": t.strftime("%H:%M"), "day": None, "date": t.date().isoformat(), "label": t.strftime("%a %d %b at %H:%M")}
    # time of day
    at = None
    tm = re.search(r"\b(?:at|around|by|@)?\s*(\d{1,2}(?::\d{2})?\s*(?:am|pm|a\.m\.|p\.m\.))", clean) or \
         re.search(r"\b(?:at|around|by|@)\s*(\d{1,2}(?::\d{2})?)\b", clean) or re.search(r"\b(\d{1,2}:\d{2})\b", clean)
    if tm:
        at = scheduler.parse_time(tm.group(1))
        if at and "tonight" in clean and int(at[:2]) < 12 and not re.search(r"am|a\.m", tm.group(1)):
            at = f"{int(at[:2]) + 12:02d}{at[2:]}"
    else:
        for word, hm in (("noon", "12:00"), ("midnight", "00:00"), ("lunch", "12:30"), ("morning", "09:00"),
                         ("afternoon", "15:00"), ("evening", "18:00"), ("tonight", "21:00"), ("end of day", "18:00"), ("eod", "18:00")):
            if re.search(rf"\b{word}\b", clean):
                at = hm
                break
    # day
    day = None
    if re.search(r"\btomorrow\b", clean):
        day = base.date() + dt.timedelta(days=1)
    elif re.search(r"\b(today|tonight)\b", clean):
        day = base.date()
    else:
        for full in DAYS:
            dm = re.search(rf"\b(next\s+)?{full}\b", clean)
            if dm:
                ahead = (list(DAYS).index(full) - base.weekday()) % 7 or 7
                day = base.date() + dt.timedelta(days=ahead)
                break
        if not day:
            md = re.search(r"\b((?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?|"
                           r"\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*|\d{4}-\d{2}-\d{2})\b", clean)
            if md:
                d = dateparser.parse(md.group(1), settings={"PREFER_DATES_FROM": "future", "RELATIVE_BASE": base.replace(tzinfo=None)})
                day = d.date() if d else None
    if not at:
        return None                      # a day without a time: ask instead of guessing
    h, mi = map(int, at.split(":"))
    if not day:
        day = base.date()
    t = dt.datetime.combine(day, dt.time(h, mi), tz)
    if t <= base:
        if any(w in clean for w in ("today", "tonight")) or day != base.date():
            return {"repeat": "past", "time": at, "day": None, "date": day.isoformat(), "label": t.strftime("%a %d %b at %H:%M")}
        t += dt.timedelta(days=1)
    return {"repeat": "once", "time": t.strftime("%H:%M"), "day": None, "date": t.date().isoformat(),
            "label": t.strftime("%a %d %b at %H:%M")}


# ---------------- what ----------------

CHANGE_RX = [
    (re.compile(r"\b(?:turn|switch|toggle)\s+(on|off)\s+(?:the\s+)?([a-z_ ]+?)\s+(?:flag\s+)?(?:in|on)\s+(prod(?:uction)?|dev(?:elopment)?)\b(?:\s+for\s+(?:the\s+|our\s+)?([a-z0-9% ]+?))?(?=\s+(?:at|on|in|every|tomorrow|tonight|next|daily)\b|$)", re.I), "toggle"),
    (re.compile(r"\b(?:turn|switch)\s+(?:the\s+)?([a-z_ ]+?)\s+(on|off)\s+(?:in|on)\s+(prod(?:uction)?|dev(?:elopment)?)\b(?:\s+for\s+(?:the\s+|our\s+)?([a-z0-9% ]+?))?(?=\s+(?:at|on|in|every|tomorrow|tonight|next|daily)\b|$)", re.I), "toggle2"),
    (re.compile(r"\bset\s+(?:the\s+)?([a-z_ ]+?)\s+to\s+[\"“']?(.+?)[\"”']?\s+(?:in|on)\s+(prod(?:uction)?|dev(?:elopment)?)\b(?:\s+for\s+(?:the\s+)?([a-z0-9% ]+?))?(?=\s+(?:at|on|in|every|tomorrow|tonight|next|daily)\b|$)", re.I), "set"),
    (re.compile(r"\barchive\s+(?:the\s+)?([a-z_0-9 ]+?)(?:\s+flag)?(?=\s+(?:at|on|in|every|tomorrow|tonight|next|daily)\b|$)", re.I), "archive"),
]


def rules_intent(text: str) -> dict | None:
    t = re.sub(r"\s+", " ", text.strip().rstrip(".!?"))
    low = t.lower()
    if re.search(r"stale|unused|old flags|clean ?up (?:the )?flags", low):
        return {"task": "stale_flags"}
    if re.search(r"digest|summary|summari[sz]e|what changed", low):
        return {"task": "digest"}
    if re.search(r"lifecycle", low):
        return {"task": "lifecycle_report"}
    if re.search(r"(?:status|state|report|list|show).*\bflags?\b|\bflags?\b.*(?:status|report)", low):
        env = fs.env_from_text(low) or fs.prod()
        return {"task": "flag_report", "environment": env}
    for rx, kind in CHANGE_RX:
        m = rx.search(t)
        if not m:
            continue
        if kind == "toggle":
            return {"task": "flag_change", "action": "turn_" + m.group(1).lower(), "flag": m.group(2), "environment": m.group(3), "segment": m.group(4)}
        if kind == "toggle2":
            return {"task": "flag_change", "action": "turn_" + m.group(2).lower(), "flag": m.group(1), "environment": m.group(3), "segment": m.group(4)}
        if kind == "set":
            return {"task": "flag_change", "action": "set_value", "flag": m.group(1), "value": m.group(2), "environment": m.group(3), "segment": m.group(4)}
        return {"task": "flag_change", "action": "archive", "flag": m.group(1).strip().replace(" ", "_")}
    return None


async def model_intent(text: str, flag_names: list[str], segment_names: list[str]) -> dict | None:
    from . import llm
    prompt = (f"Extract the Flagsmith task from the request. Flags: {', '.join(flag_names)}. Segments: {', '.join(segment_names)}. "
              "task: flag_change (turn a flag on/off, set its value, remove a segment override, or archive it), stale_flags "
              "(find stale flags), digest (summary of recent changes), lifecycle_report (counts of flags by lifecycle stage), "
              "flag_report (current state of flags), or none. Ignore the time; another step handles it. "
              "Use exact flag and segment names from the lists. Environment is Development or Production.")
    data = await llm.json(prompt, text, OLLAMA_SCHEMA)
    if not data or data.get("task") in (None, "none"):
        return None
    return fill_from_text(data, text, flag_names, segment_names)


def fill_from_text(d: dict, text: str, flag_names: list[str], segment_names: list[str]) -> dict:
    """Small models skip fields the sentence states plainly; take those from the text, and drop invented ones."""
    low = text.lower()
    if not d.get("environment"):
        d["environment"] = fs.env_from_text(low) or ""
    if d.get("task") == "flag_change" and not d.get("action"):
        d["action"] = "turn_off" if re.search(r"\b(off|disable|deactivate|kill)\b", low) else \
                      "archive" if "archive" in low else "turn_on" if re.search(r"\b(on|enable|activate|flip|launch)\b", low) else ""
    if d.get("action") == "set_value" and str(d.get("value", "")).lower() in ("on", "true", "yes", "off", "false", "no"):
        d["action"] = "turn_on" if str(d["value"]).lower() in ("on", "true", "yes") else "turn_off"
    if d.get("task") == "flag_change" and d.get("action") in ("", None) and re.search(r"\b(going|live|start)\b", low):
        d["action"] = "turn_on"
    if d.get("action") in ("turn_on", "turn_off", "archive"):
        d["value"] = ""                       # a value only makes sense for set_value
    # keep an audience only if the sentence mentions it: an invented one would silently narrow the change
    mentioned = [sg for sg in segment_names if (sg.split()[0].rstrip("s%") or sg) in low or sg in low]
    if d.get("action") == "archive" or not mentioned:
        d["segment"] = ""
    elif d.get("segment") not in mentioned:
        d["segment"] = mentioned[0]
    if d.get("flag") and d["flag"] not in flag_names:
        d["flag"] = next((f for f in flag_names if any(w in low for w in f.split("_") if len(w) > 3)), d["flag"])
    return d


# ---------------- plan: the exact Flagsmith API calls ----------------

async def build_plan(owner: str, token: str, perms: dict, intent: dict) -> dict:
    task = intent["task"]
    if task == "flagsmith_report":       # any Flagsmith reads, already validated as read-only
        calls = intent["calls"]
        return {"task": task, "params": {"calls": calls, "ask": intent.get("ask", ""), "label": intent.get("label", "")},
                "calls": [f"{c['tool']}({', '.join(f'{k}={v}' for k, v in c['args'].items())})" for c in calls],
                "summary": f"Summary: {intent.get('label') or intent.get('ask', '')}", "allowed": True}
    if task in READ_TASKS:
        envs = [intent.get("environment")] if task == "flag_report" and intent.get("environment") else list(fs.ENVS)
        calls = {"stale_flags": [f"list_project_features(project, environment={e}, lifecycle)" for e in envs]
                                + ["update_feature(is_archived=true) — only for flags you then approve on the archive cards"],
                 "digest": [f"get_feature_lifecycle_counts(environment={e})" for e in envs] + ["(plus FlagShield's record of approvals)"],
                 "lifecycle_report": [f"get_feature_lifecycle_counts(environment={e})" for e in envs],
                 "flag_report": [f"list_project_features(project, environment={e})" for e in envs]}[task]
        params = {"environment": envs[0]} if task == "flag_report" else {}
        return {"task": task, "params": params, "calls": calls, "summary": TASK_LABEL[task] + (f" ({envs[0]})" if task == "flag_report" else ""),
                "allowed": True}
    spec = await changes.normalize(token, intent | {"environment": intent.get("environment") or ""})
    f = None if spec["action"] in changes.PROJECT_ACTIONS else await fs.flag(token, spec["env"], spec["flag"])
    if spec["action"] in changes.PROJECT_ACTIONS:
        calls = [f"update_feature(feature={spec['flag']}, is_archived={str(spec['action'] == 'archive').lower()})"]
    elif not spec["segment"]:
        en = {"turn_on": "true", "turn_off": "false"}.get(spec["action"], str(bool(f["enabled"])).lower())
        calls = [f"update_feature_state(feature={spec['flag']}, environment={spec['env']}, enabled={en}"
                 + (f", value=“{spec['value']}”" if spec["action"] == "set_value" else "") + ")"]
    else:
        calls = []
        if any(o["segment"] == spec["segment"] for o in f["segment_overrides"]):
            calls.append(f"delete_feature_segment(existing override for {spec['segment']})")
        if spec["action"] != "remove_override":
            calls.append(f"create_segment_override(feature={spec['flag']}, environment={spec['env']}, segment={spec['segment']}, "
                         f"enabled={str(spec['action'] != 'turn_off').lower()}" + (f", value=“{spec['value']}”" if spec["action"] == "set_value" else "") + ")")
    return {"task": "flag_change", "params": spec, "calls": calls, "summary": changes.summary(spec),
            "allowed": changes.allowed(perms, spec)}


# ---------------- entry point ----------------

async def handle(owner: str, token: str, perms: dict, text: str, via_assistant: bool = False) -> None:
    """Process one request in the Scheduler chat (typed there, or handed over by the user's assistant)."""
    low = text.lower().strip()
    if re.search(r"(what'?s|what is|show|list|my)\b.*\b(scheduled|schedules|jobs)\b|^(schedules|jobs)$", low):
        items = scheduler.list_for(owner)
        say(owner, "Nothing scheduled yet. Try: “every day at 9am clean up stale flags” or “turn off free_shipping_banner in prod on friday at 6pm”."
            if not items else "Scheduled:\n" + "\n".join(
                f"#{x['id']} {x['describe']}{'' if x['enabled'] else ' (paused)'}" + (f" · runs as {team.first(x['executor'])}" if x.get("executor") not in (None, owner) else "")
                + (f" · last: {x['last_summary']['summary']}" if x["last_summary"] else "") for x in items))
        return
    m = re.search(r"(?:cancel|delete|remove|stop)\s+(?:schedule|job)?\s*#?(\d+)", low)
    if m:
        try:
            scheduler.delete(owner, int(m.group(1)))
            say(owner, f"Deleted #{m.group(1)}.")
        except ValueError as e:
            say(owner, str(e))
        return
    m = re.search(r"\brun\s+(?:schedule|job)?\s*#?(\d+)\s+now\b", low)
    if m:
        s = scheduler.get(int(m.group(1)))
        if not s or s["owner"] != owner:
            say(owner, "No such schedule.")
        else:
            from .cards import propose
            await scheduler.run_one(s, lambda _o: {"token": token, "perms": perms}, propose)
        return

    tz = scheduler.tz_of(owner)
    names = [f["name"] for f in await fs.flags(token, fs.prod())]
    segs = [x["name"] for x in await fs.segments(token)]

    # an answer to a question we asked?
    state = PENDING.pop(owner, None)
    fresh = rules_intent(text)
    if state and not (fresh and len(text.split()) > 5):
        intent, when = state["intent"], state["when"]
        if not apply_answer(state["missing"], text, intent or {}, names, segs, state.get("options", [])) and fresh:
            await proceed(owner, token, perms, text, fresh, parse_when(text, tz), names, segs, via_assistant)   # a new request
            return
        if state["missing"] == "task" and intent is None:
            intent = {}
            apply_answer("task", text, intent, names, segs, [])
            intent = intent or None
        elif not apply_answer(state["missing"], text, intent, names, segs, state.get("options", [])):
            if state["missing"] == "when":
                when = parse_when(text, tz)
            else:
                intent = None
        if state["missing"] == "when" and when is None:
            when = parse_when(text, tz)
        if intent is None:
            say(owner, "Sorry, I didn't catch that. Let's start over: what should I do in Flagsmith, and when?")
            return
        await proceed(owner, token, perms, state["text"], intent, when, names, segs, via_assistant)
        return

    when = parse_when(text, tz)
    intent = fresh
    if not intent:
        intent = await model_intent(text, names, segs)
        # the model may invent a flag the sentence never mentions: then we ask rather than guess
        if intent and intent.get("task") == "flag_change" and intent.get("flag") and not resolve_flag(None, text, names):
            intent["flag"] = None
    if not intent:
        ask(owner, "I'm not sure what to do in Flagsmith. Which of these did you mean?",
            ["Change a flag", "Stale-flag check", "Digest", "Lifecycle report", "Flag status report"],
            {"text": text, "intent": None, "when": when, "missing": "task"})
        return
    await proceed(owner, token, perms, text, intent, when, names, segs, via_assistant)


# ---------------- asking instead of guessing ----------------

PENDING: dict[str, dict] = {}      # owner -> the half-finished request we asked about


def ask(owner: str, question: str, options: list[str], state: dict):
    """Ask a question with tap-to-answer options, and remember the request it belongs to."""
    PENDING[owner] = state | {"options": options}
    say(owner, question + (f"\n⟨options:{'|'.join(options)}⟩" if options else ""))


def apply_answer(missing: str, answer: str, intent: dict, names: list[str], segs: list[str], options: list[str]) -> bool:
    a = answer.strip().lower()
    if missing == "task":
        m = {"change a flag": None, "stale-flag check": "stale_flags", "digest": "digest", "lifecycle report": "lifecycle_report",
             "flag status report": "flag_report"}
        if a in m and m[a]:
            intent.clear(); intent.update({"task": m[a]})
            return True
        return False
    if missing == "flag":
        pick = next((n for n in names if n == a or n.replace("_", " ") == a), None) or \
               next((n for n in options if a and (a in n or n.replace("_", " ") in a)), None)
        if pick:
            intent["flag"] = pick
            return True
        return False
    if missing == "environment":
        env = fs.env_alias(a)
        if env:
            intent["environment"] = env
            return True
        return False
    if missing == "action":
        if re.search(r"\boff\b|disable", a):
            intent["action"] = "turn_off"; return True
        if re.search(r"\bon\b|enable", a):
            intent["action"] = "turn_on"; return True
        return False
    if missing == "segment":
        if a in ("everyone", "all", "everybody"):
            intent["segment"] = None; return True
        pick = next((sg for sg in segs if sg.lower() == a or a in sg.lower()), None)
        if pick:
            intent["segment"] = pick; return True
        return False
    return missing == "when"


def resolve_flag(raw: str | None, text: str, names: list[str]) -> list[str]:
    """Exact flag name, or every flag the words could mean."""
    raw = (raw or "").lower().strip().replace(" ", "_")
    if raw in names:
        return [raw]
    words = {w for w in re.findall(r"[a-z]{4,}", (raw.replace("_", " ") + " " + text).lower())} - {
        "turn", "switch", "flip", "production", "development", "prod", "flag", "flags", "tomorrow", "today", "every",
        "please", "could", "would", "should", "that", "this", "with", "users", "testers", "staff", "friday", "monday"}
    return [n for n in names if words & set(n.split("_"))]


async def proceed(owner: str, token: str, perms: dict, text: str, intent: dict, when: dict | None,
                  names: list[str], segs: list[str], via_assistant: bool):
    """Check what's missing or ambiguous; ask about it, or build the plan."""
    st = lambda missing: {"text": text, "intent": intent, "when": when, "missing": missing}
    if intent["task"] == "flag_change":
        cands = resolve_flag(intent.get("flag"), text, names)
        if len(cands) != 1:
            ask(owner, "Which flag do you mean?" if cands else "I couldn't tell which flag. Which one?",
                cands or names, st("flag"))
            return
        intent["flag"] = cands[0]
        if not intent.get("action"):
            ask(owner, f"Turn {intent['flag']} on or off?", ["Turn on", "Turn off"], st("action"))
            return
        if intent["action"] != "archive":
            env = fs.env_alias(str(intent.get("environment") or ""))
            if not env:
                ask(owner, f"In which environment should I change {intent['flag']}?", list(fs.ENVS), st("environment"))
                return
            intent["environment"] = env
            seg = intent.get("segment")
            if seg and seg not in segs:
                ask(owner, f"I don't know the audience “{seg}”. Who should it apply to?", segs + ["Everyone"], st("segment"))
                return
    if when and when["repeat"] == "past":
        ask(owner, f"{when['label']} has already passed. When should it run instead?", ["In 1 hour", "Tomorrow at 9am", "Friday at 6pm"],
            st("when") | {"when": None})
        return
    if not when:
        if intent["task"] in READ_TASKS:
            from .cards import propose
            await scheduler.run_one({"id": 0, "owner": owner, "task": intent["task"], "params": intent, "executor": owner},
                                    lambda _o: {"token": token, "perms": perms}, propose)
            return
        ask(owner, "When should this happen?", ["In 1 hour", "Tomorrow at 9am", "Friday at 6pm", "Every day at 9am"], st("when"))
        return
    try:
        plan = await build_plan(owner, token, perms, intent)
    except changes.InvalidChange as e:
        say(owner, str(e))
        return
    except fs.FlagsmithError as e:
        say(owner, f"Flagsmith error while planning: {str(e)[:160]}")
        return
    spec = {"kind": "schedule", "task": plan["task"], "params": plan["params"], "when": when, "calls": plan["calls"],
            "env": plan["params"].get("env") or plan["params"].get("environment") or "All", "flag": plan["params"].get("flag"),
            "action": "schedule", "segment": None}
    needs = "self" if plan["allowed"] else "approval"
    cands = [] if plan["allowed"] else team.rank_approvers(spec["env"] if spec["env"] in fs.ENVS or spec["env"] == "Project" else fs.prod(),
                                                           spec["flag"] or "", owner, store.directory(), people.presence(), store.pending_counts())
    impact = {"audience": "", "reach": "", "journey": None, "now": "", "after": "", "existing_overrides": [], "notes": [],
              "source": "Flagsmith MCP"}
    if plan["task"] == "flag_change":
        impact = await changes.impact(token, plan["params"], [m["text"] for m in store.memories(owner)])
    cid = store.create_card(owner, spec, f"{when['label']}: {plan['summary']}", impact, needs, cands, reason=text)
    lead = ""
    if plan["allowed"]:
        say(owner, f"{lead}Here's the plan. Approve it to schedule it; it will run {when['label']} with your Flagsmith access.", card=cid)
    else:
        top = cands[0] if cands else None
        say(owner, f"{lead}Here's the plan. You can't make this change in Flagsmith yourself, so it needs someone who can to approve it"
                   + (f"; I suggest {top['name']} ({', '.join(top['why'])})" if top else "")
                   + ". Once approved, it runs at that time with their access.", card=cid)


def is_scheduling(text: str, tz) -> bool:
    """For the personal assistant: does this message ask for something at a later time?"""
    low = text.lower()
    if REPEAT_RX.search(low) or re.search(r"\b(schedule|remind|later|tomorrow|tonight|next (?:week|monday|tuesday|wednesday|thursday|friday)|"
                                          r"in \d+\s*(?:min\w*|hours?|hrs?|days?)|on (?:mon|tue|wed|thu|fri|sat|sun)\w*|"
                                          r"at \d{1,2}(?::\d{2})?\s*(?:am|pm)?)\b", low):
        w = parse_when(text, tz)
        return w is not None
    return False
