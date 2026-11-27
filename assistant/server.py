"""Shipyard assistants: one personal Flagsmith assistant per person, chatting WhatsApp-style.

    .venv/bin/python -m uvicorn assistant.server:app --port 8800

Login uses the person's Flagsmith email + password; their Flagsmith token stays in server memory only.
Everything their assistant does in Flagsmith uses that token, so Flagsmith enforces their permissions.
"""
from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from . import experiments, followups, people, preapproved, vault
from .watch import engine as watch_engine
from . import agent, brain, obo, changes, gateway, guard_agent, orchestrator, peer_agent, tools_agent, scheduler, scheduler_agent, store, team, watcher_agent, workflow_agent
from . import flagsmith as fs

app = FastAPI(title="Shipyard assistants")


@app.exception_handler(vault.VaultLocked)
async def _vault_locked(request, exc):
    from fastapi.responses import JSONResponse
    return JSONResponse({"detail": str(exc)}, status_code=503)


def auth_for(owner: str) -> dict | None:
    """Background jobs run with the person's own Flagsmith token, from the broker (memory, else the encrypted vault)."""
    from . import obo
    tok = TOKENS.get(owner) or obo.token_for(owner)
    if not tok:
        return None
    TOKENS[owner] = tok
    return {"token": tok, "perms": PERMS.get(owner) or store.directory().get(owner) or {}, "ws": ws_of(owner)}


@app.on_event("startup")
async def start_scheduler():
    global LOOP
    LOOP = asyncio.get_running_loop()
    from .config import BACKGROUND
    asyncio.create_task(scheduler.loop(auth_for, brain.propose, BACKGROUND["scheduler_seconds"]))
    asyncio.create_task(watcher_agent.loop(auth_for, BACKGROUND["watcher_seconds"]))
    asyncio.create_task(workflow_agent.loop(auth_for, BACKGROUND["workflow_seconds"]))
    asyncio.create_task(guard_agent.loop(auth_for, BACKGROUND["guard_seconds"]))
    asyncio.create_task(watch_engine.loop(auth_for))      # every Flagsmith event, matched against everyone's watches

    async def refresh_people():   # last Flagsmith sign-ins, read with any signed-in person's token
        while True:
            for sess in list(SESS.values())[:1]:      # one signed-in person's token reads the team, in their project
                fs.use_workspace(sess.get("ws"))
                await people.refresh(sess["token"])
            await asyncio.sleep(60)
    asyncio.create_task(refresh_people())
    asyncio.create_task(people.escalation_loop())
STATIC = Path(__file__).parent / "static"
SESS: dict[str, dict] = {}      # sid -> {key, token, perms}
TOKENS: dict[str, str] = {}     # person -> latest token: their clicks and their scheduled tasks act with it
PERMS: dict[str, dict] = {}
TYPING: set[tuple[str, str]] = set()
LOOP: asyncio.AbstractEventLoop | None = None
LOCKS: dict[str, asyncio.Lock] = {}


@app.middleware("http")
async def in_workspace(request: Request, call_next):
    """Every request (and anything it starts) works in the signed-in person's chosen project."""
    s = SESS.get(request.cookies.get("sy_sid", ""))
    with fs.workspace(s.get("ws") if s else None):
        return await call_next(request)


@app.get("/api/suggestions")
async def suggestions(request: Request):
    """Example requests built from this project's real flags, segments and environments (Flagsmith), for a new chat."""
    s = me(request)
    k = s["key"]
    with obo.grant(k, "agent", ["read"], ttl=60, reason="suggestions"):
        prod, dev = fs.prod(), fs.dev()
        pf, df = await asyncio.gather(fs.flags(s["token"], prod), fs.flags(s["token"], dev))
        segs = await fs.segments(s["token"])
    dev_on = {f["name"] for f in df if f["enabled"]}
    off_in_prod = next((f["name"] for f in pf if not f["enabled"] and f["name"] in dev_on), None) or next((f["name"] for f in pf if not f["enabled"]), None)
    any_flag = off_in_prod or (pf[0]["name"] if pf else None)
    mv = next((f for f in pf if f.get("variations")), None)
    seg = segs[0]["name"] if segs else None
    out = []
    if any_flag:
        out.append(f"Is {any_flag} on in {prod}?")
        out.append(f"Turn on {any_flag} in {prod}" + (f" for {seg}" if seg else ""))
        out.append(f"Watch {any_flag} in {prod} for the next 2 days")
    if mv:
        out.append(f"Show {mv['variations'][0]} to 10% of users in {dev}")
    out += ["Clean up stale flags", f"Who can approve changes in {prod}?"]
    from .connectors import directory
    if directory.connected():
        out.append("Who's my lead?")
    return {"suggestions": out[:6]}


@app.get("/api/projects")
def projects(request: Request):
    s = me(request)
    return {"current": s["ws"]["project"], "projects": _project_choices(fs.discover_workspaces(s["token"]))}


class ProjectPick(BaseModel):
    project: int


@app.post("/api/project")
def pick_project(body: ProjectPick, request: Request):
    """Switch project: re-read your permissions and the team for it."""
    s = me(request)
    w = next((x for x in fs.discover_workspaces(s["token"]) if x["project"] == body.project), None)
    if not w:
        raise HTTPException(404, "You don't have that project")
    with fs.workspace(w):
        team.discover(s["token"], max_age=0)
        s["perms"] = fs.my_permissions(s["token"])
    s["ws"] = w
    PERMS[s["key"]] = s["perms"]
    store.publish_permissions(s["key"], s["perms"])
    _save_project(s.get("email") or team.PEOPLE.get(s["key"], {}).get("email", s["key"]), s["key"], w)
    return {"ok": True, "project": w["project_name"]}


SESSION_SECONDS = 60 * 60 * 24 * 14      # sign-ins last two weeks (watches keep running regardless)


def _sid_hash(sid: str) -> str:
    import hashlib
    return hashlib.sha256(sid.encode()).hexdigest()


