"""fs's local agent API: what the `fs` CLI and the VS Code extension talk to.

    .venv/bin/python -m uvicorn assistant.server:app --port 8800

Sign-in uses the person's Flagsmith email + password; their Flagsmith token stays in this process (and the encrypted
vault), and everything done in Flagsmith uses it, so Flagsmith enforces their permissions. The routes live in
routes/ by concern; this file wires them together and starts the background loops.
"""
from __future__ import annotations

import asyncio

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import cards, people, scheduler, vault, workflow_agent
from . import flagsmith as fs
from .routes import account, cards as card_routes, conversation, feed, schedules, watches
from .sessions import SESS, auth_for
from .watch import engine as watch_engine, polled as watch_polled

app = FastAPI(title="fs agent")
for r in (account, conversation, card_routes, watches, schedules, feed):
    app.include_router(r.router)


@app.exception_handler(vault.VaultLocked)
async def _vault_locked(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=503)


@app.middleware("http")
async def in_workspace(request: Request, call_next):
    """Every request (and anything it starts) works in the signed-in person's chosen project."""
    s = SESS.get(request.cookies.get("sy_sid", ""))
    with fs.workspace(s.get("ws") if s else None):
        return await call_next(request)


@app.on_event("startup")
async def start_background():
    from .config import BACKGROUND
    asyncio.create_task(scheduler.loop(auth_for, cards.propose, BACKGROUND["scheduler_seconds"]))
    asyncio.create_task(watch_polled.loop(auth_for, BACKGROUND["watcher_seconds"]))
    asyncio.create_task(workflow_agent.loop(auth_for, BACKGROUND["workflow_seconds"]))
    asyncio.create_task(watch_engine.loop(auth_for))      # every Flagsmith event, matched against everyone's watches

    async def refresh_people():   # last Flagsmith sign-ins, read with any signed-in person's token, in their project
        while True:
            for sess in list(SESS.values())[:1]:
                fs.use_workspace(sess.get("ws"))
                await people.refresh(sess["token"])
            await asyncio.sleep(60)
    asyncio.create_task(refresh_people())
    asyncio.create_task(people.escalation_loop())
