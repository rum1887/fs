"""The personal Flagsmith agent: one model-driven loop per message.

    message ─► live snapshot (parallel reads: flags in every environment, segments, your access, open requests, memory)
            ─► loop (at most agent.max_steps):  model ─► tool calls ─► results back to the model ─► …
                 reads run in parallel; anything that changes Flagsmith becomes a CARD for a person to approve
            ─► the model's answer, written from what the tools returned

The capabilities (cards, schedules, watches, guardrails, rollouts, teammates, any Flagsmith MCP tool) are tools here.
Understanding is the model's job; there are no keyword rules. Tools hand the existing, tested code a clean standard
command built from the model's structured arguments. Safety stays in code: permissions are checked by Flagsmith,
and no write happens without an approved card.
"""
from __future__ import annotations

import asyncio
import json
import re
import time

from . import (brain, changes, create_agent, experiments, followups, gateway, guard_agent, llm, orchestrator, people, scheduler, scheduler_agent,
               store, team, tools_agent, watcher_agent, workflow_agent)
from . import flagsmith as fs
from .watch import events as _events
from .config import CFG, CONTEXT, MEMORY

AGENT = {"max_steps": 6, **CFG.get("agent", {})}
USER_TEXT = __import__("contextvars").ContextVar("agent_user_text", default="")   # the person's own words this turn
ENV = {"type": "string", "x-environment": True}   # filled with this project's environment names each turn
ACTIONS = ["turn_on", "turn_off", "set_value", "remove_override", "set_split", "create", "archive", "unarchive", "delete"]


MODE = __import__("contextvars").ContextVar("agent_mode", default="")   # the CLI verb: ask | do | watch | schedule ("" = chat: all)
_LOOK = {"get_flags", "get_flag", "search_flagsmith_tools", "flagsmith", "experiment_results", "team", "who_can_approve",
         "directory", "check_safety"}
VERBS = {
    "ask": _LOOK | {"remember", "manage"},                                       # every read; nothing that changes Flagsmith
    "do": _LOOK | {"propose_change", "set_up_experiment", "create_metric", "create_segment", "find_stale_flags", "rollout", "guard",
                   "message_teammate", "reassign_request", "after_approval", "manage"},   # changes, always as cards
    "watch": _LOOK | {"watch", "manage"},
    "schedule": _LOOK | {"schedule", "manage"},
}
VERB_NOTE = {"ask": "The person used `fs ask`: answer from Flagsmith; don't change anything. If they want a change, tell them "
                    "to use `fs do`.",
             "do": "The person used `fs do`: carry out the task as cards they approve.",
             "watch": "The person used `fs watch`: set up a watch; don't just answer. For a flag: watch(what=flag). For "
                      "anything else (segments, experiments, change requests, health events...): find the read tool with "
                      "search_flagsmith_tools, then call watch(what=flagsmith, read={tool, arguments}, tell_me_when=their "
                      "condition). If they didn't say for how long, ask.",
             "schedule": "The person used `fs schedule`: set up something to run later or on repeat; don't just answer."}


def tools_now() -> list[dict]:
    """The tool list (only this verb's tools) with environment fields listing the current project's environments."""
    import copy
    envs = list(fs.ENVS)
    allowed = VERBS.get(MODE.get())

    def fix(x):
        if isinstance(x, dict):
            if x.get("x-environment"):
                return {"type": "string", "enum": envs}
            return {k: fix(v) for k, v in x.items()}
        if isinstance(x, list):
            return [fix(v) for v in x]
        return x
    return fix(copy.deepcopy([t for t in TOOLS if allowed is None or t["function"]["name"] in allowed]))


def _fn(name: str, desc: str, props: dict | None = None, required: list | None = None) -> dict:
    return {"type": "function", "function": {"name": name, "description": desc,
                                             "parameters": {"type": "object", "properties": props or {}, "required": required or []}}}


CHANGE_PROPS = {
    "flag": {"type": "string", "description": "exact flag name"},
    "environment": ENV,
    "action": {"type": "string", "enum": ACTIONS, "description": "set_split = show a variation to a % of users (multivariate flags); "
               "create/archive/unarchive/delete apply to the whole project"},
    "value": {"type": "string", "description": "new value (set_value), variation (set_split), or initial value (create)"},
    "segment": {"type": "string", "description": "only for an audience, e.g. 'beta testers', 'staff'"},
    "percent": {"type": "number", "description": "set_split only"},
    "description": {"type": "string", "description": "create only: what the flag is for"},
    "reason": {"type": "string"},
}

