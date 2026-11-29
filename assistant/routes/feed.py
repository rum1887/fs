"""Flagsmith's change feed: the signed webhook it calls (organisation: every change; environment: a flag's exact
before/after), and `fs connect`, which points those webhooks at this fs with the person's own Flagsmith access."""
from __future__ import annotations

import asyncio
import secrets
import time
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .. import flagsmith as fs
from ..sessions import auth_for, me
from ..watch import engine as watch_engine, polled as watch_polled

router = APIRouter()
_HOOK_TASKS: set = set()      # webhook work in flight (kept referenced until done)


@router.post("/api/hooks/flagsmith")
async def flagsmith_webhook(request: Request):
    """Flagsmith environment webhook: a flag changed. Signed with the shared secret (X-Flagsmith-Signature)."""
    import hashlib
    import hmac
    import json as _json
    body = await request.body()
    secret = _webhook_secret()
    sig = request.headers.get("X-Flagsmith-Signature", "")
    if not secret or not hmac.compare_digest(hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(), sig):
        raise HTTPException(401, "bad signature")
    payload = _json.loads(body or b"{}")
    # answer Flagsmith at once and do the work afterwards: a slow moment here (a busy machine, a database lock) must
    # never make the sender time out. Safe because events are idempotent: a retry of the same audit id is ignored.
    task = asyncio.create_task(_process_webhook(payload))
    _HOOK_TASKS.add(task)
    task.add_done_callback(_HOOK_TASKS.discard)
    return JSONResponse({"ok": True}, status_code=202)


async def _process_webhook(payload: dict) -> None:
    try:
        data = payload.get("data", {})
        if payload.get("event_type") == "AUDIT_LOG_CREATED":      # the organisation webhook: every change in Flagsmith
            await asyncio.to_thread(watch_engine.ingest, data)
            return
        watch_engine.flag_webhook(data)             # the exact before/after, for event-watch alerts
        st = data.get("new_state") or data.get("previous_state") or {}
        flag = (st.get("feature") or {}).get("name")
        env_id = (st.get("environment") or {}).get("id") if isinstance(st.get("environment"), dict) else st.get("environment")
        env = next((n for n, e in fs.ENVS.items() if e["id"] == env_id), None)
        if flag and env:
            watch_polled.CHANGED_BY[(flag, env)] = (data.get("changed_by") or "", time.time())
            await watch_polled.poke(flag, env, auth_for)
    except Exception as e:                          # report, never crash the receiver
        print("webhook processing error:", type(e).__name__, e, flush=True)


def _webhook_secret(create: bool = False) -> str:
    """The shared secret Flagsmith signs webhooks with: from the env file (sample setup), else made by `fs connect`."""
    if fs.CFG.get("WEBHOOK_SECRET"):
        return fs.CFG["WEBHOOK_SECRET"]
    from ..config import HOME
    f = Path(HOME) / "data" / "webhook-secret"
    if not f.exists() and create:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(secrets.token_hex(32))
        f.chmod(0o600)
    return f.read_text().strip() if f.exists() else ""


class ConnectReq(BaseModel):
    url: str
    remove: bool = False


@router.post("/api/connect-feed")
async def connect_feed(body: ConnectReq, request: Request):
    """Point Flagsmith's change feed at this fs, with the signed-in person's own Flagsmith access: one organisation
    webhook (every change) and one webhook per environment (flag before/after). Flagsmith decides whether they may."""
    s = me(request)
    h = {"Authorization": f"Token {s['token']}"}
    secret = _webhook_secret(create=True)
    done, skipped, failed = [], [], []
    org = fs.ws().get("org")
    async with httpx.AsyncClient(base_url=fs.API, headers=h, timeout=20) as c:
        targets = [(f"/organisations/{org}/webhooks/", "organisation change feed")] + \
                  [(f"/environments/{e['key']}/webhooks/", f"{n} flag before/after") for n, e in fs.ENVS.items()]
        for path, label in targets:
            r = await c.get(path)
            if r.status_code == 403:
                failed.append(f"{label}: Flagsmith says you need admin rights there (ask an admin to run fs connect)")
                continue
            rows = r.json() if r.status_code == 200 else []
            rows = rows.get("results", rows) if isinstance(rows, dict) else rows
            mine = [x for x in rows if x.get("url") == body.url]
            if body.remove:
                for x in mine:
                    await c.delete(f"{path}{x['id']}/")
                done.append(f"{label}: removed") if mine else skipped.append(f"{label}: wasn't connected")
                continue
            if mine:
                skipped.append(f"{label}: already connected")
                continue
            payload = {"url": body.url, "enabled": True, "secret": secret} | ({"name": "fs change feed"} if "organisations" in path else {})
            r = await c.post(path, json=payload)
            done.append(f"{label}: connected") if r.status_code < 300 else failed.append(f"{label}: Flagsmith said {r.status_code}")
    return {"done": done, "skipped": skipped, "failed": failed}