def _persist_session(sid: str, sess: dict) -> None:
    """Sign-ins survive a restart: the session (no token) goes to the DB under a hash of its id; the Flagsmith
    token stays only in the encrypted vault."""
    with store.conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS sessions (sid TEXT PRIMARY KEY, data TEXT, expires REAL)")
        c.execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))
        c.execute("INSERT OR REPLACE INTO sessions VALUES (?,?,?)",
                  (_sid_hash(sid), json.dumps({k: v for k, v in sess.items() if k != "token"}), time.time() + SESSION_SECONDS))


def _restore_session(sid: str) -> dict | None:
    if not sid:
        return None
    with store.conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS sessions (sid TEXT PRIMARY KEY, data TEXT, expires REAL)")
        r = c.execute("SELECT data FROM sessions WHERE sid=? AND expires>=?", (_sid_hash(sid), time.time())).fetchone()
    if not r:
        return None
    s = json.loads(r["data"])
    tok = obo.token_for(s["key"])
    if not tok:
        return None
    s["token"] = tok
    SESS[sid] = s
    obo.register(s["key"], tok)
    TOKENS[s["key"]] = tok
    PERMS[s["key"]] = s["perms"]
    return s


def _forget_sessions(key: str) -> None:
    with store.conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS sessions (sid TEXT PRIMARY KEY, data TEXT, expires REAL)")
        for r in c.execute("SELECT sid, data FROM sessions").fetchall():
            if json.loads(r["data"]).get("key") == key:
                c.execute("DELETE FROM sessions WHERE sid=?", (r["sid"],))


def me(request: Request) -> dict:
    sid = request.cookies.get("sy_sid", "")
    s = SESS.get(sid) or _restore_session(sid)
    if not s:
        raise HTTPException(401, "not logged in")
    store.touch(s["key"])
    return s


def first(k):
    return team.first(k)


@app.get("/")
def index():
    return FileResponse(STATIC / "app.html", headers={"Cache-Control": "no-cache"})


class Login(BaseModel):
    email: str
    password: str
    tz: str | None = None   # the browser's time zone, e.g. "Asia/Kolkata"
    project: int | None = None   # chosen from the list when the person has several projects


def _saved_project(email: str) -> int | None:
    with store.conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS chosen_projects (email TEXT PRIMARY KEY, project INTEGER, ws TEXT)")
        r = c.execute("SELECT project FROM chosen_projects WHERE email=?", (email,)).fetchone()
    return r["project"] if r else None


def _save_project(email: str, key: str, w: dict) -> None:
    import json as _j
    with store.conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS chosen_projects (email TEXT PRIMARY KEY, project INTEGER, ws TEXT)")
        c.execute("INSERT INTO chosen_projects VALUES (?,?,?) ON CONFLICT(email) DO UPDATE SET project=excluded.project, ws=excluded.ws",
                  (email, w["project"], _j.dumps(w)))
        c.execute("CREATE TABLE IF NOT EXISTS person_ws (who TEXT PRIMARY KEY, ws TEXT)")
        c.execute("INSERT INTO person_ws VALUES (?,?) ON CONFLICT(who) DO UPDATE SET ws=excluded.ws", (key, _j.dumps(w)))


def ws_of(key: str) -> dict | None:
    """The project a person works in (background jobs run there)."""
    import json as _j
    for s in SESS.values():
        if s["key"] == key and s.get("ws"):
            return s["ws"]
    with store.conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS person_ws (who TEXT PRIMARY KEY, ws TEXT)")
        r = c.execute("SELECT ws FROM person_ws WHERE who=?", (key,)).fetchone()
    return _j.loads(r["ws"]) if r else None


def _project_choices(wss: list[dict]) -> list[dict]:
    return [{"project": w["project"], "project_name": w["project_name"], "org_name": w["org_name"], "environments": list(w["envs"]),
             "environment_keys": {e["key"]: n for n, e in w["envs"].items()}} for w in wss]


@app.post("/api/login")
def login(body: Login):
    try:
        token = fs.login(body.email, body.password)
    except fs.FlagsmithError as e:
        raise HTTPException(401, str(e))
    email = body.email.lower()
    wss = fs.discover_workspaces(token)               # every project this person can see, with its environments
    if not wss:
        raise HTTPException(403, "Your Flagsmith account has no projects yet")
    chosen = (next((w for w in wss if w["project"] == body.project), None)                 # picked now
              or next((w for w in wss if w["project"] == _saved_project(email)), None)        # picked before
              or next((w for w in wss if w["project"] == fs._DEFAULT_WS["project"]), None)    # the deployment's default
              or (wss[0] if len(wss) == 1 else None))
    if not chosen:
        return JSONResponse({"choose_project": _project_choices(wss)})
    return _start_session(token, email, body.tz, chosen, wss)


def _start_session(token: str, email: str, tz: str | None, chosen: dict, wss: list[dict]) -> JSONResponse:
    with fs.workspace(chosen):
        team.discover(token, max_age=0)        # who's in the organisation and who can do what, read live with their token
        key = team.email_to_key(email)
        if not key:
            raise HTTPException(403, "That account isn't a member of this Flagsmith organisation")
        team.set_timezone(key, tz)
        perms = fs.my_permissions(token)
    store.publish_permissions(key, perms)  # what others' assistants see
    _save_project(email, key, chosen)
    sid = secrets.token_urlsafe(24)
    SESS[sid] = {"key": key, "token": token, "perms": perms, "ws": chosen, "email": email}
    _persist_session(sid, SESS[sid])
    obo.register(key, token)            # the broker holds the token; agents only ever act under a grant
    TOKENS[key] = token
    PERMS[key] = perms
    store.ensure_default_pin(key)
    store.touch(key)
    with fs.workspace(chosen):
        can = [e for e in fs.ENVS if changes.allowed(perms, {"env": e, "segment": None})]
    if not store.messages(key, "self", limit=1):
        store.add_message(key, "self", "assistant",
                          f"Hi {first(key)}, I'm your Flagsmith agent for {chosen['project_name']}. You can change flags in "
                          f"{' and '.join(can) or 'no environment'}. Ask me anything in plain words; "
                          f"if something needs someone else's OK, I'll find the right person and ask their agent.")
    r = JSONResponse({"key": key, "name": team.name(key), "project": chosen["project_name"],
                      "projects": _project_choices(wss) if len(wss) > 1 else []})
    r.set_cookie("sy_sid", sid, httponly=True, samesite="lax", max_age=SESSION_SECONDS)
    return r