TOOLS = [
    _fn("get_flags", "Live state of every flag in one environment (or both): on/off, value, variations, tags, owners, overrides.",
        {"environment": ENV}),
    _fn("get_flag", "One flag in detail: state per environment, segment overrides, % split, how often apps read it (Flagsmith analytics).",
        {"flag": {"type": "string"}, "environment": ENV}, ["flag"]),
    _fn("propose_change", "Prepare ANY flag change as a card (on/off, value, audience override, % split, create, archive, delete). "
        "Never claim it's done: the person applies it, or it goes to someone who can approve.", CHANGE_PROPS, ["flag", "action"]),
    _fn("schedule", "Do a change or a report later or on repeat. 'when' in plain words: 'Friday at 6pm', 'every day at 9am', "
        "'in 10 minutes', 'tomorrow around lunch'. task: flag_change (needs the change fields), stale_flags, digest, "
        "lifecycle_report, flag_report, or flagsmith_report: a summary of ANY Flagsmith reads (experiments, segments, change "
        "requests, health events...) given as reads + ask. If none fits, say so; never swap in a different report.",
        {"when": {"type": "string"}, "task": {"type": "string", "enum": ["flag_change", "stale_flags", "digest", "lifecycle_report", "flag_report",
                                                                            "flagsmith_report"]},
         "reads": {"type": "array", "items": {"type": "object", "properties": {"tool": {"type": "string", "description": "a read-only Flagsmith MCP tool (list_*/get_*)"},
                                                     "arguments": {"type": "object"}}, "required": ["tool"]}}, "ask": {"type": "string", "description": "flagsmith_report: what the summary should answer"},
         "label": {"type": "string", "description": "flagsmith_report: a short name, e.g. 'new_checkout experiment'"},
         **{k: v for k, v in CHANGE_PROPS.items() if k in ("flag", "environment", "action", "value", "segment")}}, ["when", "task"]),
    _fn("watch", "Watch something in Flagsmith and message me when it changes, for a time the person gives: a flag, approval "
        "requests for me, or ANY Flagsmith read (what=flagsmith + read + tell_me_when), e.g. an experiment's results, a segment, "
        "change requests, health events. If they didn't say for how long, ASK them first; don't guess.",
        {"what": {"type": "string", "enum": ["changes", "flag", "approval_requests", "flagsmith"],
                  "description": "changes = any event in Flagsmith (instant): " + "; ".join(f"{k}: {v}" for k, v in _events.KINDS.items())
                                 + ". flagsmith = poll a read (experiment results, analytics) every 5 min."},
         "kinds": {"type": "array", "items": {"type": "string", "enum": list(_events.KINDS)}, "description": "changes: which kinds of event"},
         "actions": {"type": "array", "items": {"type": "string", "enum": _events.ACTIONS}, "description": "changes: only these, e.g. deleted"},
         "segment": {"type": "string"}, "identity": {"type": "string"}, "author": {"type": "string", "description": "only changes by this person"},
         "not_me": {"type": "boolean", "description": "ignore my own changes"}, "experiment": {"type": "string"}, "pipeline": {"type": "string"},
         "status": {"type": "string", "enum": ["healthy", "unhealthy"]}, "flag": {"type": "string"}, "environment": ENV,
         "read": {"type": "object", "properties": {"tool": {"type": "string", "description": "a read-only Flagsmith MCP tool, or a derived read: "
                                                         + "; ".join(f"{k}: {v[0]}" for k, v in __import__("assistant.fs_reads", fromlist=["x"]).DERIVED.items())},
                                                 "arguments": {"type": "object"}}},
         "tell_me_when": {"type": "string", "description": "flagsmith: what change matters, in the person's words; empty = any change"},
         "label": {"type": "string", "description": "flagsmith: a short name for what's watched"},
         "duration": {"type": "string", "description": "e.g. 'the next 2 days', 'today', 'until I say stop'"}}, ["what", "duration"]),
    _fn("guard", "A pre-approved guardrail: if a metric breaks a threshold, switch the flag automatically. Metric available: "
        "checkout completion (%).", {"flag": {"type": "string"}, "environment": ENV, "below_percent": {"type": "number"},
                                     "action": {"type": "string", "enum": ["turn_off", "turn_on"]},
                                     "duration": {"type": "string"}}, ["flag", "environment", "below_percent"]),
    _fn("rollout", "A step-by-step rollout that runs on its own after one approval, with a health check before each step. "
        "audiences in order (the last step is always everyone), interval like '1 hour' or '1 minute'.",
        {"flag": {"type": "string"}, "environment": ENV, "audiences": {"type": "array", "items": {"type": "string"}},
         "interval": {"type": "string"}, "value": {"type": "string", "description": "for value flags, e.g. one_page"}},
        ["flag", "environment", "audiences", "interval"]),
    _fn("check_safety", "Is it safe to roll a flag out? Live state, checkout numbers, recent changes, open requests, who can step in.",
        {"flag": {"type": "string"}, "environment": ENV}, ["flag"]),
    _fn("find_stale_flags", "Check every flag for staleness (Flagsmith lifecycle, analytics, tags) and prepare delete cards."),
    _fn("team", "Who's in the Flagsmith organisation: what each person can change, when they were last seen, the on-call rota."),
    _fn("who_can_approve", "Best people to approve a change in an environment, ranked by live access, activity and the flag.",
        {"environment": ENV, "flag": {"type": "string"}}, ["environment"]),
    _fn("message_teammate", "Send a teammate a message through their agent (they reply in your chat with their agent).",
        {"person": {"type": "string", "description": "first name or key"}, "message": {"type": "string"}}, ["person", "message"]),
    _fn("manage", "List or stop the person's own schedules, watches, rollouts or requests.",
        {"kind": {"type": "string", "enum": ["schedules", "watches", "rollouts", "requests"]},
         "action": {"type": "string", "enum": ["list", "cancel", "pause", "resume"]}, "id": {"type": "integer"}}, ["kind", "action"]),
    _fn("after_approval", "Remember a follow-up to do as soon as a card is approved (e.g. 'watch it for 2 days').",
        {"card_id": {"type": "integer"}, "then": {"type": "string"}}, ["card_id", "then"]),
    _fn("remember", "Save a note for later (preferences, team rules). team=true shares it with everyone's agents.",
        {"note": {"type": "string"}, "team": {"type": "boolean"}}, ["note"]),
    _fn("directory", "The company directory (LDAP): someone's title, team and manager; the manager chain; a team's members; "
        "someone's direct reports; the list of teams.",
        {"ask": {"type": "string", "enum": ["person", "manager_chain", "team", "reports", "teams"]},
         "person": {"type": "string", "description": "name, first name or email; default: me"}, "team": {"type": "string"}}, ["ask"]),
    _fn("reassign_request", "Send a request that's waiting on someone to a different approver instead (e.g. their lead).",
        {"card_id": {"type": "integer"}, "person": {"type": "string"}}, ["card_id", "person"]),
    _fn("set_up_experiment", "Set up and start a Flagsmith experiment (A/B test) on a multivariate flag: checks everything in "
        "Flagsmith and makes one card (warehouse, variation keys, metric, experiment, start). Pass only what the person said; "
        "it asks them for anything missing (flag, environment, the metric that decides the winner).",
        {"flag": {"type": "string"}, "environment": ENV,
         "metric": {"type": "string", "description": "an existing metric's name or the event the app sends, in the person's words"},
         "hypothesis": {"type": "string"}, "variant_percent": {"type": "number", "description": "share for the variation, if they gave one"},
         "direction": {"type": "string", "enum": ["increase", "decrease"], "description": "is higher or lower better"}}),
    _fn("create_metric", "Create an experiment metric (what decides a winner): its name, the environment, and the event the app sends. "
        "Makes a card. Pass only what the person said; it asks for anything missing.",
        {"name": {"type": "string"}, "environment": ENV, "event": {"type": "string", "description": "the app's event name, if they said it"},
         "aggregation": {"type": "string", "enum": ["occurrence", "count", "sum", "mean"]},
         "direction": {"type": "string", "enum": ["increase", "decrease"]}}),
    _fn("experiment_results", "How Flagsmith experiments are doing: status, exposures per variation, lift and chance to be best, "
        "and warnings (not enough data, traffic not splitting as configured).", {"environment": ENV, "flag": {"type": "string"}}),
    _fn("search_flagsmith_tools", "Find Flagsmith MCP tools for anything else (segments, experiments, metrics, versions, "
        "change requests, invites...).", {"query": {"type": "string"}}, ["query"]),
    _fn("create_segment", "Create a segment (an audience) from conditions on user traits, e.g. country EQUAL Germany. Makes a card.",
        {"name": {"type": "string"}, "conditions": {"type": "array", "items": {"type": "object", "properties": {
            "property": {"type": "string"}, "operator": {"type": "string", "enum": ["EQUAL", "NOT_EQUAL", "CONTAINS", "IN",
                                                                                   "GREATER_THAN", "LESS_THAN", "PERCENTAGE_SPLIT"]},
            "value": {"type": "string"}}}}}, ["name", "conditions"]),
    _fn("flagsmith", "Call any Flagsmith MCP tool directly. Reads run now; writes become a card. Common ones (project_pk and "
        "environment ids are in the snapshot): list_project_segments(project_pk), list_experiments(environment_api_key), "
        "list_metrics(environment_api_key), "
        "list_project_change_requests(project_pk), get_feature_health_events(project_pk), list_feature_multivariate_options, "
        "list_project_environments(project_pk), get_feature_code_references. For others use search_flagsmith_tools.",
        {"tool": {"type": "string"}, "arguments": {"type": "object"}}, ["tool"]),
]
TITLES = {"create_metric": "experiments", "set_up_experiment": "experiments", "experiment_results": "experiments", "create_segment": "tools", "propose_change": "change", "schedule": "scheduler", "watch": "watcher", "guard": "guard", "rollout": "workflow",
          "check_safety": "insights", "get_flags": "insights", "get_flag": "insights", "find_stale_flags": "cleanup",
          "team": "delegation", "who_can_approve": "delegation", "message_teammate": "delegation", "manage": "scheduler",
          "flagsmith": "tools", "search_flagsmith_tools": "tools", "directory": "delegation", "reassign_request": "delegation"}
SELF_DESCRIBING = {"create_metric", "set_up_experiment", "propose_change", "schedule", "watch", "guard", "rollout", "create_segment", "find_stale_flags",
                   "message_teammate", "reassign_request", "after_approval", "remember", "manage"}
READS = {"experiment_results", "get_flags", "get_flag", "team", "who_can_approve", "search_flagsmith_tools", "check_safety", "directory"}


def _email_of(me: str, who: str | None) -> str | None:
    """A person named in plain words -> their email (Flagsmith members first, then the directory)."""
    from .connectors import directory
    if not who:
        return team.PEOPLE.get(me, {}).get("email")
    w = who.strip().lower()
    for k, p in team.PEOPLE.items():
        if w in (k, p.get("email", ""), p["name"].lower(), p["name"].split()[0].lower()):
            return p.get("email")
    if directory.connected():
        for p in directory._load()["people"].values():
            if w in (p["email"], p["name"].lower(), p["name"].split()[0].lower()):
                return p["email"]
    return None


# ---------------- live snapshot ----------------

