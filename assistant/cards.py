"""Change cards: a change to a flag, prepared but not made. A person applies it, or sends it to someone who may.

    propose(...)  normalise the change against live Flagsmith, describe its impact, rank approvers, store the card
    history(...)  the conversation so far, with cards summarised (for the agent's context)
"""
from __future__ import annotations

import time

from . import changes, llm, people, store, team
from .config import CONTEXT

MODEL = llm.label()   # provider and model come from config.toml / LLM_* variables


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


def time_until(ts: float) -> str:
    d = ts - time.time()
    if d < 3600:
        return f"in {max(1, round(d / 60))} min"
    if d < 86400:
        return f"in {d / 3600:.0f}h"
    return f"in {d / 86400:.1f} days"