@app.post("/api/logout")
def logout(request: Request):
    """Sign out everywhere: end the session, revoke open grants, drop the stored token, and invalidate it in Flagsmith."""
    s = SESS.pop(request.cookies.get("sy_sid", ""), None)
    if s:
        k = s["key"]
        for sid in [i for i, x in SESS.items() if x["key"] == k]:
            SESS.pop(sid, None)
        TOKENS.pop(k, None)
        _forget_sessions(k)
        tok = obo.forget(k)
        from .config import CFG
        # Flagsmith has one API token per user, shared with the Flagsmith dashboard: invalidating it signs them out there too
        if tok and CFG.get("auth", {}).get("logout_flagsmith"):
            try:
                httpx.post(f"{fs.API}/auth/logout/", headers={"Authorization": f"Token {tok}"}, timeout=5)
            except httpx.HTTPError:
                pass
    return {"ok": True}


# ---------------- state for the UI ----------------

def card_view(c: dict, viewer: str) -> dict:
    v = {k: c[k] for k in ("id", "owner", "summary", "impact", "reason", "status", "needs", "approver",
                           "decided_by", "decision_note", "result", "created", "updated", "candidates", "spec")}
    v["owner_name"] = team.name(c["owner"])
    v["approver_name"] = team.name(c["approver"]) if c["approver"] else None
    v["can_apply"] = viewer == c["owner"] and c["needs"] == "self" and c["status"] == "proposed"
    v["can_send"] = viewer == c["owner"] and c["needs"] == "approval" and c["status"] == "proposed"
    v["can_cancel"] = viewer == c["owner"] and c["status"] in ("proposed", "sent")
    v["can_decide"] = viewer == c["approver"] and c["status"] == "sent"
    v["narrower"] = [s for s in ("staff", "beta testers", "10% of users") if s != (c["spec"].get("segment") or "")]
    if c["spec"].get("kind") == "schedule":
        v["kind"], v["when"], v["calls"], v["narrower"] = "schedule", c["spec"]["when"], c["spec"]["calls"], []
        v["task"] = c["spec"]["task"]
    if c["spec"].get("kind") == "guard":
        v["narrower"] = []
    if c["spec"].get("kind") in ("experiment", "metric"):
        v["kind"], v["steps"], v["narrower"] = "experiment", experiments.steps(c["spec"]), []
    if c["spec"].get("kind") == "preapproval":
        v["kind"], v["steps"], v["narrower"] = "preapproval", (c["impact"] or {}).get("notes", []), []
    if c["spec"].get("kind") == "tool":
        v["kind"], v["tool"], v["args"], v["tool_kind"], v["narrower"] = "tool", c["spec"]["tool"], c["spec"]["args"], c["spec"]["tool_kind"], []
        v["lines"] = c["spec"].get("lines") or []
    if c["spec"].get("kind") == "workflow":
        v["kind"], v["steps"], v["narrower"] = "workflow", c["spec"]["wf"]["steps"], []
        with workflow_agent.conn() as cx:
            r = cx.execute("SELECT id, status, steps FROM workflows WHERE card=?", (c["id"],)).fetchone()
        if r:
            v["workflow"] = {"id": r["id"], "status": r["status"]}
            v["steps"] = __import__("json").loads(r["steps"])
    return v


@app.get("/api/state")
def state(request: Request, chat: str = "self", after: int = 0):
    s = me(request)
    k = s["key"]
    rows, pins = store.chats(k)
    by_peer = {r["peer"]: r for r in rows}
    pres, oncall = people.presence(), set(team.on_call_now())
    chats = []
    for peer in ["self"] + [p for p in team.PEOPLE if p != k]:
        r = by_peer.get(peer)
        status = None
        if peer == "scheduler":
            chats.append({"peer": peer, "title": "Scheduler agent", "person": "Scheduler", "role": "agent", "status": None,
                          "pinned": peer in pins, "has_messages": bool(r), "last": (r["content"] or "[plan]") if r else "",
                          "last_ts": r["ts"] if r else 0, "unread": r["unread"] if r and peer != chat else 0})
            continue
        if peer != "self":
            seen = pres.get(peer)
            status = "on call" if peer in oncall else ("online" if seen is not None and seen < 120 else None)
            last_seen = people.describe(peer)
        chats.append({
            "peer": peer,
            "title": "My agent" if peer == "self" else f"{first(peer)}'s agent",
            "person": team.name(k if peer == "self" else peer),
            "role": team.access_label(k if peer == "self" else peer),
            "status": status, "last_seen": None if peer == "self" else last_seen, "pinned": peer in pins, "has_messages": bool(r),
            "last": (r["content"] or ("[request]" if r else "")) if r else "", "last_ts": r["ts"] if r else 0,
            "unread": r["unread"] if r and peer != chat else 0,
        })
    msgs = store.messages(k, chat, after=after)
    store.mark_read(k, chat)
    cards = {}
    for m in msgs:
        if m["card"] and m["card"] not in cards:
            c = store.card(m["card"])
            if c:
                cards[m["card"]] = card_view(c, k)
    # live card status for cards already on screen
    return {"me": {"key": k, "name": team.name(k), "role": team.PEOPLE.get(k, {}).get("role", ""), "access": team.access_label(k),
                   "project": (SESS.get(request.cookies.get("sy_sid", "")) or {}).get("ws", {}).get("project_name")},
            "chats": chats, "messages": msgs, "cards": cards, "typing": (k, chat) in TYPING,
            "doing": __import__("assistant.progress", fromlist=["x"]).STATUS.get(k) if chat == "self" else None,
            "reactions": store.reactions(k, chat),
            "model": brain.MODEL}