async def snapshot(me: str, token: str, perms: dict) -> str:
    envs = list(fs.ENVS)
    flags_by_env, segs, labels = await asyncio.gather(asyncio.gather(*(fs.flags(token, e) for e in envs)), fs.segments(token),
                                                      fs.tag_labels(token))
    rows = {}
    for env, fl in zip(envs, flags_by_env):
        for f in fl:
            r = rows.setdefault(f["name"], {"tags": [labels.get(t) for t in f.get("tags", []) if labels.get(t)],
                                            "variations": f.get("variations", [])})
            r[env] = ("on" if f["enabled"] else "off") + (f" “{f['value']}”" if f["value"] not in (None, "") else "") + \
                     (f" +{f['overrides']} override(s)" if f["overrides"] else "")
    flag_lines = [f"- {n}: " + "; ".join(f"{e} {r[e]}" for e in envs if e in r)
                  + (f" | variations: {', '.join(r['variations'])}" if r["variations"] else "")
                  + (f" | tags: {', '.join(r['tags'])}" if r["tags"] else "") for n, r in rows.items()]
    can = [e for e in envs if changes.allowed(perms, {"env": e, "segment": None})]
    proj = perms.get("project", {})
    mine, inbox = store.cards_for(me)
    waiting_me = [f"#{c['id']} {c['summary']} (from {team.first(c['owner'])})" for c in inbox if c["status"] == "sent"]
    my_open = [f"#{c['id']} {c['summary']} ({c['status']})" for c in mine if c["status"] in ("proposed", "sent")][:6]
    done = [f"#{c['id']} {c['summary']} ({'done' if c['status'] == 'executed' else c['status']})" for c in mine
            if c["status"] in ("executed", "declined", "failed", "cancelled")][:4]
    notes = [m["text"] for m in store.memories(me)][-MEMORY["notes_in_change_prompt"]:]
    p = team.PEOPLE.get(me, {})
    from .connectors import directory
    d = directory.person(p.get("email", "")) if directory.connected() else None
    who = (f"{team.first(me)} is {d['title']} on the {d['team']} team, reporting to "
           f"{(d['manager'] or {}).get('name', 'nobody')} (company directory)." if d else "")
    return "\n".join([who,
        f"You are {team.name(me)}'s personal Flagsmith agent. Now: {time.strftime('%a %d %b %H:%M')} ({team.timezone(me)}).",
        f"{team.first(me)} can change flags in: {', '.join(can) or 'no environment'}; "
        f"create flags: {'yes' if proj.get('admin') or 'CREATE_FEATURE' in proj.get('permissions', []) else 'no'}; "
        f"delete flags: {'yes' if proj.get('admin') or 'DELETE_FEATURE' in proj.get('permissions', []) else 'no'}. "
        f"Organisation role: {p.get('org_role', 'user')}.",
        "Flags (live from Flagsmith):", *flag_lines,
        "Segments: " + (", ".join(s["name"] for s in segs) or "none"),
        f"Project id (project_pk): {fs.PID}. Environments: " + "; ".join(f"{n} (id {e['id']}, environment_api_key {e['key']})" for n, e in fs.ENVS.items()),
        "Waiting for your approval: " + ("; ".join(waiting_me) or "nothing"),
        "Your open requests: " + ("; ".join(my_open) or "none"),
        "Finished earlier (each new request needs new tool calls): " + ("; ".join(done) or "none"),
        "Notes to remember: " + (" | ".join(notes) or "none"),
    ])


RULES = """How you work:
- Use tools for anything about Flagsmith or the team; the snapshot above is live, but call tools for detail. Never invent flags, segments, people or numbers.
- Every change goes through propose_change (or schedule/rollout/guard): that makes a card. A card is NOT a change: say "I've prepared a card" and who must apply or approve it. Never say something is on, off, changed or done unless a tool result says it was executed.
- Several things asked at once: do each (read tools can be called together). If something needs approval first, use after_approval for what should follow.
- If something essential is missing (which flag, environment, how long), ask one short question instead of guessing.
- Anything not in the snapshot (experiments, metrics, change requests, health, identities…): call the flagsmith tool; don't say it doesn't exist without checking.
- Reply like a chat message: short, plain, specific. No JSON, no describing your reasoning."""
from . import skills as _skills
from .watch import events as _events
RULES += ("\n\nSkills (guidance for an area; it's added to a tool's result the first time you use that area's tools):\n"
          + _skills.index())


# ---------------- tools ----------------

def _posted(me: str, since_id: int) -> list[str]:
    return [m["content"] or f"[card #{m['card']}]" for m in store.messages(me, "self", after=since_id)
            if m["role"] in ("assistant", "card")]


def _last_id(me: str) -> int:
    m = store.messages(me, "self", limit=1)
    return m[-1]["id"] if m else 0


async def _canonical(me, token, perms, handler_agent, text, fn):
    """Run an existing capability with a clean standard command; return what it posted."""
    before = _last_id(me)
    async with gateway.acting_as(handler_agent):
        await fn(text)
    for pend in (watcher_agent.PENDING, create_agent.PENDING, scheduler_agent.PENDING, orchestrator.PENDING):
        pend.pop(me, None)       # the agent asks its own questions; no half-finished state left behind
    return {"posted": _posted(me, before)}


def _change_phrase(a: dict) -> str:
    act = a.get("action", "turn_on")
    flag, env = a.get("flag", ""), (fs.env_alias(a.get("environment")) or fs.dev())
    core = {"turn_on": f"turn on {flag}", "turn_off": f"turn off {flag}",
            "set_value": f"set {flag} to {a.get('value', '')}"}.get(act, f"turn on {flag}")
    return f"{core} in {env}" + (f" for {a['segment']}" if a.get("segment") else "")


