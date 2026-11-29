"""Who is signed in: sessions (they survive a restart; the Flagsmith token stays in the encrypted vault, never in the
database), each person's chosen project, and the token background jobs use for them."""
from __future__ import annotations

import json
import time

from fastapi import HTTPException, Request

from . import obo, store

SESSION_SECONDS = 60 * 60 * 24 * 14      # sign-ins last two weeks (watches keep running regardless)
SESS: dict[str, dict] = {}      # sid -> {key, token, perms, ws, email}
TOKENS: dict[str, str] = {}     # person -> latest token: their clicks and their scheduled tasks act with it
PERMS: dict[str, dict] = {}


def auth_for(owner: str) -> dict | None:
    """Background jobs run with the person's own Flagsmith token, from the broker (memory, else the encrypted vault)."""
    tok = TOKENS.get(owner) or obo.token_for(owner)
    if not tok:
        return None
    TOKENS[owner] = tok
    return {"token": tok, "perms": PERMS.get(owner) or store.directory().get(owner) or {}, "ws": ws_of(owner)}


def _sid_hash(sid: str) -> str:
    import hashlib
    return hashlib.sha256(sid.encode()).hexdigest()


def persist(sid: str, sess: dict) -> None:
    """Sign-ins survive a restart: the session (no token) goes to the DB under a hash of its id; the Flagsmith
    token stays only in the encrypted vault."""
    with store.conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS sessions (sid TEXT PRIMARY KEY, data TEXT, expires REAL)")
        c.execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))
        c.execute("INSERT OR REPLACE INTO sessions VALUES (?,?,?)",
                  (_sid_hash(sid), json.dumps({k: v for k, v in sess.items() if k != "token"}), time.time() + SESSION_SECONDS))


def restore(sid: str) -> dict | None:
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


def forget(key: str) -> None:
    with store.conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS sessions (sid TEXT PRIMARY KEY, data TEXT, expires REAL)")
        for r in c.execute("SELECT sid, data FROM sessions").fetchall():
            if json.loads(r["data"]).get("key") == key:
                c.execute("DELETE FROM sessions WHERE sid=?", (r["sid"],))


def me(request: Request) -> dict:
    sid = request.cookies.get("sy_sid", "")
    s = SESS.get(sid) or restore(sid)
    if not s:
        raise HTTPException(401, "not logged in")
    store.touch(s["key"])
    return s


def saved_project(email: str) -> int | None:
    with store.conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS chosen_projects (email TEXT PRIMARY KEY, project INTEGER, ws TEXT)")
        r = c.execute("SELECT project FROM chosen_projects WHERE email=?", (email,)).fetchone()
    return r["project"] if r else None


def save_project(email: str, key: str, w: dict) -> None:
    with store.conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS chosen_projects (email TEXT PRIMARY KEY, project INTEGER, ws TEXT)")
        c.execute("INSERT INTO chosen_projects VALUES (?,?,?) ON CONFLICT(email) DO UPDATE SET project=excluded.project, ws=excluded.ws",
                  (email, w["project"], json.dumps(w)))
        c.execute("CREATE TABLE IF NOT EXISTS person_ws (who TEXT PRIMARY KEY, ws TEXT)")
        c.execute("INSERT INTO person_ws VALUES (?,?) ON CONFLICT(who) DO UPDATE SET ws=excluded.ws", (key, json.dumps(w)))


def ws_of(key: str) -> dict | None:
    """The project a person works in (background jobs run there)."""
    for s in SESS.values():
        if s["key"] == key and s.get("ws"):
            return s["ws"]
    with store.conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS person_ws (who TEXT PRIMARY KEY, ws TEXT)")
        r = c.execute("SELECT ws FROM person_ws WHERE who=?", (key,)).fetchone()
    return json.loads(r["ws"]) if r else None


def project_choices(wss: list[dict]) -> list[dict]:
    return [{"project": w["project"], "project_name": w["project_name"], "org_name": w["org_name"], "environments": list(w["envs"]),
             "environment_keys": {e["key"]: n for n, e in w["envs"].items()}} for w in wss]


def owned(cid: int, k: str) -> dict:
    c = store.card(cid)
    if not c or c["owner"] != k:
        raise HTTPException(404)
    return c