@app.get("/api/cards")
def cards(request: Request, ids: str = ""):
    k = me(request)["key"]
    out = {}
    for i in [int(x) for x in ids.split(",") if x.isdigit()][:100]:
        c = store.card(i)
        if c and k in (c["owner"], c["approver"]):
            out[i] = card_view(c, k)
    return out


class Text(BaseModel):
    text: str
    mode: str = ""          # the CLI verb (ask | do | watch | schedule): which tools the agent gets


@app.post("/api/hooks/flagsmith")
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


_HOOK_TASKS: set = set()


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
            watcher_agent.CHANGED_BY[(flag, env)] = (data.get("changed_by") or "", time.time())
            await watcher_agent.poke(flag, env, auth_for)
    except Exception as e:                          # report, never crash the receiver
        print("webhook processing error:", type(e).__name__, e, flush=True)


def _webhook_secret(create: bool = False) -> str:
    """The shared secret Flagsmith signs webhooks with: from the env file (sample setup), else made by `fs connect`."""
    if fs.CFG.get("WEBHOOK_SECRET"):
        return fs.CFG["WEBHOOK_SECRET"]
    from .config import HOME
    f = Path(HOME) / "data" / "webhook-secret"
    if not f.exists() and create:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(secrets.token_hex(32))
        f.chmod(0o600)
    return f.read_text().strip() if f.exists() else ""


class ConnectReq(BaseModel):
    url: str
    remove: bool = False


@app.post("/api/connect-feed")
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


@app.post("/api/chats/{peer}/send")
async def send(peer: str, body: Text, request: Request):
    s = me(request)
    k, text = s["key"], body.text.strip()[:2000]
    if not text:
        return {"ok": True}
    if peer in ("self", "scheduler"):
        mid = store.add_message(k, peer, "user", text)
        first_reaction = orchestrator.react(text)
        store.set_reaction(mid, first_reaction)
        TYPING.add((k, peer))

        async def run():
            failed = False
            agent.MODE.set(body.mode if body.mode in agent.VERBS else "")
            try:
                # one person's messages are handled in order (different people in parallel); one Flagsmith connection per turn
                # a chat turn is READ-ONLY on the person's behalf: changes only happen when a card is applied or approved
                async with LOCKS.setdefault(k, asyncio.Lock()), fs.turn(s["token"]), \
                        obo.grant(k, "agent", ["read"], ttl=900, reason=text[:120]):
                    if peer == "self":
                        await orchestrator.handle(k, s["token"], s["perms"], text)
                    else:
                        async with gateway.acting_as("scheduler"):
                            await scheduler_agent.handle(k, s["token"], s["perms"], text)
            except Exception as e:
                failed = True
                store.add_message(k, peer, "assistant", f"Something went wrong: {str(e)[:200]}")
            finally:
                TYPING.discard((k, peer))
                from . import progress
                progress.set(k, None)
                if failed:
                    store.set_reaction(mid, "⚠️")
                elif first_reaction == "👀":
                    store.set_reaction(mid, "✅")
        TYPING.add((k, "self")) if peer == "self" else None
        asyncio.create_task(run())
        return {"ok": True}
    if peer not in team.PEOPLE or peer == k:
        raise HTTPException(404)
    store.add_message(k, peer, "user", text)
    # the other person gets your message (in their chat with your agent) ...
    store.add_message(peer, k, "peer", f"{first(k)} says: {text}")
    # ... and their agent answers you here with what it knows; it never decides for them
    TYPING.add((k, peer))

    async def answer():
        try:
            store.add_message(k, peer, "peer", await peer_agent.reply(k, peer, text))
        finally:
            TYPING.discard((k, peer))
    asyncio.create_task(answer())
    return {"ok": True}



class Pin(BaseModel):
    pinned: bool


@app.post("/api/chats/{peer}/pin")
def pin(peer: str, body: Pin, request: Request):
    store.set_pin(me(request)["key"], peer, body.pinned)
    return {"ok": True}


# ---------------- cards: apply, send for approval, decide ----------------

def owned(cid: int, k: str) -> dict:
    c = store.card(cid)
    if not c or c["owner"] != k:
        raise HTTPException(404)
    return c