async def run_tool(me: str, token: str, perms: dict, name: str, a: dict) -> dict:
    if VERBS.get(MODE.get()) is not None and name not in VERBS[MODE.get()]:
        return {"error": f"{name} isn't part of `fs {MODE.get()}`"}
    if name == "get_flags":
        envs = [a["environment"]] if a.get("environment") in fs.ENVS else list(fs.ENVS)
        out = {}
        for env, fl in zip(envs, await asyncio.gather(*(fs.flags(token, e) for e in envs))):
            out[env] = [{k: f.get(k) for k in ("name", "enabled", "value", "variations", "overrides", "lifecycle", "owners")} for f in fl]
        return out
    if name == "get_flag":
        envs = [a["environment"]] if a.get("environment") in fs.ENVS else list(fs.ENVS)
        out = {}
        for env in envs:
            try:
                f = await fs.flag(token, env, a["flag"])
            except fs.FlagsmithError as e:
                return {"error": str(e)}
            d = {k: f.get(k) for k in ("enabled", "value", "variations", "lifecycle", "owners", "segment_overrides")}
            if f.get("variations"):
                d["split"] = (await fs.split(token, env, a["flag"]))["values"]
            d["reads_last_7_days"] = await fs.reads(token, f["id"], env)
            out[env] = d
        return out
    if name == "propose_change":
        # if the person's words fit several flags ("the banner"), don't let the model pick one: ask
        names = [f["name"] for f in await fs.flags(token, fs.prod())]
        from . import answers as _answers
        fits = _answers.find_flags(USER_TEXT.get(), names)
        if len(fits) > 1 and not any(n in USER_TEXT.get().lower() for n in names):
            return {"error": f"“{USER_TEXT.get()}” could mean {', '.join(fits)}; ask which one (offer them as options)"}
        if a.get("action") == "set_split" and not re.search(r"\d+\s*(%|percent)|\bhalf\b|\bsplit\b", USER_TEXT.get(), re.I):
            return {"error": "the person didn't give a percentage, so this isn't a % split. To ADD a variation to a flag, call "
                             "flagsmith(tool=create_feature_multivariate_option, arguments={feature, string_value, type: unicode}); "
                             "otherwise ask what share of users should get which variation."}
        args = {**a, "environment": a.get("environment") or (fs.prod() if a.get("action") in changes.PROJECT_ACTIONS else None)}
        r = await brain.propose(me, token, perms, args)
        return {k: v for k, v in {"card": r.get("card"), "error": r.get("error"), "status": r.get("status"),
                                   "suggested_approver": r.get("suggested_approver")}.items() if v}
    if name == "schedule":
        # structured all the way: the model's fields go straight to the scheduler; only the time text is parsed
        when = scheduler_agent.parse_when(a.get("when", ""), scheduler.tz_of(me))
        if not when:
            return {"error": f"couldn't read the time “{a.get('when')}”; ask the person when, e.g. 'Friday at 6pm' or 'every day at 9am'"}
        if a.get("task") == "flagsmith_report":
            from . import fs_reads
            try:
                calls = [await fs_reads.resolve(token, r.get("tool", ""), r.get("arguments")) for r in a.get("reads") or []]
            except fs_reads.NotARead as e:
                return {"error": f"{e}; use search_flagsmith_tools to find the right read tool and its arguments"}
            if not calls:
                return {"error": "which Flagsmith data should the summary cover? find the read tools with search_flagsmith_tools"}
            intent = {"task": "flagsmith_report", "calls": calls, "ask": a.get("ask") or USER_TEXT.get(), "label": a.get("label") or ""}
            return await _canonical(me, token, perms, "scheduler", USER_TEXT.get(),
                                    lambda t: scheduler_agent.proceed(me, token, perms, t, intent, when, [], [], True))
        intent = {"task": a.get("task") or "flag_change", "action": a.get("action"), "flag": a.get("flag"),
                  "environment": fs.env_alias(a.get("environment")) or a.get("environment"), "segment": a.get("segment"),
                  "value": a.get("value")}
        names = [f["name"] for f in await fs.flags(token, fs.prod())]
        segs = [x["name"] for x in await fs.segments(token)]
        return await _canonical(me, token, perms, "scheduler", USER_TEXT.get(),
                                lambda t: scheduler_agent.proceed(me, token, perms, t, intent, when, names, segs, True))
    if name == "watch":
        # watches run only as long as the PERSON said: a duration the model made up doesn't count
        said, _e, _l = watcher_agent.parse_duration(USER_TEXT.get(), scheduler.tz_of(me))
        if not said:
            return {"error": "the person didn't say for how long; ask them (e.g. today, the next 2 days, a week, until they say stop)"}
        if a.get("what") == "changes" or (a.get("kinds") and a.get("what") != "flagsmith"):
            return await _watch_changes(me, token, a)
        if a.get("what") == "flagsmith":
            from . import fs_reads
            r = a.get("read") or {}
            try:
                call = await fs_reads.resolve(token, r.get("tool", ""), r.get("arguments"))
            except fs_reads.NotARead as e:
                return {"error": f"{e}; use search_flagsmith_tools to find the right read tool and its arguments"}
            _f, exp, label = watcher_agent.parse_duration(USER_TEXT.get(), scheduler.tz_of(me))
            try:
                msg = await watcher_agent.create_read(me, token, call, a.get("label") or call["tool"].replace("_", " "),
                                                      a.get("tell_me_when") or "", exp, label, USER_TEXT.get())
            except fs.FlagsmithError as e:
                return {"error": tools_agent.refused(call["tool"], e)}
            store.add_message(me, "self", "assistant", msg)
            return {"posted": [msg]}
        text = (f"notify me {a['duration']} when someone asks me to approve something" if a.get("what") == "approval_requests"
                else f"tell me if anyone changes {a.get('flag', '')} in {a.get('environment') or 'Production'} for {a['duration']}")
        return await _canonical(me, token, perms, "watcher", text, lambda t: watcher_agent.handle(me, token, perms, t))
    if name == "guard":
        act = "turn it on" if a.get("action") == "turn_on" else f"turn {a['flag']} off"
        text = f"if checkout completion drops below {a['below_percent']:g}% in {a['environment']}, {act}" + (
            f" for {a['duration']}" if a.get("duration") else "")
        names = [f["name"] for f in await fs.flags(token, fs.prod())]
        return await _canonical(me, token, perms, "guard", text,
                                lambda t: guard_agent.handle(me, token, perms, t, names, orchestrator.propose_guard))
    if name == "rollout":
        steps = [x for x in a.get("audiences", []) if x.lower() not in ("everyone", "all", "all users")]
        lead = f"set {a['flag']} to {a['value']}" if a.get("value") else f"roll out {a['flag']}"
        text = f"{lead} in {a['environment']}: " + ", then ".join(steps + ["everyone"]) + f", {a['interval']} apart"
        if a.get("value"):
            text = f"{lead} in {a['environment']} for " + ", then ".join(steps + ["everyone"]) + f", {a['interval']} apart"
        return await _canonical(me, token, perms, "workflow", text, lambda t: workflow_agent.handle(me, token, perms, t))
    if name == "check_safety":
        names = [f["name"] for f in await fs.flags(token, fs.prod())]
        return {"answer": await __import__("assistant.answers", fromlist=["x"]).safety(
            me, token, f"is {a['flag']} safe to roll out in {a.get('environment') or 'Production'}?", names)}
    if name == "find_stale_flags":
        before = _last_id(me)
        async with gateway.acting_as("cleanup"):
            with scheduler.output_to("self"):
                await scheduler.run_one({"id": 0, "owner": me, "task": "stale_flags", "params": {}, "executor": me},
                                        lambda _o: {"token": token, "perms": perms}, brain.propose)
        return {"posted": _posted(me, before)}
    if name == "team":
        from .connectors import directory
        out = []
        for k, p in team.PEOPLE.items():
            if k == me:
                continue
            d = directory.person(p.get("email", "")) if directory.connected() else None
            out.append({"name": p["name"], "can": team.access_label(k), "seen": people.describe(k),
                        "on_call_per_rota": k in team.on_call_now(),
                        **({"title": d["title"], "team": d["team"], "manager": (d["manager"] or {}).get("name")} if d else {})})
        return {"people": out}
    if name == "who_can_approve":
        ranked = team.rank_approvers(a["environment"], a.get("flag") or "", me, store.directory(), people.presence(), store.pending_counts())
        return {"ranked": [{"name": r["name"], "why": r["why"]} for r in ranked[:4]]}
    if name == "message_teammate":
        k = next((x for x, p in team.PEOPLE.items() if a["person"].lower() in (x, p["name"].lower(), p["name"].split()[0].lower())), None)
        if not k or k == me:
            return {"error": f"no teammate called {a['person']}"}
        store.add_message(me, k, "user", a["message"])
        store.add_message(k, me, "peer", f"{team.first(me)} says: {a['message']}")
        return {"sent_to": team.name(k), "note": "their reply will appear in your chat with their agent"}
    if name == "manage":
        text = {("schedules", "list"): "what's scheduled", ("watches", "list"): "what am I watching",
                ("rollouts", "list"): "show my rollouts", ("requests", "list"): "my requests"}.get((a["kind"], a["action"]))
        if not text:
            text = {"schedules": f"cancel schedule #{a.get('id')}", "watches": f"stop watching #{a.get('id')}",
                    "rollouts": f"{a['action']} rollout #{a.get('id')}"}.get(a["kind"], "my requests")
        fn = {"schedules": lambda t: scheduler_agent.handle(me, token, perms, t, via_assistant=True),
              "watches": lambda t: watcher_agent.handle(me, token, perms, t),
              "rollouts": lambda t: workflow_agent.handle(me, token, perms, t),
              "requests": lambda t: orchestrator.insights(me, token, perms, t)}[a["kind"]]
        return await _canonical(me, token, perms, TITLES["manage"], text, fn)
    if name == "directory":
        from .connectors import directory
        if not directory.connected():
            return {"error": "the company directory isn't connected"}
        if a["ask"] == "teams":
            return {"teams": directory.teams()}
        if a["ask"] == "team":
            return directory.team(a.get("team", "")) or {"error": f"no team {a.get('team')}; teams: {directory.teams()}"}
        email = _email_of(me, a.get("person"))
        if not email:
            return {"error": f"I can't find {a.get('person')}"}
        if a["ask"] == "manager_chain":
            return {"chain": directory.manager_chain(email)}
        if a["ask"] == "reports":
            return {"reports": directory.reports(email)}
        return directory.person(email) or {"error": "not in the directory"}
    if name == "reassign_request":
        c = store.card(int(a["card_id"]))
        email = _email_of(me, a["person"])
        new = team.email_to_key(email or "")
        if not c or c["owner"] != me or c["status"] != "sent":
            return {"error": "that request isn't waiting on anyone"}
        if not new or new == me:
            return {"error": f"{a['person']} isn't in the Flagsmith organisation, so they can't approve it"}
        if not team.can_change(new, c["spec"]["env"], store.directory().get(new), changes.required_permission(c["spec"])):
            return {"error": f"{team.name(new)} doesn't have the Flagsmith access to approve this"}
        old = c["approver"]
        store.update_card(c["id"], approver=new)
        store.add_message(me, new, "assistant", f"Request for {team.first(new)}: {c['summary']}.", card=c["id"])
        store.add_message(new, me, "peer", f"Hi {team.first(new)}, {team.first(me)} would like: {c['summary']}. "
                                           f"{team.first(old)} hadn't answered yet, so it's with you now.", card=c["id"])
        if old:
            store.add_message(old, me, "peer", f"{team.first(me)} passed request #{c['id']} to {team.first(new)} instead.")
        return {"reassigned": f"#{c['id']} now waits on {team.name(new)}"}
    if name == "set_up_experiment":
        # the person's own words over the last few messages (so answers to a follow-up question count), never the model's guesses
        recent = " ".join(m["content"] for m in store.messages(me, "self", limit=12) if m["role"] == "user")[-1500:]
        words = recent + " " + USER_TEXT.get()
        try:
            spec = await experiments.plan(token, perms, words, a.get("flag"), a.get("environment"), a.get("metric"),
                                          a.get("hypothesis"), a.get("variant_percent"), direction=a.get("direction"))
        except experiments.NeedsInfo as q:
            store.add_message(me, "self", "assistant", str(q) + (f"\n⟨options:{'|'.join(q.options[:6])}⟩" if q.options else ""))
            return {"asked": str(q)}
        except fs.FlagsmithError as e:
            return {"error": tools_agent.refused("experiments", e)}
        cid = experiments.card(me, spec, USER_TEXT.get(), perms)
        c = store.card(cid)
        store.add_message(me, "self", "assistant", ("Here's the experiment plan. Check it and press Apply; nothing changes in Flagsmith until you do."
                 if c["needs"] == "self" else
                 f"Running an experiment in {spec['env']} needs environment admin, which you don't have there. "
                 "Here's the plan; send it to someone who can approve it."), card=cid)
        return {"card": cid, "status": "waiting for a person"}
    if name == "create_metric":
        recent = " ".join(m["content"] for m in store.messages(me, "self", limit=12) if m["role"] == "user")[-1500:]
        words = recent + " " + USER_TEXT.get()
        try:
            spec = await experiments.plan_metric(token, perms, words, a.get("name"), a.get("environment"), a.get("event"),
                                                 a.get("aggregation"), a.get("direction"))
        except experiments.NeedsInfo as q:
            store.add_message(me, "self", "assistant", str(q) + (f"\n⟨options:{'|'.join(q.options[:6])}⟩" if q.options else ""))
            return {"asked": str(q)}
        except fs.FlagsmithError as e:
            return {"error": tools_agent.refused("experiments", e)}
        cid = experiments.card(me, spec, USER_TEXT.get(), perms)
        needs = store.card(cid)["needs"]
        store.add_message(me, "self", "assistant", ("Here's the metric. Check it and press Apply." if needs == "self" else
                          f"Creating metrics in {spec['env']} needs environment admin; send this to someone who can approve it."), card=cid)
        return {"card": cid, "status": "waiting for a person"}
    if name == "experiment_results":
        try:
            return {"answer": await experiments.report(token, a.get("environment"), a.get("flag"))}
        except fs.FlagsmithError as e:
            return {"error": tools_agent.refused("experiments", e)}
    if name == "create_segment":
        recent = " ".join(m["content"] for m in store.messages(me, "self", limit=6) if m["role"] == "user") + " " + USER_TEXT.get()
        if not re.search(r"\b(segments?|audiences?|cohorts?|groups? of (users|people|customers))\b", recent, re.I):
            return {"error": "the person didn't ask for a segment. Re-read their words: a metric is create_metric, an "
                             "experiment is set_up_experiment, a flag is propose_change(action=create)."}
        tool = next((t for t in await fs.catalog(token) if t["name"] == "create_project_segment"), None)
        args = tools_agent.segment_args({"name": a["name"], "conditions": a.get("conditions") or []})
        if not args["rules"][0]["rules"][0]["conditions"]:
            return {"error": "which condition defines the segment? e.g. country EQUAL Germany"}
        return {"card": tools_agent.tool_card(me, tool, args, f"create segment {a['name']}"), "status": "waiting for the person to press Apply"}
    if name == "after_approval":
        c = store.card(int(a["card_id"]))
        if not c or c["owner"] != me:
            return {"error": "no such card of yours"}
        with store.conn() as cx:
            cx.execute("CREATE TABLE IF NOT EXISTS followups (id INTEGER PRIMARY KEY, owner TEXT, card INTEGER, next_step TEXT, done INTEGER DEFAULT 0)")
            cx.execute("INSERT INTO followups(owner, card, next_step) VALUES (?,?,?)", (me, c["id"], a["then"]))
        return {"saved": f"after card #{c['id']} is approved: {a['then']}"}
    if name == "remember":
        store.remember(me, a["note"], "team" if a.get("team") else "personal")
        return {"saved": True}
    if name == "search_flagsmith_tools":
        q = set(re.findall(r"[a-z]+", a["query"].lower()))
        cat = await fs.catalog(token)
        hits = sorted(cat, key=lambda t: -len(q & set(re.findall(r"[a-z]+", (t["name"] + " " + t["description"]).lower()))))[:6]
        return {"tools": [{"name": t["name"], "kind": t["kind"], "what": tools_agent._short(t["description"]),
                           "required": t["schema"].get("required", []) if isinstance(t["schema"], dict) else []} for t in hits],
                "ids": {"project_pk": fs.PID, "environments": {n: {"id": e["id"], "api_key": e["key"]} for n, e in fs.ENVS.items()}}}
    if name == "flagsmith":
        tool = next((t for t in await fs.catalog(token) if t["name"] == a.get("tool")), None)
        if not tool:
            return {"error": "unknown tool; use search_flagsmith_tools first"}
        args = tools_agent.clean_args(a.get("arguments") or {}, tool["schema"] if isinstance(tool["schema"], dict) else {})
        if tool["kind"] == "read":
            try:
                return {"result": tools_agent.pretty(await fs.mcp_call(token, tool["name"], args), 3000)}
            except fs.FlagsmithError as e:
                return {"error": tools_agent.refused(tool["name"], e)}
        if MODE.get() in ("ask", "watch", "schedule"):
            return {"error": f"{tool['name']} changes Flagsmith; under `fs {MODE.get()}` only reads run. Tell the person to use `fs do`."}
        return await _schema_card(me, token, tool, a.get("arguments") or {}, _recent_words(me))
    return {"error": f"unknown tool {name}"}


