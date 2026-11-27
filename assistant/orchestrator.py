"""The orchestrator: one per person. Understands the request, routes it to the right agent, asks when unclear.

    message ─► route(): rules first, then the local model (strict JSON) ─► agent
        change     flag changes (cards)                    gateway: read + flag-state writes
        scheduler  anything at a later time                gateway: read + writes, run later
        insights   status, lifecycle, digest, who/what     gateway: read-only
        cleanup    stale flags -> archive cards            gateway: read + update_feature
        delegation who should approve, talk to others      gateway: no Flagsmith tools
"""
from __future__ import annotations

import json
import re

import httpx

from . import people
from . import answers, brain, chat_agent, llm, create_agent, guard_agent, tools_agent, flagsmith as fs, gateway, scheduler, scheduler_agent, store, team, watcher_agent, workflow_agent

ROUTE_SCHEMA = {"type": "object", "required": ["agent"], "properties": {
    "agent": {"type": "string", "enum": ["chat", "tools", "change", "scheduler", "insights", "cleanup", "delegation", "watcher", "workflow", "unclear"]}}}
CHOICES = {"Change a flag": "change", "Schedule something": "scheduler", "Roll something out step by step": "workflow",
           "Watch a flag for changes": "watcher", "Get a report": "insights", "Clean up stale flags": "cleanup",
           "Ask someone to approve": "delegation"}
PENDING: dict[str, str] = {}     # owner -> original text we asked "which kind?" about


def note(me: str, agent: str):
    store.add_message(me, "self", "system", f"→ {gateway.AGENTS[agent]['title']}")


SMALL_TALK = re.compile(r"^\W*(hi+|hey+|hello+|yo|hiya|sup|gm|good (morning|afternoon|evening|night)|thanks?( you)?|thx|ty|cool|ok(ay)?|nice|great|"
                        r"how are (you|u)|how's it going|what'?s up|wassup|who are you|what are you|what can (you|u) do|how can (you|u) help|help|"
                        r"(you|u) are (so )?wrong|(you|u)'?re wrong|that'?s wrong|wrong|"
                        r"wait|hold on|nvm|never ?mind|lol|haha|bye|see (you|ya))\b", re.I)
# words that show a request is really about one of the working agents (used to double-check the model's routing)
TOPIC = re.compile(r"\b(flag|flags|feature|on|off|enable|disable|turn|set|segment|beta|staff|users?|prod|production|dev|development|"
                   r"schedule|tomorrow|tonight|every|daily|weekly|at \d|watch|notify|alert|tell me|roll ?out|rollout|stale|archive|"
                   r"clean|approve|approval|on.?call|report|status|lifecycle|digest|permission|checkout|banner|dark|search)\b", re.I)


def rule_route(text: str, tz) -> str | None:
    low = text.lower()
    if SMALL_TALK.match(low) and len(low.split()) <= 6 and not TOPIC.search(low):
        return "chat"
    if re.search(r"\b(tell|notify|alert|ping|let)\b.*\b(me|us)\b.*\b(if|when|whenever)\b|\b(keep an eye|watch(?:ing)?)\b|\b(stop|cancel) watch", low):
        return "watcher"
    if workflow_agent.is_workflow(text) or re.search(r"\b(pause|resume|cancel|stop)\b\s+(workflow|rollout)|\b(workflows?|rollouts?)\b.*\b(status|show|list)|\bmy (workflows|rollouts)\b", low):
        return "workflow"
    if scheduler_agent.is_scheduling(text, tz) or re.search(r"(what'?s|what is|show|list|my)\b.*\b(scheduled|schedules)\b|\b(cancel|delete) (schedule|job)", low):
        return "scheduler"
    if re.search(r"\b(segments?|organi[sz]ations?|orgs?|invites?|invitations?|groups?|roles?|experiments?|metrics?|change ?requests?|"
                 r"versions?|release pipelines?|pipelines?|multivariate|variants?|variations?|code references?|health events?|projects?|"
                 r"evaluations?|exposures?)\b", low) and not re.search(r"\b(turn|switch|enable|disable|for (the )?(beta|staff))\b", low):
        return "tools"
    if re.search(r"\b(stale|unused|clean ?up|archive|old flags)\b", low):
        return "cleanup"
    if re.search(r"\b(turn|switch|flip|toggle|enable|disable|set|roll ?out|override|launch|kill)\b|\b(get|make)\b.*\b(going|live|on)\b", low):
        return "change"
    if re.search(r"\b(who|ask|approve|approver|on.?call|request|requests)\b", low):
        return "delegation" if re.search(r"\b(who can|who should|approver|ask \w+ to)\b", low) else "insights"
    if re.search(r"\b(status|state|show|list|report|lifecycle|digest|summary|summari[sz]e|what changed|permission|what can i)\b|\b(which|what|all|my) flags\b|\bflags (are|in|on)\b", low):
        return "insights"
    return None


