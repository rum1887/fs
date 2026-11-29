"""Cards: apply one yourself, send it to someone who may approve it, their decision, withdrawing it, and the requests
waiting on you. What each kind of card does lives in card_kinds.py; these routes never branch on kinds."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .. import card_kinds, changes, experiments, store, team
from ..sessions import me, owned

router = APIRouter()
first = team.first


@router.post("/api/cards/{cid}/apply")
async def apply(cid: int, request: Request):
    s = me(request)
    c = owned(cid, s["key"])
    if c["status"] != "proposed" or c["needs"] != "self":
        raise HTTPException(400, "this card can't be applied")
    return await card_kinds.of(c).apply(c, s)


class SendReq(BaseModel):
    approver: str
    reason: str = ""


@router.post("/api/cards/{cid}/send")
def send_for_approval(cid: int, body: SendReq, request: Request):
    k = me(request)["key"]
    c = owned(cid, k)
    if c["status"] != "proposed" or c["needs"] != "approval":
        raise HTTPException(400, "this card can't be sent")
    a = body.approver
    if a not in team.PEOPLE or a == k or not team.can_change(a, c["spec"].get("env"), store.directory().get(a),
                                                             changes.required_permission(c["spec"])):
        raise HTTPException(400, "that person can't approve this")
    reason = body.reason.strip() or c["reason"] or ""
    why = next((", ".join(x["why"]) for x in (c["candidates"] or []) if x["key"] == a), "")
    store.update_card(cid, status="sent", approver=a, reason=reason)
    imp = c["impact"] or {}
    reach = f" Affects {imp['audience']}; {imp['reach']}." if imp.get("audience") and imp.get("reach") else ""
    # the approver hears about it straight away, wherever they are (notification, fs alerts, VS Code): no watch needed
    store.add_message(a, "self", "assistant",
                      f"🙋 {team.name(k)} asks you to approve card #{cid}: {c['summary']}.{reach}" + (f" Reason: {reason}" if reason else "")
                      + f"\n  Approve: fs approve {cid} · Decline: fs decline {cid} · Details: fs approvals", card=cid)
    store.add_message(k, "self", "assistant", card_kinds.of(c).sent(c, a, why), card=cid)
    return {"ok": True}


class Decide(BaseModel):
    approve: bool
    segment: str | None = None   # approve for a narrower audience
    note: str = ""


@router.post("/api/cards/{cid}/decide")
async def decide(cid: int, body: Decide, request: Request):
    s = me(request)
    c = store.card(cid)
    if not c or c["approver"] != s["key"] or c["status"] != "sent":
        raise HTTPException(400, "nothing to decide")
    kind, note = card_kinds.of(c), body.note.strip()
    if not body.approve:
        kind.decline(c, s["key"], note)
        return {"ok": True}
    return await kind.approve(c, s, note, body.segment)


@router.post("/api/cards/{cid}/cancel")
def cancel(cid: int, request: Request):
    k = me(request)["key"]
    c = owned(cid, k)
    if c["status"] not in ("proposed", "sent"):
        raise HTTPException(400, "can't cancel now")
    store.update_card(cid, status="cancelled")
    if c["approver"]:
        card_kinds.say(c["approver"], f"{first(k)} withdrew the request #{cid}: {c['summary']}.")
    return {"ok": True}


@router.get("/api/approvals")
def approvals(request: Request):
    """Requests waiting on you: who asked, what would change, why you were picked."""
    k = me(request)["key"]
    _mine, inbox = store.cards_for(k)
    out = []
    for c in inbox:
        if c["status"] != "sent":
            continue
        why = next((x["why"] for x in (c["candidates"] or []) if x["key"] == k), [])
        out.append({"id": c["id"], "from": team.name(c["owner"]), "summary": c["summary"], "reason": c["reason"],
                    "env": c["spec"].get("env"), "action": c["spec"].get("action"), "flag": c["spec"].get("flag"),
                    "permanent": c["spec"].get("action") == "delete", "why_you": why, "asked": c["updated"],
                    "steps": experiments.steps(c["spec"]) if c["spec"].get("kind") in ("experiment", "metric") else c["spec"].get("lines") or []})
    return {"approvals": out}