@app.post("/api/cards/{cid}/apply")
async def apply(cid: int, request: Request):
    s = me(request)
    c = owned(cid, s["key"])
    if c["status"] != "proposed" or c["needs"] != "self":
        raise HTTPException(400, "this card can't be applied")
    if c["spec"].get("kind") == "workflow":
        wid = workflow_agent.start(c, s["key"])
        store.update_card(cid, status="scheduled", decided_by=s["key"], result=f"workflow #{wid}")
        store.add_message(s["key"], "self", "assistant", f"🧭 Workflow #{wid} started. I'll message you after each step.")
        return {"ok": True}
    if c["spec"].get("kind") == "schedule":
        sch = make_schedule(c, s["key"])
        store.update_card(cid, status="scheduled", decided_by=s["key"], result=f"schedule #{sch['id']}")
        store.add_message(s["key"], "self", "assistant",
                          f"Scheduled #{sch['id']}: {scheduler.describe(sch)}. Next run {brain.time_until(sch['next_run'])}, with your Flagsmith access.")
        return {"ok": True}
    if c["spec"].get("kind") == "guard":
        gid = guard_agent.start(c, s["key"])
        store.update_card(cid, status="scheduled", decided_by=s["key"], result=f"guard #{gid}")
        store.add_message(s["key"], "self", "assistant", f"🛡️ Guard #{gid} is on: {guard_agent.describe(c['spec']['guard'])}. "
                                                          f"I'll act with your access and tell you.")
        return {"ok": True}
    if c["spec"].get("kind") in ("experiment", "metric"):
        await _run_experiment(c, s["key"], s["token"], s["key"])
        return {"ok": True}
    if c["spec"].get("kind") == "preapproval":
        try:
            until = preapproved.arm(cid, s["key"])
        except ValueError as e:
            store.update_card(cid, status="failed", result=str(e))
            raise HTTPException(400, str(e))
        store.update_card(cid, status="scheduled", decided_by=s["key"], result=f"armed until {until}")
        store.add_message(s["key"], "self", "assistant", f"🔐 Armed: {c['summary'].removeprefix('pre-approve: ')}. Revoke any time: fs revoke {cid}")
        return {"ok": True}
    if c["spec"].get("kind") == "tool":
        try:
            with gateway.acting_as("tools"), obo.grant(s["key"], "tools", obo.scopes_for(c["spec"]), ttl=120, card=cid,
                                                       reason=f"apply card #{cid}"):
                result = await tools_agent.run_card(s["token"], c)
            store.update_card(cid, status="executed", decided_by=s["key"], result=result)
            store.add_message(s["key"], "self", "assistant", f"Done: {result}.")
        except fs.FlagsmithError as e:
            store.update_card(cid, status="failed", result=str(e)[:300])
            store.add_message(s["key"], "self", "assistant", tools_agent.refused(c["spec"]["tool"], e))
        return {"ok": True}
    try:
        with gateway.acting_as(exec_agent(c["spec"])), obo.grant(s["key"], exec_agent(c["spec"]), obo.scopes_for(c["spec"]),
                                                                 ttl=120, card=cid, reason=f"apply card #{cid}"):
            result = await changes.execute(s["token"], c["spec"])
        store.update_card(cid, status="executed", decided_by=s["key"], result=result)
        store.add_message(s["key"], "self", "assistant", f"Done: {c['summary']}.")
        _offer_watch_change(s["key"], c["spec"])
        asyncio.create_task(agent.resume_after_approval(s["key"], cid, auth_for))   # follow-ups the agent saved
    except fs.FlagsmithError as e:
        store.update_card(cid, status="failed", result=str(e)[:300])
        store.add_message(s["key"], "self", "assistant", f"Flagsmith refused that: {str(e)[:160]}")
    return {"ok": True}


async def _run_experiment(c: dict, actor: str, token: str, owner: str, note: str = "") -> bool:
    """Set up and start an experiment with `actor`'s access for this one card, then offer to keep an eye on it."""
    cid = c["id"]
    try:
        with gateway.acting_as("experiments"), obo.grant(actor, "experiments", obo.scopes_for(c["spec"]), ttl=180, card=cid,
                                                         for_whom=None if actor == owner else owner, reason=f"card #{cid}"):
            result = await experiments.execute(token, c["spec"])
    except fs.FlagsmithError as e:
        store.update_card(cid, status="failed", decided_by=actor, result=str(e)[:300])
        store.add_message(owner, "self", "assistant", tools_agent.refused("the experiment", e) if getattr(e, "status", 0) == 403
                          else f"Flagsmith refused part of the experiment setup: {str(e)[:200]}. Anything done before that step stays done.")
        return False
    store.update_card(cid, status="executed", decided_by=actor, decision_note=note, result=result)
    st = c["spec"].get("started")
    by = "" if actor == owner else f"{first(actor)} approved it. "
    store.add_message(owner, "self", "assistant", f"{'🧪 ' if c['spec'].get('kind') == 'experiment' else ''}{by}Done: {result}.")
    if st:
        reads = experiments.results_reads(st["env"], st["id"])
        followups.offer_watch(owner, f"experiment {st['name']} ({st['env']})", call=reads[2], tell_me_when=agent.EXPERIMENT_WATCH,
                              summary_calls=reads, ask="How is this experiment doing: status, users per variation, lift and chance "
                              "to be best for each metric, and any warnings (not enough data yet, traffic not splitting as configured).",
                              prompt="Want me to keep an eye on it? I can tell you when Flagsmith sees a winner, enough data or a "
                                     "traffic problem, or send you a summary on a schedule.")
    asyncio.create_task(agent.resume_after_approval(owner, cid, auth_for))
    return True


def _offer_watch_change(owner: str, spec: dict) -> None:
    """A flag just changed: offer to watch it (unless it's gone or the person already watches it)."""
    if spec.get("action") in ("delete", "archive") or spec.get("env") in (None, "Project") or not spec.get("flag"):
        return
    if any(w["kind"] == "flag" and w["flag"] == spec["flag"] and w["env"] == spec["env"] for w in watcher_agent.list_for(owner)):
        return
    followups.offer_watch(owner, f"{spec['flag']} in {spec['env']}", flag=spec["flag"], env=spec["env"])


def exec_agent(spec: dict) -> str:
    return "cleanup" if spec.get("action") in ("archive", "unarchive", "delete") else "change"


def make_schedule(c: dict, executor: str) -> dict:
    sp, w = c["spec"], c["spec"]["when"]
    return scheduler.create(c["owner"], sp["task"], w["repeat"], w["time"], sp["params"], w.get("day"), w.get("date"),
                            executor=executor, card=c["id"])


class SendReq(BaseModel):
    approver: str
    reason: str = ""