def react(text: str) -> str:
    """The instant reaction on the person's message, before any agent runs (like a person tapping an emoji)."""
    low = text.lower().strip()
    if re.match(r"^\W*(thanks?|thank you|thx|ty|tysm|appreciate)", low):
        return "❤️"
    if re.match(r"^\W*(lol|haha|lmao|😂)", low):
        return "😂"
    if re.match(r"^\W*(how are (you|u)|how's it going|what'?s up|wassup)", low):
        return "😊"
    if re.match(r"^\W*(hi+|hey+|hello+|yo|hiya|gm|good (morning|afternoon|evening))\b", low) and len(low.split()) <= 4:
        return "👋"
    if re.match(r"^\W*(bye|see (you|ya)|good ?night|gn)\b", low):
        return "👋"
    return "👀"          # working on it; becomes ✅ when done


async def model_route(text: str) -> str:
    out = await llm.json("Route a request about Flagsmith feature flags to one agent: change (change a flag now), scheduler "
                              "(one change at a later or recurring time), workflow (a gradual rollout in several steps), watcher "
                              "(notify me when something changes), chat (greetings, small talk, thanks, questions about you), tools (anything else in Flagsmith: segments, environments, projects, organisations, invites, groups, roles, experiments, metrics, change requests, versions, release pipelines, multivariate options), insights (questions, status, reports), cleanup (stale or "
                              "old flags), delegation (who can approve / ask a person), unclear (none of these or too vague).", text, ROUTE_SCHEMA)
    return (out or {}).get("agent", "unclear")


async def handle(me: str, token: str, perms: dict, text: str) -> None:
    """Model-first: the agent loop understands the message and uses tools. The rules below are only a fallback
    for when the model is unreachable (config [agent] mode = "rules" forces them)."""
    from . import agent, llm
    if text.strip().lower() in ("continue", "stop") and me in workflow_agent.PENDING:   # a button answer, not language
        async with gateway.acting_as("workflow"):
            await workflow_agent.handle(me, token, perms, text)
        return
    if agent.AGENT.get("mode", "model") == "model":
        try:
            await agent.handle(me, token, perms, text)
            return
        except llm.LLMError as e:
            print("agent unavailable, using the fallback:", e, flush=True)
    await handle_rules(me, token, perms, text)


