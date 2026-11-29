"""Watches, the alerts they raise (and the history page a notification opens), and pre-approved actions."""
from __future__ import annotations

import json
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from .. import alerts_page, cards, preapproved, store, team
from ..sessions import SESS, me, restore
from ..watch import engine as watch_engine

router = APIRouter()


@router.get("/api/watches")
def watches(request: Request):
    k = me(request)["key"]
    return {"watches": [{"id": w["id"], "describe": w["label"] + f" · fired {w['fired']}×" * bool(w["fired"]), "text": w["text"],
                         "source": watch_engine.source(w), "until": cards.time_until(w["expires"]) if w.get("expires") else None,
                         "created": w["created"]} for w in watch_engine.active(k)]}


@router.post("/api/watches/{wid}/stop")
def watch_stop(wid: str, request: Request):
    k = me(request)["key"]
    n = watch_engine.parse_id(wid)
    ok = watch_engine.stop(k, n)
    if ok:
        preapproved.revoke_for_watch(k, str(n))
    if not ok:
        raise HTTPException(404, f"You have no active watch #{wid}")
    return {"ok": True}


@router.get("/api/preapprovals")
def preapprovals_list(request: Request):
    k = me(request)["key"]
    return {"preapprovals": [{"card": p["card"], "watch": p["watch"], "status": p["status"], "owner": team.name(p["owner"]),
                              "approver": team.name(p["approver"]) if p["approver"] else None, "valid_until": p["valid_until"],
                              "runs_left": p["runs_left"], "what": preapproved.describe(p["action"], f"watch #{p['watch']}"),
                              "last_result": p["last_result"]} for p in preapproved.for_person(k)]}


@router.post("/api/preapprovals/{card_id}/revoke")
def preapprovals_revoke(card_id: int, request: Request):
    k = me(request)["key"]
    if not preapproved.revoke(k, card_id):
        raise HTTPException(404, f"No active pre-approval #{card_id} of yours")
    c = store.card(card_id)
    if c and c["status"] in ("proposed", "sent", "scheduled"):
        store.update_card(card_id, status="cancelled", result="revoked")
    return {"ok": True}


@router.get("/api/alerts")
def alerts(request: Request, after: int = 0, limit: int = 50):
    """Structured alerts (for fs alerts, the VS Code extension, anything): newest last."""
    k = me(request)["key"]
    with watch_engine.conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM alerts WHERE owner=? AND id>? ORDER BY id DESC LIMIT ?", (k, after, limit))]
    for r in rows:
        r["body"] = json.loads(r["body"])
    return {"alerts": list(reversed(rows)), "feed": {"last_event_seconds_ago": round(time.time() - watch_engine.LAST_EVENT["ts"])
                                                     if watch_engine.LAST_EVENT["ts"] else None}}


@router.get("/api/alerts/link")
def alerts_link(request: Request, focus: int | None = None):
    """A link to your alert history that opens without signing in (for notification clicks)."""
    return {"url": alerts_page.link(str(request.base_url).rstrip("/"), me(request)["key"], focus)}


@router.get("/alerts")
def alerts_history(request: Request, u: str = "", t: str = "", focus: int | None = None):
    """The page a notification click opens: your alerts, newest first, the clicked one highlighted."""
    sid = request.cookies.get("sy_sid", "")
    owner = u if alerts_page.valid(u, t) else ((SESS.get(sid) or restore(sid) or {}).get("key"))
    if not owner:
        raise HTTPException(401, "This link isn't valid. Open it from an fs notification, or run: fs alerts --history")
    with watch_engine.conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM alerts WHERE owner=? ORDER BY id DESC LIMIT 200", (owner,))]
    ago = round(time.time() - watch_engine.LAST_EVENT["ts"]) if watch_engine.LAST_EVENT["ts"] else None
    return HTMLResponse(alerts_page.render(owner, rows, focus, ago), headers={"Cache-Control": "no-store"})


@router.post("/api/alerts/{aid}/read")
def alert_read(aid: int, request: Request):
    with watch_engine.conn() as c:
        c.execute("UPDATE alerts SET read=1 WHERE id=? AND owner=?", (aid, me(request)["key"]))
    return {"ok": True}