# ---------------- the loop ----------------

CLAIM = re.compile(r"\b(i(?:'ve| have)?\s+(?:turned|switched|enabled|disabled|set|changed|updated|created|deleted|archived|"
                   r"rolled|applied|made)|(?:is|are|has been|have been|was|were)\s+(?:now\s+)?(?:turned|switched|enabled|disabled|"
                   r"set|changed|updated|created|deleted|archived|live|on|off)\b|\bdone\b)", re.I)


def _card_facts(card_ids: list[int]) -> str:
    """What the cards from this turn really are: nothing has changed until someone applies or approves them."""
    lines = []
    for cid in card_ids:
        c = store.card(cid)
        if not c:
            continue
        if c["status"] == "executed":
            lines.append(f"Done: {c['summary']}.")
        elif c["needs"] == "self":
            lines.append(f"Card #{cid} is ready: {c['summary']}. Nothing changes until you press Apply.")
        else:
            top = (c["candidates"] or [{}])[0]
            lines.append(f"Card #{cid}: {c['summary']}. You can't make this change yourself, so it needs approval"
                         + (f"; I suggest {top['name'].split()[0]} ({', '.join(top.get('why', [])[:2])})." if top.get("name") else "."))
    return "\n".join(lines)


def _clean(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()
    parts = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
    while len(parts) > 1 and re.match(r"(okay|ok|alright|hmm|let me|let's see|so,? the user|the user)\b", parts[0].strip(), re.I):
        parts.pop(0)
    return "\n\n".join(parts).strip()


EXPERIMENT_WATCH = ("Flagsmith shows a likely winner (95% or more chance to be best), every variation reaches enough users "
                    "for results, traffic stops splitting as configured, or the experiment ends")


async def _watch_changes(me: str, token: str, a: dict) -> dict:
    """An event watch: checked against Flagsmith and the person's own words, then saved. No model runs when it fires."""
    from .watch import engine
    words = USER_TEXT.get()
    spec = {"kinds": [k for k in a.get("kinds") or [] if k in _events.KINDS],
            "actions": [x for x in a.get("actions") or [] if x in _events.ACTIONS] or None}
    flags = [f["name"] for f in await fs.flags(token, fs.prod())]
    segs = [x["name"] for x in await fs.segments(token)]
    checks = {"feature": (a.get("flag"), flags), "segment": (a.get("segment"), segs), "environment": (a.get("environment"), list(fs.ENVS))}
    for field, (val, known) in checks.items():
        if not val:
            continue
        hit = next((k for k in known if k.lower() == str(val).lower()), None)
        if not hit:
            return {"error": f"there's no {field} called {val} in Flagsmith; ask which one (known: {', '.join(known[:12])})"}
        said = field == "environment" and fs.env_from_text(words) == hit
        if not said and not experiments._in_words(hit, words):
            continue                                  # the model added a filter the person didn't ask for: leave it out
        spec[field] = hit
    for field in ("identity", "author", "experiment", "pipeline", "status"):
        if a.get(field) and experiments._in_words(str(a[field]), words):
            spec[field] = a[field]
    if a.get("not_me"):
        spec["not_me"] = True
    if not spec["kinds"] and not any(spec.get(k) for k in ("feature", "segment", "experiment", "pipeline")):
        return {"error": "what should I watch for? ask them (e.g. a flag, a segment, experiments, change requests, sign-ins)"}
    found, exp, until = watcher_agent.parse_duration(words, scheduler.tz_of(me))
    if not found:
        return {"error": "the person didn't say for how long; ask them (e.g. today, the next 2 days, a week, until they say stop)"}
    msg = await create_event_watch(me, token, spec, words, exp, until)
    return {"posted": [msg]}


async def create_event_watch(me: str, token: str, spec: dict, words: str, exp: float | None, until: str) -> str:
    from .watch import engine
    label = engine.describe_spec(spec)
    wid = engine.create(me, fs.PID, spec, label, words, exp)
    LAST_WATCH[me] = (f"e{wid}", label, spec.get("feature"))
    await engine.prime(me, token, spec)
    with engine.conn() as c:
        live = c.execute("SELECT COUNT(*) FROM fs_events").fetchone()[0] > 0
    msg = (f"🔔 Watching #e{wid} {until}: {label}. Flagsmith tells me the moment it happens; I'll say what changed and who did it. "
           f"Say “stop watching #e{wid}” to end it." + ("" if live else
           "\n⚠ Flagsmith isn't sending me its change feed yet: an organisation admin needs to connect it once "
           "(python scripts/connect_audit_webhook.py)."))
    store.add_message(me, "self", "assistant", msg)
    return msg


def _recent_words(me: str) -> str:
    """The person's own words this turn and the last few (so answers to a question count)."""
    return (" ".join(m["content"] for m in store.messages(me, "self", limit=8) if m["role"] == "user") + " " + USER_TEXT.get())[-1500:]


async def _schema_card(me: str, token: str, tool: dict, args: dict, words: str) -> dict:
    """Any Flagsmith write, checked against its own schema: a readable card, or one question for what's missing."""
    from . import schema_cards
    try:
        ready = await schema_cards.prepare(token, tool, args, words)
    except schema_cards.NeedsInfo as q:
        schema_cards.remember(me, tool, args, words, q.field)
        store.add_message(me, "self", "assistant", str(q) + (f"\n⟨options:{'|'.join(q.options[:8])}⟩" if q.options else ""))
        return {"asked": str(q)}
    except fs.FlagsmithError as e:
        return {"error": tools_agent.refused(tool["name"], e)}
    cid = schema_cards.card(me, tool, ready, USER_TEXT.get())
    return {"card": cid, "status": "waiting for the person to press Apply"}


LAST_WATCH: dict[str, tuple] = {}              # person -> (watch ref, label, flag it's about or None) just created


def _without_read_window(text: str) -> str:
    """"…has no reads for 3 days" is how long apps haven't read the flag, not how long to watch."""
    return re.sub(r"\b(no|zero|0) (app )?reads?\s+(for|in)\s+(the\s+)?(last\s+)?\d+\s*days?|\bno reads? in\s+\d+\s*days?", " ", text, flags=re.I)


def _span(v: str) -> str:
    """Validity words as a duration phrase: "2 days" → "for 2 days", "tonight" → "until tonight"."""
    v = (v or "").strip()
    if re.match(r"(for|until|today)\b", v, re.I):
        return v
    return ("until " if re.match(r"(tonight|the end|end of|monday|tuesday|wednesday|thursday|friday|saturday|sunday|tomorrow)", v, re.I)
            else "for ") + v
PENDING_PA: dict[str, dict] = {}                # person -> a watch-with-action waiting for "how long is the pre-approval valid?"


async def _attach_preapproval(me: str, token: str, perms: dict, action: dict, valid_until: float, runs: int, text: str) -> None:
    from . import preapproved
    ref, label, flag = LAST_WATCH.get(me, (None, None, None))
    if not ref:
        return
    if not action.get("flag") and flag:            # "archive it": the flag this watch is about
        action = {**action, "flag": flag}
    try:
        cid = preapproved.card(me, perms, ref, label, action, valid_until, runs, text)
    except ValueError as e:
        store.add_message(me, "self", "assistant", str(e))
        return
    c = store.card(cid)
    store.add_message(me, "self", "assistant",
                      ("Approve it up front, and it runs on its own when the watch fires, until it expires."
                       if c["needs"] == "self" else
                       "You can't make that change yourself, so someone who can has to pre-approve it. Send it to them."), card=cid)


WATCH_WORDS = re.compile(r"\b(watch|notify me|alert me|ping me|warn me|keep an eye|(let me know|tell me|message me) (if|when|whenever|as soon as))\b", re.I)


async def quick_watch(me: str, token: str, text: str, perms: dict | None = None) -> bool:
    """A clear watch request becomes a watch without the model (instant, and no misread kinds). True if handled.
    "…, archive it, pre-approved for 2 days" also attaches a pre-approved action (a card someone approves up front)."""
    from . import preapproved
    from .watch import compiler
    if not (MODE.get() == "watch" or WATCH_WORDS.search(text)):
        return False
    watch_words, action, validity = preapproved.split(text)
    if action:
        tz = scheduler.tz_of(me)
        found, valid_until, vlabel = watcher_agent.parse_duration(_span(validity) if validity else "", tz)
        if not found or not valid_until:
            PENDING_PA[me] = {"text": text, "ts": time.time()}
            followups._say(me, "How long should the pre-approval stay valid? After that it never runs on its own.",
                           ["until tonight", "for 24 hours", "for 2 days", "for a week"])
            return True
        rm = re.search(r"\b(?:at most|up to)\s+(\d+)\s+times?\b|\b(every time|each time)\b", text, re.I)
        runs = int(rm.group(1)) if rm and rm.group(1) else (10 if rm else 1)
        wf, _e, _l = watcher_agent.parse_duration(_without_read_window(watch_words), tz)
        if not wf:                                # the watch lasts as long as its pre-approval
            watch_words = f"{watch_words} until {time.strftime('%A', time.localtime(valid_until)).lower()}" \
                if valid_until - time.time() > 86400 else f"{watch_words} today"
            if valid_until - time.time() > 6 * 86400:
                watch_words = watch_words.rsplit(" until ", 1)[0] + " for a week"
        LAST_WATCH.pop(me, None)
        handled = await quick_watch(me, token, watch_words, perms)
        if handled and LAST_WATCH.get(me):
            await _attach_preapproval(me, token, perms or {}, action, valid_until, runs, text)
        return handled
    low = text.lower().strip()
    if re.match(r"(please\s+)?(turn|switch|toggle|enable|disable|set|create|delete|archive|roll|run|start|show|schedule)\b", low) \
            or re.search(r"\b(and|then)\s+(then\s+)?(watch|tell me|notify|alert|keep an eye)", low):
        return False                  # a change plus a watch ("turn it on and watch it"): the agent does both, in order
    flags = [f["name"] for f in await fs.flags(token, fs.prod())]
    segs = [x["name"] for x in await fs.segments(token)]
    spec = compiler.compile_words(text, flags, segs, team.PEOPLE)
    if not spec:
        return False
    if spec.get("read"):                         # stale flags: a polled read watch, alerts once per newly stale flag
        from . import fs_reads
        call = await fs_reads.resolve(token, spec["read"], {k: v for k, v in spec.items() if k != "read"})
        a = call["args"]
        label = (f"{a['flag']} has no app reads for {a['days']} days" if a.get("flag") else
                 f"flags going stale (no app reads for {a['days']} days)" if spec["read"] == "fs:stale_flags" else
                 f"experiments with a winner (≥{int(float(a.get('threshold', 0.95)) * 100)}% chance to win)"
                 if spec["read"] == "fs:experiment_winners" else fs_reads.DERIVED[spec["read"]][0])
        found, exp, until = watcher_agent.parse_duration(_without_read_window(text), scheduler.tz_of(me))
        if not found:
            followups.OFFERS[me] = {"type": "watch", "label": label, "call": call, "when": "", "words": text,
                                    "awaiting": "duration", "ts": time.time()}
            followups._say(me, f"For how long should I watch {label}?", ["for a week", "for a month", "until I say stop"])
            return True
        store.add_message(me, "self", "assistant", await watcher_agent.create_read(me, token, call, label, "", exp, until, text))
        with watcher_agent.conn() as c:
            LAST_WATCH[me] = (str(c.execute("SELECT MAX(id) FROM watchers WHERE owner=?", (me,)).fetchone()[0]), label,
                              call["args"].get("flag") or None)
        return True
    if await _ask_which(me, token, spec, text):
        return True
    found, exp, until = watcher_agent.parse_duration(text, scheduler.tz_of(me))
    if not found:
        followups.ask_duration(me, spec, text)
        return True
    await create_event_watch(me, token, spec, text, exp, until)
    return True


NAMED_KINDS = {"experiment": "experiment", "segment": "segment", "metric": "metric", "release_pipeline": "pipeline",
               "change_request": "change_request"}


async def _ask_which(me: str, token: str, spec: dict, text: str) -> bool:
    """ "Watch for an experiment" names no experiment, and doesn't say "any": ask which, with the real ones."""
    low = text.lower()
    kinds = spec.get("kinds") or []
    if len(kinds) != 1 or kinds[0] not in NAMED_KINDS or spec.get(NAMED_KINDS[kinds[0]]):
        return False
    noun = kinds[0].replace("release_", "").replace("_", " ")
    if re.search(r"\b(any|anyone|anybody|someone|somebody|every|all)\b", low) or \
            not re.search(rf"\b(a|an|the|my|this|that|one)\s+(\w+\s+)?{noun.split()[0]}", low):
        return False
    choices: dict[str, dict] = {}
    try:
        if kinds[0] == "experiment":
            for env in fs.ENVS:
                try:
                    for e in await experiments.experiments(token, env):
                        choices[e["name"]] = {"env": env, "id": e["id"]}
                except fs.FlagsmithError:
                    continue                   # experiments are admin-only per environment
        elif kinds[0] == "segment":
            choices = {x["name"]: {} for x in await fs.segments(token)}
        elif kinds[0] == "metric":
            for env in fs.ENVS:
                try:
                    choices.update({m["name"]: {"env": env} for m in await experiments.metrics(token, env)})
                except fs.FlagsmithError:
                    continue
    except Exception:
        choices = {}
    followups.ask_target(me, spec, text, kinds[0], NAMED_KINDS[kinds[0]], choices)
    return True


CHANGE_WORDS = re.compile(r"\b(turn|switch|toggle|enable|disable|set|change|create|delete|archive|roll ?out|run an? (experiment|a/b)|"
                          r"start|stop|add|remove)\b", re.I)


def _point_to_do(text: str, reply: str) -> str:
    """Under `fs ask` nothing changes Flagsmith: a change request always ends with the exact command that would do it."""
    if MODE.get() == "ask" and CHANGE_WORDS.search(text) and "fs do" not in reply:
        return reply + f"\n\n`fs ask` only reads. To make that change: fs do \"{text}\""
    return reply


def _as_reads(name: str, a: dict) -> list[dict]:
    """The Flagsmith MCP reads behind an agent tool call, so a question can become a scheduled summary."""
    if name == "flagsmith" and a.get("tool", "").startswith(("list_", "get_")):
        return [{"tool": a["tool"], "args": a.get("arguments") or {}}]
    envs = [a["environment"]] if a.get("environment") in fs.ENVS else list(fs.ENVS)
    if name in ("get_flags", "get_flag"):
        return [{"tool": "list_project_features", "args": {"project_pk": fs.PID, "environment": fs.ENVS[e]["id"]}} for e in envs]
    if name == "experiment_results":
        return [{"tool": "list_experiments", "args": {"environment_api_key": fs.ENVS[e]["key"]}} for e in envs]
    return []


async def handle(me: str, token: str, perms: dict, text: str) -> None:
    """One message from the person, handled end to end by the model with tools."""
    from . import progress
    t0 = time.time()
    USER_TEXT.set(text)
    if await followups.handle(me, token, perms, text):
        return
    from . import schema_cards
    pending = await schema_cards.answer(me, token, text)
    if pending:                                # the answer to a question a Flagsmith write asked: same call, checked again
        await _schema_card(me, token, pending["tool"], pending["args"], pending["words"])
        return
    pend = PENDING_PA.pop(me, None)
    if pend and time.time() - pend["ts"] < 1800 and watcher_agent.parse_duration(_span(text), scheduler.tz_of(me))[0]:
        await quick_watch(me, token, f"{pend['text']}, pre-approved {_span(text)}", perms)
        return
    if await quick_watch(me, token, text, perms):
        return
    m = re.search(r"\b(?:stop|cancel|end)\s+watch\w*\s*#?e(\d+)", text, re.I)
    if m:
        from .watch import engine
        store.add_message(me, "self", "assistant", f"Stopped watch #e{m.group(1)}." if engine.stop(me, int(m.group(1))) else "No such watch.")
        return
    progress.set(me, progress.label("snapshot"))
    snap = await snapshot(me, token, perms)
    # the conversation as plain user/assistant turns (cards are summarised in the snapshot, so the model can't parrot them)
    history = [m for m in brain.history(me, CONTEXT["model_history_messages"]) if not m["content"].startswith("[card #")][:-1]
    # order for speed: the unchanging part first (rules; the tools are sent alongside), then the conversation so far,
    # then the live snapshot and the new message. The model reuses everything up to the first change from last turn.
    msgs = ([{"role": "system", "content": RULES}] + history +
            [{"role": "system", "content": "Live state right now:\n" + snap + ("\n" + VERB_NOTE[MODE.get()] if MODE.get() in VERB_NOTE else "")},
             {"role": "user", "content": text}])
    noted, posted_any, cards, loaded, used_reads, used_tools, nudged = set(), False, [], set(), [], [], False
    tools = tools_now()
    for step in range(int(AGENT["max_steps"])):
        progress.set(me, progress.label("thinking"))
        r = await llm.chat(msgs, tools, temperature=0.2)
        calls = r["tool_calls"]
        if not calls and not nudged:
            said = _clean(r["content"] or "")
            acted = {n for n in used_tools}
            # one retry when the model went silent, or answered instead of doing what the verb is for
            why = ("You didn't answer. Use your tools to find the answer in Flagsmith, then answer." if not said and step == 0 else
                   "You haven't set anything up yet. Call watch now (ask only if they didn't say for how long)."
                   if MODE.get() == "watch" and "watch" not in acted and not said.rstrip().endswith("?") else
                   "You haven't set anything up yet. Call schedule now (ask only if they didn't say when)."
                   if MODE.get() == "schedule" and "schedule" not in acted and not said.rstrip().endswith("?") else None)
            if why:
                nudged = True
                msgs += ([{"role": "assistant", "content": said}] if said else []) + [{"role": "user", "content": why}]
                continue
        if not calls:
            reply = _clean(r["content"])

            if reply and not cards and re.search(r"\b(prepared|created|made|sent)\b.{0,40}\bcard\b|\bcard\b.{0,30}\b(prepared|sent|waiting)", reply, re.I):
                # it talks about a card it didn't make this turn: point at the real one, or say nothing was made
                mine, _inbox = store.cards_for(me)
                open_ = [c for c in mine if c["status"] in ("proposed", "sent") and c["spec"].get("flag") and c["spec"]["flag"] in text]
                reply = (f"That's already waiting as card #{open_[0]['id']}: {open_[0]['summary']} ({open_[0]['status']}). "
                         "Apply or send that one, or cancel it if you want a new one." if open_ else
                         "I didn't make a card for that. Could you say it again with the flag and environment?")
            pending = [c for c in cards if (store.card(c) or {}).get("status") != "executed"]
            if reply and pending and CLAIM.search(reply):
                # the model said something happened that hasn't: replace it with what the cards really are
                facts = _card_facts(cards)
                other = [ln for ln in re.split(r"(?<=[.!?])\s+", reply) if not CLAIM.search(ln)]
                reply = facts + ("\n" + " ".join(other) if other else "")
            if reply:
                store.add_message(me, "self", "assistant", _point_to_do(text, reply))
                if used_reads and not cards and MODE.get() in ("ask", ""):
                    seen = {}
                    for rd in used_reads:
                        seen.setdefault(json.dumps(rd, sort_keys=True), rd)
                    followups.offer_summary(me, text[:60], list(seen.values())[:4], text)
            elif cards:
                store.add_message(me, "self", "assistant", _card_facts(cards))
            elif step > 0 and not posted_any:      # it used tools but didn't say anything: answer from their results
                found = [m["content"] for m in msgs if m.get("role") == "tool"][-3:]
                out = await llm.json("Answer the person's message in 1-4 short plain sentences using only these Flagsmith "
                                     "results. If they show nothing, say so. JSON {reply}.",
                                     f"Message: {text}\nResults: {' | '.join(found)[:3500]}",
                                     {"type": "object", "required": ["reply"], "properties": {"reply": {"type": "string"}}})
                store.add_message(me, "self", "assistant", _point_to_do(text, _clean((out or {}).get("reply", "")) or "I couldn't find anything for that."))
            elif not posted_any:
                store.add_message(me, "self", "assistant", "Sorry, I didn't get that. Could you say it another way?")
            return
        msgs.append(r["message"])
        for c in calls:                       # show which part of the agent handled it, once per kind
            title = TITLES.get(c["name"])
            if title and title not in noted:
                noted.add(title)
                orchestrator.note(me, title)
        progress.set(me, " · ".join(dict.fromkeys(progress.label(c["name"], c["arguments"]) for c in calls)))
        reads = [c for c in calls if c["name"] in READS]
        writes = [c for c in calls if c["name"] not in READS]
        results = {}
        if reads:                              # independent reads in parallel
            outs = await asyncio.gather(*(run_tool(me, token, perms, c["name"], c["arguments"] or {}) for c in reads),
                                        return_exceptions=True)
            results.update({c["id"]: o for c, o in zip(reads, outs)})
        for c in writes:                       # anything with side effects: one at a time, in order
            try:
                results[c["id"]] = await run_tool(me, token, perms, c["name"], c["arguments"] or {})
            except Exception as e:   # tell the model, let it recover or explain
                results[c["id"]] = e
        step_errors = False
        for c in calls:
            o = results[c["id"]]
            if isinstance(o, Exception):
                o = {"error": f"{type(o).__name__}: {str(o)[:200]}"}
            if o.get("posted") or o.get("card") or o.get("asked"):
                posted_any = True                  # the tool already said something to the person
            if o.get("card"):
                cards.append(int(o["card"]))
            if o.get("error"):
                step_errors = True
            if not o.get("error"):
                used_reads += _as_reads(c["name"], c["arguments"] or {})
                used_tools.append(c["name"])
            fresh = [k for k in _skills.for_tool(c["name"], c["arguments"] or {}) if k["name"] not in loaded]
            if fresh:                          # progressive disclosure: an area's guidance arrives with its first tool result
                loaded.update(k["name"] for k in fresh)
                o = {**o, "guidance": "\n".join(f"[{k['name']}]\n{k['body']}" for k in fresh)}
            msgs.append({"role": "tool", "tool_call_id": c["id"], "name": c["name"], "content": json.dumps(o, default=str)[:5000]})
        # speed: if every tool this step already reported what happened (a card, a watch, a plan…) and the person asked
        # for one thing, show that instead of asking the model to rephrase it (saves a whole model call)
        single = not re.search(r"\b(and|then|also|plus|after that)\b|,", text, re.I)
        if single and not step_errors and calls and all(c["name"] in SELF_DESCRIBING for c in calls):
            if cards and not any(c["name"] in ("find_stale_flags",) for c in calls):
                store.add_message(me, "self", "assistant", _card_facts(cards))
            elif not posted_any:
                done = [json.loads(m["content"]) for m in msgs if m.get("role") == "tool"][-len(calls):]
                store.add_message(me, "self", "assistant", "; ".join(str(d.get("saved") or d.get("reassigned") or d.get("sent_to") or "Done")
                                                                    for d in done))
            return
    store.add_message(me, "self", "assistant", "I've done what I could in this turn; tell me if you want me to keep going.")


async def resume_after_approval(owner: str, card_id: int, get_auth) -> None:
    """A card was approved: run the follow-ups the agent saved for it."""
    with store.conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS followups (id INTEGER PRIMARY KEY, owner TEXT, card INTEGER, next_step TEXT, done INTEGER DEFAULT 0)")
        rows = [dict(r) for r in c.execute("SELECT * FROM followups WHERE card=? AND done=0", (card_id,))]
        c.execute("UPDATE followups SET done=1 WHERE card=?", (card_id,))
    auth = get_auth(owner)
    fs.use_workspace((auth or {}).get("ws"))   # run in that person's project
    if not rows or not auth:
        return
    from . import obo
    async with fs.turn(auth["token"]), obo.grant(owner, "agent", ["read"], ttl=900, card=card_id, reason="follow-up after approval"):
        for r in rows:
            await handle(owner, auth["token"], auth["perms"],
                         f"(Card #{card_id} was just approved and is live.) Now do what I asked for afterwards: {r['next_step']}")
