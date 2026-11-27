"""Side chats: you talk to another person's agent.

Their agent answers what it knows about them: whether they're on call or around, what they decided on your
requests and the notes they left, what they've said to you. It never decides for them. Anything that needs
the person is passed on, and their answer comes back into the same chat.
"""
from __future__ import annotations

import json
import re
import time

import httpx

from . import people
from . import llm, store, team
from .config import CONTEXT

first = lambda k: team.name(k).split()[0]
RECORDS = re.compile(r"\b(when did|did (you|they|he|she|i)|who approved|what happened|status of|why did)\b|\bi (didn'?t|never|did not) (approve|ok)", re.I)


def availability(peer: str) -> str:
    """Live: last activity in this app or in Flagsmith (sign-in, or a flag change). The on-call rota is labelled as configured."""
    bits = []
    if peer in team.on_call_now():
        bits.append("on call per the team rota")
    bits.append(people.describe(peer) or "not seen in Flagsmith or the assistant yet")
    return ", ".join(bits)


def history(k: str, peer: str) -> list[str]:
    """Requests between the two, phrased from the peer agent's side."""
    with store.conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM cards WHERE (owner=? AND approver=?) OR (owner=? AND approver=?) ORDER BY id DESC LIMIT 6", (k, peer, peer, k))]
    t = lambda x: time.strftime("%H:%M %a %d %b", time.localtime(x)) if x else "?"
    out = []
    for r in rows:
        asker = "you" if r["owner"] == k else first(peer)
        dec = {"executed": "approved and live", "approved": "approved", "declined": "declined", "failed": "approved but it failed",
               "sent": "still waiting for a decision", "cancelled": "cancelled", "proposed": "not sent yet"}.get(r["status"], r["status"])
        by = f" by {'you' if r['decided_by'] == k else first(r['decided_by'])}" if r["decided_by"] and r["status"] in ("executed", "approved", "declined", "failed") else ""
        note = f", note: “{r['decision_note']}”" if r["decision_note"] else ""
        out.append(f"#{r['id']} {r['summary']}: asked by {asker} at {t(r['created'])}; {dec}{by} at {t(r['updated'])}{note}")
    return out


def their_messages(k: str, peer: str) -> list[str]:
    """What the person themselves has written to you lately."""
    rows = [m for m in store.messages(peer, k, limit=30) if m["role"] == "user"][-CONTEXT["peer_messages"]:]
    return [f"{time.strftime('%H:%M', time.localtime(m['ts']))}: {m['content'][:200]}" for m in rows]


async def reply(k: str, peer: str, text: str) -> str:
    hist, said, avail = history(k, peer), their_messages(k, peer), availability(peer)
    if RECORDS.search(text) and hist:
        return f"Here's what I have on record:\n" + "\n".join("• " + h for h in hist)
    # their reasons, opinions and intentions are theirs to give: pass it on, never guess
    if re.search(r"\b(why|reason|think|opinion|prefer|want|would (you|they|he|she)|will (you|they|he|she)|ok with|okay with|"
                 r"mind|concern|worr|hold off|block|approve it|going to)\b", text, re.I):
        notes = [h for h in hist if "note:" in h]
        return (f"I can't speak for {first(peer)} on that, so I've passed your question on. {first(peer)} is {avail}; "
                f"their answer will show up here."
                + (f"\nWhat they've said before: " + " | ".join(said[-2:]) if said else "")
                + (f"\nTheir last decision note: {notes[0].split('note: ')[1]}" if notes else ""))
    p = team.PEOPLE.get(peer, {"name": team.name(peer), "role": ""})
    system = "\n".join([
        f"You are {p['name']}'s Flagsmith agent. {team.name(k)} is messaging you about {first(peer)}.",
        f"{first(peer)} is a {p['role']}; {avail}.",
        "Requests between them: " + (" | ".join(hist) or "none"),
        f"What {first(peer)} has written to {first(k)} lately: " + (" | ".join(said) or "nothing"),
        f"Rules: speak as {first(peer)}'s agent, about {first(peer)} in the third person. Use only the facts above. "
        f"You can't decide or approve anything for {first(peer)}, and you don't know their opinions beyond what they wrote. "
        f"If the question needs {first(peer)} (their reasons, preferences, whether they'll approve), say you've passed it on and "
        f"when they're likely to see it. Answer with JSON {{reply}}: 1-3 short sentences, plain and friendly.",
    ])
    out = ((await llm.json(system, text, {"type": "object", "required": ["reply"], "properties": {"reply": {"type": "string"}}}, temperature=0.4)) or {}).get("reply", "").strip()
    if out:
        return out
    return f"I've passed that to {first(peer)} ({avail}). Their answer will show up here."
