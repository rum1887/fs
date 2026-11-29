"""Signing in and out, and choosing a project. Signing in uses the person's own Flagsmith email and password; the
token stays in this fs (memory and the encrypted vault) and every Flagsmith call made for them uses it."""
from __future__ import annotations

import secrets

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .. import changes, obo, store, team
from .. import flagsmith as fs
from ..sessions import PERMS, SESS, SESSION_SECONDS, TOKENS, forget, me, persist, project_choices, save_project, saved_project

router = APIRouter()
first = team.first


@router.get("/api/projects")
def projects(request: Request):
    s = me(request)
    return {"current": s["ws"]["project"], "projects": project_choices(fs.discover_workspaces(s["token"]))}


class ProjectPick(BaseModel):
    project: int


@router.post("/api/project")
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
    save_project(s.get("email") or team.PEOPLE.get(s["key"], {}).get("email", s["key"]), s["key"], w)
    return {"ok": True, "project": w["project_name"]}


class Login(BaseModel):
    email: str
    password: str
    tz: str | None = None   # the browser's time zone, e.g. "Asia/Kolkata"
    project: int | None = None   # chosen from the list when the person has several projects


@router.post("/api/login")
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
              or next((w for w in wss if w["project"] == saved_project(email)), None)        # picked before
              or next((w for w in wss if w["project"] == fs._DEFAULT_WS["project"]), None)    # the deployment's default
              or (wss[0] if len(wss) == 1 else None))
    if not chosen:
        return JSONResponse({"choose_project": project_choices(wss)})
    return start_session(token, email, body.tz, chosen, wss)


def start_session(token: str, email: str, tz: str | None, chosen: dict, wss: list[dict]) -> JSONResponse:
    with fs.workspace(chosen):
        team.discover(token, max_age=0)        # who's in the organisation and who can do what, read live with their token
        key = team.email_to_key(email)
        if not key:
            raise HTTPException(403, "That account isn't a member of this Flagsmith organisation")
        team.set_timezone(key, tz)
        perms = fs.my_permissions(token)
    store.publish_permissions(key, perms)  # what others' assistants see
    save_project(email, key, chosen)
    sid = secrets.token_urlsafe(24)
    SESS[sid] = {"key": key, "token": token, "perms": perms, "ws": chosen, "email": email}
    persist(sid, SESS[sid])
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
                          f"if something needs someone else's OK, I'll find the right person and ask them.")
    r = JSONResponse({"key": key, "name": team.name(key), "project": chosen["project_name"],
                      "projects": project_choices(wss) if len(wss) > 1 else []})
    r.set_cookie("sy_sid", sid, httponly=True, samesite="lax", max_age=SESSION_SECONDS)
    return r


@router.post("/api/logout")
def logout(request: Request):
    """Sign out everywhere: end the session, revoke open grants, drop the stored token, and invalidate it in Flagsmith."""
    s = SESS.pop(request.cookies.get("sy_sid", ""), None)
    if s:
        k = s["key"]
        for sid in [i for i, x in SESS.items() if x["key"] == k]:
            SESS.pop(sid, None)
        TOKENS.pop(k, None)
        forget(k)
        tok = obo.forget(k)
        from ..config import CFG
        # Flagsmith has one API token per user, shared with the Flagsmith dashboard: invalidating it signs them out there too
        if tok and CFG.get("auth", {}).get("logout_flagsmith"):
            try:
                httpx.post(f"{fs.API}/auth/logout/", headers={"Authorization": f"Token {tok}"}, timeout=5)
            except httpx.HTTPError:
                pass
    return {"ok": True}
