"""Scheduled jobs: list, pause, resume, delete, run now."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request

from .. import cards, scheduler
from ..sessions import auth_for, me

router = APIRouter()


@router.get("/api/schedules")
def schedules(request: Request):
    k = me(request)["key"]
    out = []
    for x in scheduler.list_for(k):
        out.append({"id": x["id"], "describe": x["describe"], "enabled": bool(x["enabled"]), "task": x["task"],
                    "next_in": cards.time_until(x["next_run"]) if x["enabled"] and x["next_run"] else None,
                    "last": x["last_summary"]})
    return {"schedules": out}


@router.post("/api/schedules/{sid}/{what}")
async def schedule_action(sid: int, what: str, request: Request):
    s = me(request)
    k = s["key"]
    try:
        if what == "pause":
            scheduler.set_enabled(k, sid, False)
        elif what == "resume":
            scheduler.set_enabled(k, sid, True)
        elif what == "delete":
            scheduler.delete(k, sid)
        elif what == "run":
            sch = scheduler.get(sid)
            if not sch or sch["owner"] != k:
                raise ValueError("no such schedule")
            asyncio.create_task(scheduler.run_one(sch, auth_for, cards.propose))
        else:
            raise HTTPException(404)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}