@app.post("/api/cards/{cid}/send")
def send_for_approval(cid: int, body: SendReq, request: Request):
    k = me(request)["key"]
    c = owned(cid, k)
    if c["status"] != "proposed" or c["needs"] != "approval":
        raise HTTPException(400, "this card can't be sent")
    a = body.approver
    if a not in team.PEOPLE or a == k or not team.can_change(a, c["spec"]["env"], store.directory().get(a), changes.required_permission(c["spec"])):
        raise HTTPException(400, "that person can't approve this")
    reason = body.reason.strip() or c["reason"] or ""
    why = next((", ".join(x["why"]) for x in (c["candidates"] or []) if x["key"] == a), "")
    store.update_card(cid, status="sent", approver=a, reason=reason)
    # the approver hears about it straight away, wherever they are (notification, fs alerts, VS Code): no watch needed
    store.add_message(a, "self", "assistant",
                      f"🙋 {team.name(k)} asks you to approve card #{cid}: {c['summary']}." + (f" Reason: {reason}" if reason else "")
                      + f"\n  Approve: fs approve {cid} · Decline: fs decline {cid} · Details: fs approvals")
    if c["spec"].get("kind") == "workflow":
        store.add_message(k, "self", "assistant", f"Sent to {first(a)}'s assistant ({why}). If {first(a)} approves, the rollout runs with their access.")
        store.add_message(k, a, "assistant", f"Rollout request for {first(a)}: {c['summary']}.", card=cid)
        store.add_message(a, k, "peer", f"Hi {first(a)}, {first(k)} would like to run this rollout: {c['summary']}. Each step runs on its own "
                                        f"with your access, with a health check before each." + (f" Reason: {reason}" if reason else ""), card=cid)
        return {"ok": True}
    if c["spec"].get("kind") == "schedule":
        when = c["spec"]["when"]["label"]
        store.add_message(k, "self", "assistant", f"Sent to {first(a)}'s assistant ({why}). If {first(a)} approves, it runs {when} with their access.")
        store.add_message(k, a, "assistant", f"Scheduled request for {first(a)}: {c['summary']}.", card=cid)
        store.add_message(a, k, "peer", f"Hi {first(a)}, {first(k)} would like this scheduled: {c['summary']}. It needs your Flagsmith "
                                        f"access and would run {when} as you." + (f" Reason: {reason}" if reason else ""), card=cid)
        return {"ok": True}
    # requester side
    store.add_message(k, "self", "assistant", f"Sent to {first(a)}'s assistant ({why}). I'll tell you when {first(a)} decides.")
    store.add_message(k, a, "assistant", f"Request for {first(a)}: {c['summary']}." + (f" Reason: {reason}" if reason else ""), card=cid)
    # approver side: the requester's assistant writes into the approver's chat with it
    imp = c["impact"]
    store.add_message(a, k, "peer",
                      f"Hi {first(a)}, {first(k)} would like: {c['summary']}. "
                      f"Affects {imp['audience']}; {imp['reach']}." + (f" Reason: {reason}" if reason else "")
                      + f" {first(k)} can't do this in {c['spec']['env']} themselves.", card=cid)
    return {"ok": True}


class Decide(BaseModel):
    approve: bool
    segment: str | None = None   # approve for a narrower audience
    note: str = ""


