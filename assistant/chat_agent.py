"""Conversation: greetings, small talk, "what can you do", questions about you or the team.

A real model reply (Ollama), grounded in what this person's assistant knows: who they are, what Flagsmith lets
them do, the flags right now, who's on call, what they asked it to remember and the recent conversation.
Read-only: it never changes anything; for changes it tells the person how to ask.
"""
from __future__ import annotations

import json
import re

import httpx

from . import brain, flagsmith as fs, llm, store, team
from .config import CONTEXT, MEMORY

FALLBACK = ("I'm here. I can change flags, schedule changes, roll things out step by step, watch flags for you, "
            "clean up stale flags and give reports. What would you like?")


async def context(me: str, token: str, perms: dict) -> str:
    p = team.PEOPLE.get(me, {"name": team.name(me), "role": ""})
    lines = [f"You are {p['name'].split()[0]}'s personal Flagsmith assistant at Shipyard. {p['name']} is a {p['role']}."]
    try:
        r = await brain.run_tool(me, token, perms, "my_permissions", {})
        lines.append("What Flagsmith lets them do: " + "; ".join(f"{k}: {v}" for k, v in r.items()))
    except Exception:
        pass
    for env in fs.ENVS:
        try:
            fl = await fs.flags(token, env)
            lines.append(f"Flags in {env}: " + ", ".join(f"{f['name']} ({'on' if f['enabled'] else 'off'}"
                                                         + (f", {f['value']}" if f['value'] not in (None, '') else "") + ")" for f in fl))
        except Exception:
            pass
    lines.append("On call now, per the team rota in team.toml (not a live on-call tool): " + (", ".join(team.name(k) for k in team.on_call_now()) or "nobody"))
    mem = [m["text"] for m in store.memories(me)]
    if mem:
        lines.append("Things they asked you to remember: " + " | ".join(mem[-MEMORY["notes_in_chat"]:]))
    lines.append("You can: change flags (they approve a card; if they lack access you ask the right person's assistant), "
                 "schedule changes or reports for later or on repeat, run step-by-step rollouts with a health check, "
                 "watch a flag or approval requests for a time they choose, clean up stale flags, report status/lifecycle/digests, "
                 "and say who can approve. You never change anything from small talk.")
    lines.append("Answer with JSON {reply}: what you say to them, 1-3 short sentences, warm and plain, like a chat message. Use 'you'. "
                 "Don't describe your reasoning. If they seem to want an action, suggest the exact words to ask with. If the message makes no sense to you, say you didn't catch it and give one example of something they could ask.")
    return "\n".join(lines)


def clean(reply: str) -> str:
    reply = re.sub(r"<think>.*?</think>", "", reply or "", flags=re.S).strip()
    # drop a narrated-reasoning opening paragraph if the model still produced one
    parts = [p for p in re.split(r"\n\s*\n", reply) if p.strip()]
    while parts and re.match(r"(okay|ok|alright|hmm|let me|let's see|so,? the user)\b", parts[0].strip(), re.I) and len(parts) > 1:
        parts.pop(0)
    reply = "\n\n".join(parts).strip()
    if not reply or re.match(r"(okay, let's|let me think|the user (wants|is|asked))", reply, re.I):
        return ""
    return reply


CAPS = re.compile(r"^\W*(what can (you|u) do|how can (you|u) help|how do (you|u) work|what do (you|u) do|what are (you|u) for|help( me)?|what can i (ask|do here))\b", re.I)
WRONG = re.compile(r"\b(wrong|not what i|that'?s not|thats not|you didn'?t|u didn'?t|doesn'?t make sense|makes no sense|not right|incorrect|useless|you'?re not listening)\b", re.I)


def capabilities(me: str, perms: dict) -> str:
    """'What can you do?' answered precisely, from the person's real Flagsmith access (not left to the model)."""
    p = team.PEOPLE.get(me, {"name": team.name(me), "role": ""})
    mine = [e for e in fs.ENVS if perms.get(e, {}).get("admin") or "UPDATE_FEATURE_STATE" in perms.get(e, {}).get("permissions", [])]
    other = [e for e in fs.ENVS if e not in mine]
    access = (f"You can change flags in {' and '.join(mine)} yourself" if mine else "You can't change flags yourself") + (
        f"; for {' and '.join(other)} I'll ask the right person's agent (usually the on-call SRE) and tell you when it's done." if other else ".")
    env = mine[0].lower()[:4] if mine else "dev"
    return (f"I'm your Flagsmith agent, {p['name'].split()[0]}. I work with your own Flagsmith access. {access}\n"
            "Things you can ask me:\n"
            f"• Change a flag: “turn on dark_mode in {env} for staff”\n"
            "• Ask about one: “is dark mode on in prod?”, “is new_checkout safe to roll out?”\n"
            f"• Roll out step by step: “roll out dark_mode in {env}: staff, then everyone, 1 hour apart”\n"
            "• Schedule: “turn off holiday_banner_2025 on Friday at 6pm”, “every day at 9am clean up stale flags”\n"
            "• Watch: “tell me if anyone changes new_checkout in Production for the next 2 days”\n"
            "• Reports and people: “show flags in prod”, “who's on call?”, “who can approve dark_mode in production?”")


async def converse(me: str, token: str, perms: dict, text: str) -> None:
    say = lambda t: store.add_message(me, "self", "assistant", t)
    if CAPS.match(text):
        say(capabilities(me, perms))
        return
    recent = [m for m in store.messages(me, "self", limit=12) if m["role"] in ("user", "assistant")][:-1][-CONTEXT["chat_turns"]:]
    last_replies = [m["content"] for m in recent if m["role"] == "assistant"][-3:]
    system = await context(me, token, perms)
    if recent:   # earlier turns as background text, so the small model answers the new message instead of continuing an old one
        system += "\n\nRecent conversation (background only):\n" + "\n".join(
            f"{'Them' if m['role'] == 'user' else 'You'}: {re.sub(r'⟨options:.*?⟩', '', m['content'])[:200]}" for m in recent)
    if WRONG.search(text):
        system += "\n\nThey are saying your last reply was wrong. Apologise in a few words and ask what they wanted, with one example request."
    system += "\n\nReply ONLY to their new message below. Never repeat an earlier reply."
    reply = ""
    for temp in (0.5, 0.9):
        # a JSON answer keeps small models from narrating their reasoning
        reply = clean(((await llm.json(system, text, {"type": "object", "required": ["reply"], "properties": {"reply": {"type": "string"}}}, temperature=temp)) or {}).get("reply", ""))
        if reply and reply.strip().lower() not in {x.strip().lower() for x in last_replies}:
            break
        reply = ""
    if not reply and WRONG.search(text):
        reply = "Sorry, I got that wrong. What did you want? For example “is dark mode on in prod?” or “turn on dark_mode in dev for staff”."
    say(reply or FALLBACK)