async def handle_rules(me: str, token: str, perms: dict, text: str) -> None:
    tz = scheduler.tz_of(me)
    low = text.lower().strip()
    if text.strip().lower() in ("continue", "stop") and me in workflow_agent.PENDING:   # answer to a paused workflow
        async with gateway.acting_as("workflow"):
            await workflow_agent.handle(me, token, perms, text)
        return
    if me in create_agent.PENDING:                            # answer to "what should the new flag be called?"
        note(me, "change")
        async with gateway.acting_as("change"):
            if await create_agent.answer(me, token, perms, text):
                return
    if me in watcher_agent.PENDING:                           # answer to a Watcher question
        async with gateway.acting_as("watcher"):
            if await watcher_agent.answer(me, token, text):
                return
    if me in PENDING and text.strip() in CHOICES:            # answer to "what kind of thing?"
        agent, text = CHOICES[text.strip()], PENDING.pop(me)
    else:
        PENDING.pop(me, None)
        m = re.match(r"remember(?: for the team)?(?: that)?\s+(.+)", low)
        if m:
            store.remember(me, text.split(maxsplit=1)[1], "team" if "for the team" in low else "personal")
            store.add_message(me, "self", "assistant", "Noted. I'll use it when explaining changes" + (" (shared with the team)." if "for the team" in low else "."))
            return
        names = await flag_names(token)
        rewritten = answers.followup(me, text, names)       # "what about prod?", "turn the second one on", "turn it off"
        if rewritten != text:
            store.add_message(me, "self", "system", f"↳ “{rewritten}”")
            text, low = rewritten, rewritten.lower()
        canon = answers.canonical(text, names)
        if canon != text:
            text, low = canon, canon.lower()
        agent = "guard" if guard_agent.is_guard(text) else "create" if create_agent.is_create(text) else None
        if not agent and re.search(r"\d{1,3}\s*%", text):   # "show one_page to 30% of users": a multivariate split
            variations = {v: f["name"] for f in await fs.flags(token, fs.prod()) for v in f.get("variations", [])}
            hit = next((v for v in variations if v.lower() in low), None)
            if hit or any(n in low and any(f["name"] == n and f.get("variations") for f in await fs.flags(token, fs.prod())) for n in names):
                if hit and variations[hit] not in low:
                    text, low = f"{text} ({variations[hit]})", f"{low} ({variations[hit]})"
                agent = "change"
        if not agent and re.search(r"\b(envir\w*|envs?|access|permissions?|allowed)\b", low) and (answers.is_question(text) or "?" in text):
            agent = "insights"
        if not agent and answers.SAFETY.search(text) or (answers.is_question(text) and answers.find_flags(text, names)
                                           and not re.search(r"\b(schedul|watch|who can|approve)", low)):
            agent = "insights"
        agent = agent or rule_route(text, tz)
        if not agent:
            agent = await model_route(text)
            # the small model guesses; only send it to a working agent if the text is about flags at all
            if agent not in ("chat", "unclear") and not (TOPIC.search(text) or any(n in low for n in names)):
                agent = "chat"
    if agent == "guard":
        note(me, "guard")
        async with gateway.acting_as("guard"):
            await guard_agent.handle(me, token, perms, text, names, propose_guard)
        return
    if agent == "create":
        note(me, "change")
        async with gateway.acting_as("change"):
            await create_agent.handle(me, token, perms, text)
        return
    if agent == "tools":
        note(me, "tools")
        async with gateway.acting_as("tools"):
            await tools_agent.handle(me, token, perms, text)
        return
    if agent == "chat":
        async with gateway.acting_as("chat"):
            await chat_agent.converse(me, token, perms, text)
        return
    if agent == "unclear":
        PENDING[me] = text
        store.add_message(me, "self", "assistant", "I'm not sure what you'd like. Is it one of these?\n⟨options:" + "|".join(CHOICES) + "⟩")
        return
    note(me, agent)
    if agent == "scheduler":
        async with gateway.acting_as("scheduler"):
            await scheduler_agent.handle(me, token, perms, text, via_assistant=True)
    elif agent == "change":
        async with gateway.acting_as("change"):
            await brain.respond_change(me, token, perms, text)
        hits = answers.find_flags(text, await flag_names(token))
        if len(hits) == 1:
            answers.remember(me, flag=hits[0], env=answers.env_in(text), text=text)
    elif agent == "cleanup":
        async with gateway.acting_as("cleanup"):
            with scheduler.output_to("self"):
                await scheduler.run_one({"id": 0, "owner": me, "task": "stale_flags", "params": {}, "executor": me},
                                        lambda _o: {"token": token, "perms": perms}, brain.propose)
    elif agent == "insights":
        async with gateway.acting_as("insights"):
            await insights(me, token, perms, text)
    elif agent == "delegation":
        async with gateway.acting_as("delegation"):
            await delegation(me, text)
    elif agent == "watcher":
        async with gateway.acting_as("watcher"):
            await watcher_agent.handle(me, token, perms, text)
    elif agent == "workflow":
        async with gateway.acting_as("workflow"):
            await workflow_agent.handle(me, token, perms, text)