@app.post("/api/cards/{cid}/decide")
async def decide(cid: int, body: Decide, request: Request):
    s = me(request)
    a = s["key"]
    c = store.card(cid)
    if not c or c["approver"] != a or c["status"] != "sent":
        raise HTTPException(400, "nothing to decide")
    k = c["owner"]
    note = body.note.strip()
    if c["spec"].get("kind") == "guard":
        if not body.approve:
            store.update_card(cid, status="declined", decided_by=a, decision_note=note)
            store.add_message(k, "self", "assistant", f"{first(a)} declined the guard ({c['summary']})." + (f" “{note}”" if note else ""))
            return {"ok": True}
        gid = guard_agent.start(c, a)
        store.update_card(cid, status="scheduled", decided_by=a, decision_note=note, result=f"guard #{gid}")
        store.add_message(a, k, "assistant", f"Pre-approved guard #{gid}. If it trips, it switches the flag with my access." + (f" {note}" if note else ""))
        store.add_message(k, a, "peer", f"{first(a)} pre-approved it: guard #{gid} is on.", card=cid)
        store.add_message(k, "self", "assistant", f"🛡️ {first(a)} pre-approved it. Guard #{gid} is on: {guard_agent.describe(c['spec']['guard'])} (acts as {first(a)}).")
        return {"ok": True}
    if c["spec"].get("kind") == "workflow":
        if not body.approve:
            store.update_card(cid, status="declined", decided_by=a, decision_note=note)
            store.add_message(k, "self", "assistant", f"{first(a)} declined the rollout ({c['summary']})." + (f" “{note}”" if note else ""))
            store.add_message(k, a, "peer", f"{first(a)} declined: {c['summary']}.", card=cid)
            return {"ok": True}
        wid = workflow_agent.start(c, a)
        store.update_card(cid, status="scheduled", decided_by=a, decision_note=note, result=f"workflow #{wid}")
        store.add_message(a, k, "assistant", f"Approved. Workflow #{wid} runs with my access, step by step." + (f" {note}" if note else ""))
        store.add_message(k, a, "peer", f"{first(a)} approved the rollout: workflow #{wid} is running.", card=cid)
        store.add_message(k, "self", "assistant", f"🧭 {first(a)} approved. Workflow #{wid} started; I'll message you after each step.")
        return {"ok": True}
    if c["spec"].get("kind") == "preapproval":
        if not body.approve:
            store.update_card(cid, status="declined", decided_by=a, decision_note=note)
            preapproved.revoke(k, cid)
            store.add_message(k, "self", "assistant", f"{first(a)} declined the pre-approval ({c['summary']})." + (f" “{note}”" if note else ""))
            return {"ok": True}
        if not changes.allowed(s["perms"], {"env": c["spec"]["env"], "action": c["spec"]["action"], "segment": None}):
            raise HTTPException(403, "Flagsmith says you can't make this change, so you can't pre-approve it")
        try:
            until = preapproved.arm(cid, a)
        except ValueError as e:
            raise HTTPException(400, str(e))
        store.update_card(cid, status="scheduled", decided_by=a, decision_note=note, result=f"armed until {until}")
        store.add_message(k, "self", "assistant", f"🔐 {first(a)} pre-approved it: {c['summary'].removeprefix('pre-approve: ')} "
                                                  f"(runs with {first(a)}'s access). Revoke any time: fs revoke {cid}")
        store.add_message(a, "self", "assistant", f"You pre-approved {first(k)}'s card #{cid} until {until}. Revoke any time: fs revoke {cid}")
        return {"ok": True}
    if c["spec"].get("kind") in ("experiment", "metric"):
        if not body.approve:
            store.update_card(cid, status="declined", decided_by=a, decision_note=note)
            store.add_message(k, "self", "assistant", f"{first(a)} declined the experiment ({c['summary']})." + (f" “{note}”" if note else ""))
            store.add_message(k, a, "peer", f"{first(a)} declined: {c['summary']}.", card=cid)
            return {"ok": True}
        if not (s["perms"].get(c["spec"]["env"]) or {}).get("admin"):
            raise HTTPException(403, "Running an experiment needs environment admin, and Flagsmith says you aren't one here")
        ok = await _run_experiment(c, a, s["token"], k, note=note)
        store.add_message(k, a, "peer", f"{first(a)} approved: {c['summary']}" + (" is running." if ok else ", but Flagsmith refused it."), card=cid)
        return {"ok": ok}
    if c["spec"].get("kind") == "schedule":
        if not body.approve:
            store.update_card(cid, status="declined", decided_by=a, decision_note=note)
            store.add_message(k, "self", "assistant", f"{first(a)} declined your scheduled request ({c['summary']})." + (f" “{note}”" if note else ""))
            store.add_message(k, a, "peer", f"{first(a)} declined: {c['summary']}." + (f" “{note}”" if note else ""), card=cid)
            return {"ok": True}
        if c["spec"]["task"] == "flag_change" and not changes.allowed(s["perms"], c["spec"]["params"]):
            raise HTTPException(403, "Flagsmith says you can't make this change")
        sch = make_schedule(c, a)
        store.update_card(cid, status="scheduled", decided_by=a, decision_note=note, result=f"schedule #{sch['id']}")
        store.add_message(a, k, "assistant", f"Approved. Scheduled #{sch['id']}: it runs {c['spec']['when']['label']} with my access." + (f" {note}" if note else ""))
        store.add_message(a, "self", "assistant", f"You approved {first(k)}'s job #{sch['id']}: {scheduler.describe(sch)}. It will run with your access.")
        store.add_message(k, a, "peer", f"{first(a)} approved it: {c['summary']} is scheduled.", card=cid)
        store.add_message(k, "self", "assistant", f"{first(a)} approved. Scheduled #{sch['id']}: {scheduler.describe(sch)} (runs as {first(a)}).")
        return {"ok": True}
    if not body.approve:
        store.update_card(cid, status="declined", decided_by=a, decision_note=note)
        store.add_message(a, k, "assistant", f"Declined: {c['summary']}." + (f" {note}" if note else ""))
        store.add_message(k, a, "peer", f"{first(a)} declined: {c['summary']}." + (f" “{note}”" if note else ""), card=cid)
        store.add_message(k, "self", "assistant", f"{first(a)} declined your request ({c['summary']})." + (f" Their note: “{note}”" if note else ""))
        return {"ok": True}
    spec = dict(c["spec"])
    narrowed = None
    if body.segment and body.segment != spec.get("segment"):
        narrowed = body.segment
        spec["segment"] = body.segment
        try:
            spec = await changes.normalize(s["token"], spec | {"environment": spec["env"]})
        except changes.InvalidChange as e:
            raise HTTPException(400, str(e))
    if not changes.allowed(s["perms"], spec):   # re-check the approver really can, right now
        raise HTTPException(403, "Flagsmith says you can't make this change")
    store.update_card(cid, status="approved", decided_by=a, decision_note=note, spec=spec,
                      summary=changes.summary(spec))
    try:
        # the approver lends their access for this one card, for two minutes
        with gateway.acting_as(exec_agent(spec)), obo.grant(a, exec_agent(spec), obo.scopes_for(spec), ttl=120, card=cid,
                                                           for_whom=k, reason=f"approved card #{cid} for {k}"):
            result = await changes.execute(s["token"], spec)
    except fs.FlagsmithError as e:
        store.update_card(cid, status="failed", result=str(e)[:300])
        store.add_message(a, k, "assistant", f"Flagsmith refused it: {str(e)[:160]}")
        store.add_message(k, "self", "assistant", f"{first(a)} approved, but Flagsmith refused the change: {str(e)[:160]}")
        return {"ok": False}
    store.update_card(cid, status="executed", result=result)
    when = time.strftime("%H:%M")
    extra = f" Approved for {narrowed} only (narrower than asked)." if narrowed else ""
    store.add_message(a, k, "assistant", f"Approved and applied at {when}: {changes.summary(spec)}.{extra}" + (f" {note}" if note else ""))
    store.add_message(k, a, "peer", f"{first(a)} approved at {when}: {changes.summary(spec)} is live.{extra}" + (f" “{note}”" if note else ""), card=cid)
    store.add_message(k, "self", "assistant", f"Good news: {first(a)} approved it at {when}. {changes.summary(spec)} is live.{extra}")
    _offer_watch_change(k, spec)
    asyncio.create_task(agent.resume_after_approval(k, cid, auth_for))   # follow-ups the requester's agent saved
    return {"ok": True}


@app.get("/api/flag/{name}")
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


@app.get("/api/approvals")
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


@app.post("/api/cards/{cid}/cancel")
def cancel(cid: int, request: Request):
    k = me(request)["key"]
    c = owned(cid, k)
    if c["status"] not in ("proposed", "sent"):
        raise HTTPException(400, "can't cancel now")
    store.update_card(cid, status="cancelled")
    if c["approver"]:
        store.add_message(c["approver"], k, "peer", f"{first(k)} withdrew the request: {c['summary']}.", card=cid)
    return {"ok": True}


# ---------------- watches ----------------

@app.get("/api/watches")
def watches(request: Request):
    k = me(request)["key"]
    out = []
    for w in watcher_agent.list_for(k):
        out.append({"id": w["id"], "describe": watcher_agent.describe(w), "text": w.get("text"),
                    "until": brain.time_until(w["expires"]) if w.get("expires") else None, "created": w["created"]})
    for w in watch_engine.active(k):
        out.append({"id": f"e{w['id']}", "describe": w["label"] + f" · fired {w['fired']}×" * bool(w["fired"]), "text": w["text"],
                    "until": brain.time_until(w["expires"]) if w.get("expires") else None, "created": w["created"]})
    return {"watches": out}


