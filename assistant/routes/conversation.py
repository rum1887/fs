"""Talking to your agent: send a request (`fs ask / do / watch / schedule`, VS Code), read the replies and the cards
they made, and a flag's live state for the code clean-up brief."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .. import agent, card_kinds, cards, gateway, obo, progress, store, team, workflow_agent
from .. import flagsmith as fs
from ..sessions import SESS, me

router = APIRouter()
TYPING: set[tuple[str, str]] = set()
LOCKS: dict[str, asyncio.Lock] = {}


@router.get("/api/state")
def state(request: Request, chat: str = "self", after: int = 0):
    """Your conversation with your agent (what `fs ask/do/watch` and VS Code read): messages after `after`, the cards
    they mention, and whether the agent is still working on your last request."""
    k = me(request)["key"]
    msgs = store.messages(k, "self", after=after)
    store.mark_read(k, "self")
    shown = {}
    for m in msgs:
        if m["card"] and m["card"] not in shown and (c := store.card(m["card"])):
            shown[m["card"]] = card_kinds.view(c, k)
    return {"me": {"key": k, "name": team.name(k), "role": team.PEOPLE.get(k, {}).get("role", ""), "access": team.access_label(k),
                   "project": (SESS.get(request.cookies.get("sy_sid", "")) or {}).get("ws", {}).get("project_name")},
            "messages": msgs, "cards": shown, "typing": (k, "self") in TYPING,
            "doing": progress.STATUS.get(k),
            "model": cards.MODEL}


class Text(BaseModel):
    text: str
    mode: str = ""          # the CLI verb (ask | do | watch | schedule): which tools the agent gets


@router.post("/api/chats/{peer}/send")
async def send(peer: str, body: Text, request: Request):
    """A request from the fs CLI or VS Code (`peer` is always "self": your own agent)."""
    s = me(request)
    k, text = s["key"], body.text.strip()[:2000]
    if peer != "self":
        raise HTTPException(404, "fs talks to your own agent only")
    if not text:
        return {"ok": True}
    store.add_message(k, "self", "user", text)
    TYPING.add((k, "self"))

    async def run():
        agent.MODE.set(body.mode if body.mode in agent.VERBS else "")
        try:
            # one person's requests are handled in order (different people in parallel); one Flagsmith connection per turn.
            # A turn is READ-ONLY on the person's behalf: changes only happen when a card is applied or approved.
            async with LOCKS.setdefault(k, asyncio.Lock()), fs.turn(s["token"]), \
                    obo.grant(k, "agent", ["read"], ttl=900, reason=text[:120]):
                if text.lower() in ("continue", "stop") and k in workflow_agent.PENDING:     # answer to a paused rollout
                    async with gateway.acting_as("workflow"):
                        await workflow_agent.handle(k, s["token"], s["perms"], text)
                else:
                    await agent.handle(k, s["token"], s["perms"], text)
        except Exception as e:
            store.add_message(k, "self", "assistant", f"Something went wrong: {str(e)[:200]}")
        finally:
            TYPING.discard((k, "self"))
            progress.set(k, None)
    asyncio.create_task(run())
    return {"ok": True}


@router.get("/api/flag/{name}")
async def flag_state(name: str, request: Request):
    """A flag's live state in every environment you can see (for the code clean-up brief)."""
    s = me(request)
    out = {}
    async with fs.turn(s["token"]), obo.grant(s["key"], "agent", ["read"], ttl=60, reason=f"flag state {name}"):
        for env in fs.ENVS:
            try:
                f = await fs.flag(s["token"], env, name)
            except Exception:
                continue
            out[env] = {"enabled": f["enabled"], "value": f["value"], "variations": f.get("variations") or [],
                        "overrides": [o.get("segment") for o in f.get("segment_overrides") or []]}
    if not out:
        raise HTTPException(404, f"No flag called {name} that you can see")
    return {"flag": name, "envs": out, "production": fs.prod()}