async def propose_guard(me: str, token: str, perms: dict, spec: dict, summary: str, reason: str) -> None:
    """A guard card: approved once, up front, by someone who could make the change themselves."""
    from . import changes
    ok = changes.allowed(perms, spec)
    cands = [] if ok else team.rank_approvers(spec["env"], spec["flag"], me, store.directory(), people.presence(), store.pending_counts())
    g = spec["guard"]
    impact = {"audience": f"{spec['flag']} in {spec['env']}, only if the guard trips", "now": "unchanged",
              "after": f"{'off' if spec['action'] == 'turn_off' else 'on'} automatically if {g['metric']} goes {g['op']} {g['threshold']:g}%",
              "reach": f"checked every 30 s, {g['until']}", "journey": None, "existing_overrides": [],
              "notes": [guard_agent.METRICS.get(g["metric"], "")], "source": "Harbor events (metric) + Flagsmith (the switch)"}
    cid = store.create_card(me, spec, summary, impact, "self" if ok else "approval", cands, reason)
    store.add_message(me, "self", "card", "", card=cid)
    store.add_message(me, "self", "assistant",
                      "Approve it once and I'll act on my own the moment the number breaks the threshold, then tell you."
                      if ok else f"You can't switch {spec['flag']} in {spec['env']} yourself, so this needs a pre-approval from someone "
                                 f"who can. I suggest {cands[0]['name'].split()[0]} ({', '.join(cands[0]['why'])})." if cands else
                      "Nobody on the team can switch this flag, so nobody can pre-approve it.")


async def flag_names(token: str) -> list[str]:
    try:
        return [f["name"] for f in await fs.flags(token, fs.prod())]
    except Exception:
        return []


async def insights(me: str, token: str, perms: dict, text: str) -> None:
    low = text.lower()
    say = lambda t: store.add_message(me, "self", "assistant", t)
    names = await flag_names(token)
    if answers.SAFETY.search(text):
        say(await answers.safety(me, token, text, names))
        return
    if answers.is_question(text):
        a = await answers.flag_question(me, token, text, names)
        if a:
            say(a)
            return
    if re.search(r"on.?call", low):
        say("On call now, per the team rota: " + (", ".join(team.name(k) for k in team.on_call_now()) or "nobody")
            + "\n(No on-call tool is connected yet, so this is the schedule in team.toml.)\n"
            + "\n".join(f"• {team.name(k)}: {people.describe(k) or 'not seen yet'}" for k in team.on_call_now()))
    elif re.search(r"permission|what can i|envir\w*|\benvs?\b|access|allowed", low):
        lines = []
        for env in fs.ENVS:
            p = perms.get(env, {})
            if p.get("admin"):
                lines.append(f"• {env}: you're an admin; you can change any flag")
            elif "UPDATE_FEATURE_STATE" in p.get("permissions", []):
                lines.append(f"• {env}: you can change flags")
            elif p.get("permissions"):
                lines.append(f"• {env}: view only; I'll ask someone who can change it")
            else:
                lines.append(f"• {env}: no access")
        pr = perms.get("project", {})
        arch = pr.get("admin") or "CREATE_FEATURE" in pr.get("permissions", [])
        say("You're in the Shipyard project. Environments:\n" + "\n".join(lines)
            + ("\nYou can also archive flags." if arch else "\nArchiving flags needs someone else."))
    elif re.search(r"my requests|requests", low):
        r = await brain.run_tool(me, token, perms, "my_requests", {})
        say("Your recent requests:\n" + ("\n".join(f"• #{x['id']} {x['change']} · {x['status']}" + (f" · {x['approver']}" if x["approver"] else "")
                                                   for x in r["requests"]) or "none"))
    else:
        task = "lifecycle_report" if "lifecycle" in low else "digest" if re.search(r"digest|summary|summari|what changed", low) else "flag_report"
        params = {"environment": fs.env_from_text(low) or fs.prod()}
        if task == "flag_report":
            answers.remember(me, list=[f["name"] for f in await fs.flags(token, params["environment"])], env=params["environment"], text=text)
        with scheduler.output_to("self"):
            await scheduler.run_one({"id": 0, "owner": me, "task": task, "params": params, "executor": me},
                                    lambda _o: {"token": token, "perms": perms}, brain.propose)


async def delegation(me: str, text: str) -> None:
    from . import changes
    low = text.lower()
    env = fs.env_from_text(low) or fs.prod()
    flag = next((w for w in re.findall(r"[a-z_]{4,}", low) if "_" in w), "")
    ranked = team.rank_approvers(env, flag, me, store.directory(), people.presence(), store.pending_counts())
    store.add_message(me, "self", "assistant", f"Who can approve changes in {env}, best first:\n" + "\n".join(
        f"{i + 1}. {r['name']}: {', '.join(r['why'])}" for i, r in enumerate(ranked[:4]))
        + "\nTell me the change (e.g. “turn on dark_mode in Production for staff”) and I'll prepare the request.")