@app.post("/api/watches/{wid}/stop")
def watch_stop(wid: str, request: Request):
    k = me(request)["key"]
    ok = watch_engine.stop(k, int(wid[1:])) if wid.lower().startswith("e") else watcher_agent.stop(k, int(wid))
    preapproved.revoke_for_watch(k, wid.lower())
    if not ok:
        raise HTTPException(404, f"You have no active watch #{wid}")
    return {"ok": True}


@app.get("/api/preapprovals")
def preapprovals_list(request: Request):
    k = me(request)["key"]
    return {"preapprovals": [{"card": p["card"], "watch": p["watch"], "status": p["status"], "owner": team.name(p["owner"]),
                              "approver": team.name(p["approver"]) if p["approver"] else None, "valid_until": p["valid_until"],
                              "runs_left": p["runs_left"], "what": preapproved.describe(p["action"], f"watch #{p['watch']}"),
                              "last_result": p["last_result"]} for p in preapproved.for_person(k)]}


@app.post("/api/preapprovals/{card_id}/revoke")
def preapprovals_revoke(card_id: int, request: Request):
    k = me(request)["key"]
    if not preapproved.revoke(k, card_id):
        raise HTTPException(404, f"No active pre-approval #{card_id} of yours")
    c = store.card(card_id)
    if c and c["status"] in ("proposed", "sent", "scheduled"):
        store.update_card(card_id, status="cancelled", result="revoked")
    return {"ok": True}


@app.get("/api/alerts")
def alerts(request: Request, after: int = 0, limit: int = 50):
    """Structured alerts (for fs alerts, the VS Code extension, anything): newest last."""
    k = me(request)["key"]
    with watch_engine.conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM alerts WHERE owner=? AND id>? ORDER BY id DESC LIMIT ?", (k, after, limit))]
    for r in rows:
        r["body"] = __import__("json").loads(r["body"])
    return {"alerts": list(reversed(rows)), "feed": {"last_event_seconds_ago": round(time.time() - watch_engine.LAST_EVENT["ts"])
                                                     if watch_engine.LAST_EVENT["ts"] else None}}


@app.get("/api/alerts/link")
def alerts_link(request: Request, focus: int | None = None):
    """A link to your alert history that opens without signing in (for notification clicks)."""
    from . import alerts_page
    return {"url": alerts_page.link(str(request.base_url).rstrip("/"), me(request)["key"], focus)}


@app.get("/alerts")
def alerts_history(request: Request, u: str = "", t: str = "", focus: int | None = None):
    """The page a notification click opens: your alerts, newest first, the clicked one highlighted."""
    from fastapi.responses import HTMLResponse
    from . import alerts_page
    sid = request.cookies.get("sy_sid", "")
    owner = u if alerts_page.valid(u, t) else ((SESS.get(sid) or _restore_session(sid) or {}).get("key"))
    if not owner:
        raise HTTPException(401, "This link isn't valid. Open it from an fs notification, or run: fs alerts --history")
    with watch_engine.conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM alerts WHERE owner=? ORDER BY id DESC LIMIT 200", (owner,))]
    ago = round(time.time() - watch_engine.LAST_EVENT["ts"]) if watch_engine.LAST_EVENT["ts"] else None
    return HTMLResponse(alerts_page.render(owner, rows, focus, ago), headers={"Cache-Control": "no-store"})


@app.post("/api/alerts/{aid}/read")
def alert_read(aid: int, request: Request):
    with watch_engine.conn() as c:
        c.execute("UPDATE alerts SET read=1 WHERE id=? AND owner=?", (aid, me(request)["key"]))
    return {"ok": True}


# ---------------- schedules ----------------

@app.get("/api/schedules")
def schedules(request: Request):
    k = me(request)["key"]
    out = []
    for x in scheduler.list_for(k):
        out.append({"id": x["id"], "describe": x["describe"], "enabled": bool(x["enabled"]), "task": x["task"],
                    "next_in": brain.time_until(x["next_run"]) if x["enabled"] and x["next_run"] else None,
                    "last": x["last_summary"]})
    return {"schedules": out}


@app.post("/api/schedules/{sid}/{what}")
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
            asyncio.create_task(scheduler.run_one(sch, auth_for, brain.propose))
        else:
            raise HTTPException(404)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


CONNECTORS = {
    "ldap": {"title": "Company directory (LDAP)", "what": "Titles, teams and managers: “who's my lead”, escalating to an approver's lead",
             "scope": "shared", "how": "Connected by an organisation admin with a read-only account"},
    "slack": {"title": "Slack", "what": "Requests and approvals where your team already works", "scope": "personal",
              "how": "Coming next"},
}


@app.get("/api/connectors")
def connectors(request: Request):
    """What's connected, for this person: never any secret."""
    from . import vault
    k = me(request)["key"]
    have = {c["connector"]: c for c in vault.listing(k)}
    is_admin = team.PEOPLE.get(k, {}).get("org_role") == "admin"
    out = []
    for name, info in CONNECTORS.items():
        c = have.get(name)
        out.append({"name": name, **info, "connected": bool(c), "since": c and c["connected"], "last_used": c and c["last_used"],
                    "label": c and c["label"], "can_disconnect": bool(c) and (not c["shared"] or is_admin)})
    return {"connectors": out}


@app.post("/api/connectors/{name}/disconnect")
def disconnect(name: str, request: Request):
    from . import vault
    k = me(request)["key"]
    shared = CONNECTORS.get(name, {}).get("scope") == "shared"
    if shared and team.PEOPLE.get(k, {}).get("org_role") != "admin":
        raise HTTPException(403, "Only an organisation admin can disconnect a shared connector")
    return {"ok": vault.delete(vault.ORG if shared else k, name)}


@app.get("/api/agents")
def agents(request: Request):
    me(request)
    with store.conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS agent_calls (id INTEGER PRIMARY KEY, ts REAL, agent TEXT, tool TEXT, args TEXT, allowed INTEGER, ok INTEGER)")
        recent = [dict(r) for r in c.execute("SELECT ts, agent, tool, allowed, ok FROM agent_calls ORDER BY id DESC LIMIT 25")]
    return {"agents": [{"key": k, **v} for k, v in gateway.AGENTS.items()], "recent": recent}
