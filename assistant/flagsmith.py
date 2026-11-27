"""Flagsmith access for one person, with their own token.

Reads and writes go through Flagsmith's official MCP server (HTTP mode), which forwards the
person's `Authorization: Token ...` to Flagsmith, so Flagsmith enforces their permissions.
Login and "my permissions" use the REST API (the MCP server has no tools for those).
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import re
import os
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

from .config import HOME as _HOME, CFG as _APP_CFG  # noqa: E402
ROOT = Path(__file__).resolve().parent.parent
_ENVFILE = _HOME / ".flagsmith-users.env"   # written by scripts/setup_flagsmith.py; environment variables win (Docker)
CFG = dict(l.split("=", 1) for l in _ENVFILE.read_text().splitlines() if "=" in l and not l.startswith("#")) if _ENVFILE.exists() else {}
CFG.update({k: v for k, v in os.environ.items() if k in ("FLAGSMITH_API_URL", "PROJECT_ID", "DEV_ENV_ID", "DEV_ENV_KEY",
                                                         "PROD_ENV_ID", "PROD_ENV_KEY", "WEBHOOK_SECRET") and v})
API = (CFG.get("FLAGSMITH_API_URL") or _APP_CFG["flagsmith"].get("api_url") or "https://api.flagsmith.com").rstrip("/") + "/api/v1"
from .config import CFG as _CFG  # noqa: E402
MCP_URL = _CFG["flagsmith"]["mcp_url"]
# ---------------- the workspace: which organisation, project and environments this person is working in ----------------
# Chosen at sign-in from the person's own Flagsmith projects; environments are discovered, whatever they're called.
# The local settings file (if any) only provides a default for scripts and tests.
_DEFAULT_WS = {"org": CFG.get("ORGANISATION_ID"), "project": int(CFG["PROJECT_ID"]) if CFG.get("PROJECT_ID") else None,
               "project_name": "default", "envs": {}}
if CFG.get("DEV_ENV_ID"):
    _DEFAULT_WS["envs"]["Development"] = {"id": int(CFG["DEV_ENV_ID"]), "key": CFG["DEV_ENV_KEY"]}
if CFG.get("PROD_ENV_ID"):
    _DEFAULT_WS["envs"]["Production"] = {"id": int(CFG["PROD_ENV_ID"]), "key": CFG["PROD_ENV_KEY"]}
_WS = contextvars.ContextVar("flagsmith_workspace", default=None)


def ws() -> dict:
    return _WS.get() or _DEFAULT_WS


class workspace:
    """with / async with flagsmith.workspace(ws): every call inside uses that project and its environments."""

    def __init__(self, w: dict | None):
        self.w = w

    def __enter__(self):
        self.t = _WS.set(self.w or _WS.get() or _DEFAULT_WS)
        return self.w

    def __exit__(self, *exc):
        _WS.reset(self.t)

    async def __aenter__(self):
        return self.__enter__()

    async def __aexit__(self, *exc):
        self.__exit__()


def use_workspace(w: dict | None) -> None:
    """For background loops: from here on in this task, work in this project (each job sets its owner's)."""
    if w:
        _WS.set(w)


class _Envs(dict):
    """fs.ENVS: the current workspace's environments, {name: {"id", "key"}}, in Flagsmith's order."""

    def _d(self):
        return ws()["envs"]

    def __getitem__(self, k): return self._d()[k]
    def __iter__(self): return iter(self._d())
    def __len__(self): return len(self._d())
    def __contains__(self, k): return k in self._d()
    def get(self, k, default=None): return self._d().get(k, default)
    def items(self): return self._d().items()
    def keys(self): return self._d().keys()
    def values(self): return self._d().values()
    def __repr__(self): return repr(self._d())


ENVS = _Envs()


def __getattr__(name):           # fs.PID / fs.ORG follow the current workspace
    if name == "PID":
        return ws()["project"]
    if name == "ORG":
        return ws()["org"]
    raise AttributeError(name)


PROD_RX = re.compile(r"prod|production|live|prd|main|master", re.I)
DEV_RX = re.compile(r"dev|development|develop", re.I)


def prod() -> str:
    """The production-like environment: by name (prod, live, main…), else the last one."""
    names = list(ENVS)
    return next((n for n in names if PROD_RX.search(n)), names[-1] if names else "Production")


def dev() -> str:
    """The main non-production environment: named dev/development if there is one, else the first that isn't production."""
    p = prod()
    others = [n for n in ENVS if n != p]
    return next((n for n in others if DEV_RX.search(n)), others[0] if others else p)


def env_alias(word: str | None) -> str | None:
    """'prod', 'live', 'staging', 'QA', an exact name… -> one of this project's environment names (or None)."""
    w = (word or "").strip().lower()
    if not w:
        return None
    for n in ENVS:
        if n.lower() == w:
            return n
    for n in ENVS:
        if w in n.lower() or n.lower() in w:
            return n
    if re.fullmatch(r"prod|production|live|prd", w):
        return prod()
    if re.fullmatch(r"dev|development|develop", w):
        return dev()
    return None


def env_from_text(text: str) -> str | None:
    """The environment a sentence mentions, if any."""
    low = (text or "").lower()
    for n in sorted(ENVS, key=len, reverse=True):
        if re.search(rf"\b{re.escape(n.lower())}\b", low):
            return n
    if re.search(r"\b(prod|production|prd)\b", low):
        return prod()
    if re.search(r"\b(dev|development)\b", low):
        return dev()
    for word in re.findall(r"\b(staging|stage|qa|test|testing|sandbox|uat|preview)\b", low):
        if (n := env_alias(word)):
            return n
    return None


def discover_workspaces(token: str) -> list[dict]:
    """Every project this person can see, across their organisations, with its environments (REST: MCP has no org listing
    we can rely on for this, and this runs at sign-in before any agent acts)."""
    out = []
    with httpx.Client(base_url=API, headers={"Authorization": f"Token {token}"}, timeout=10) as c:
        orgs = c.get("/organisations/").json()
        orgs = orgs.get("results", orgs) if isinstance(orgs, dict) else orgs
        for o in orgs:
            projs = c.get("/projects/", params={"organisation": o["id"]}).json()
            for p in (projs.get("results", projs) if isinstance(projs, dict) else projs):
                envs = c.get("/environments/", params={"project": p["id"]}).json()
                envs = envs.get("results", envs) if isinstance(envs, dict) else envs
                out.append({"org": o["id"], "org_name": o["name"], "project": p["id"], "project_name": p["name"],
                            "envs": {e["name"]: {"id": e["id"], "key": e["api_key"]} for e in envs}})
    return out


class FlagsmithError(Exception):
    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status


def login(email: str, password: str) -> str:
    r = httpx.post(API + "/auth/login/", json={"email": email, "password": password}, timeout=10)
    if r.status_code != 200:
        raise FlagsmithError("Flagsmith did not accept that email and password", r.status_code)
    return r.json()["key"]


def my_permissions(token: str) -> dict:
    """{env: {"admin": bool, "permissions": [...]}, "project": {...}} as Flagsmith reports for this person."""
    h = {"Authorization": f"Token {token}"}
    out = {}
    with httpx.Client(base_url=API, headers=h, timeout=10) as c:
        for name, e in ENVS.items():
            r = c.get(f"/environments/{e['key']}/my-permissions/")
            out[name] = r.json() if r.status_code == 200 else {"admin": False, "permissions": []}
        r = c.get(f"/projects/{ws()['project']}/my-permissions/")
        out["project"] = r.json() if r.status_code == 200 else {"admin": False, "permissions": []}
    return out


def _payload(res) -> dict | list:
    sc = getattr(res, "structured_content", None)
    if sc is not None:
        return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc
    for c in res.content or []:
        if c.type == "text":
            try:
                return json.loads(c.text)
            except json.JSONDecodeError:
                return {"text": c.text}
    return {}


# ---------------- one MCP connection + a read cache per conversation turn ----------------
_TURN = contextvars.ContextVar("flagsmith_turn", default=None)


class turn:
    """async with flagsmith.turn(token): ... every MCP call inside shares one connection, and identical reads are
    answered from a cache until something is written. Without it, each call opens its own connection."""

    def __init__(self, token: str):
        self.token = token

    async def __aenter__(self):
        self.state = {"token": self.token, "session": None, "stack": contextlib.AsyncExitStack(), "cache": {}, "lock": asyncio.Lock()}
        self.var = _TURN.set(self.state)
        return self

    async def __aexit__(self, *exc):
        _TURN.reset(self.var)
        try:
            await self.state["stack"].aclose()
        except Exception:
            pass


async def _turn_session(token: str):
    st = _TURN.get()
    if not st or st["token"] != token:
        return None, None
    async with st["lock"]:        # parallel calls in one turn open the connection once
        if st["session"] is None:
            client = create_mcp_http_client(headers={"Authorization": f"Token {token}"})
            streams = await st["stack"].enter_async_context(streamable_http_client(MCP_URL, http_client=client))
            st["session"] = await st["stack"].enter_async_context(ClientSession(streams[0], streams[1]))
            await st["session"].initialize()
    return st["session"], st


def _is_read(tool: str) -> bool:
    return tool.startswith(("list_", "get_"))


async def mcp_call(token: str, tool: str, args: dict):
    """One Flagsmith MCP tool call as this person, on behalf of the current agent (logged by the gateway)."""
    from . import gateway, obo
    agent = gateway.check(tool)
    try:
        obo.check(token, tool, args)       # the broker: refuse anything the current delegation grant doesn't allow
    except obo.NotDelegated:
        gateway.log(agent, tool, args, allowed=False, ok=False)
        raise
    session, st = await _turn_session(token)
    key = (tool, json.dumps(args, sort_keys=True, default=str))
    if st is not None and _is_read(tool) and key in st["cache"]:
        return st["cache"][key]
    if session is not None:
        try:
            res = await session.call_tool(tool, args)
        except Exception:        # the turn's connection went away: fall back to a fresh one for this call
            session = None
    if session is None:
        client = create_mcp_http_client(headers={"Authorization": f"Token {token}"})
        async with streamable_http_client(MCP_URL, http_client=client) as streams:
            async with ClientSession(streams[0], streams[1]) as s:
                await s.initialize()
                res = await s.call_tool(tool, args)
    if st is not None and not _is_read(tool):
        st["cache"].clear()       # anything written invalidates what we read earlier in the turn
    out = _payload(res)
    if st is not None and _is_read(tool) and not res.is_error:
        st["cache"][key] = out
    if agent == "tools" or tool not in ("list_project_features", "list_project_segments", "list_feature_segments"):  # keep the log readable
        gateway.log(agent, tool, args, ok=not res.is_error)
    if res.is_error:
        text = out.get("text", str(out)) if isinstance(out, dict) else str(out)
        status = 403 if "403" in text else 404 if "404" in text else None
        raise FlagsmithError(text, status)
    return out


async def list_tools(token: str) -> list:
    client = create_mcp_http_client(headers={"Authorization": f"Token {token}"})
    async with streamable_http_client(MCP_URL, http_client=client) as streams:
        async with ClientSession(streams[0], streams[1]) as s:
            await s.initialize()
            return (await s.list_tools()).tools


async def reads(token: str, feature_id: int, env: str, days: int = 7) -> int | None:
    """How often SDKs read this flag in `env` over the last `days` days, from Flagsmith's own analytics.
    None if Flagsmith has no analytics for it (then callers fall back to the app's event log)."""
    import datetime as _dt
    try:
        rows = await mcp_call(token, "get_feature_evaluation_data", {"project_pk": ws()['project'], "id": feature_id, "environment_id": ENVS[env]["id"]})
    except FlagsmithError:
        return None
    rows = rows if isinstance(rows, list) else rows.get("results", []) if isinstance(rows, dict) else []
    since = (_dt.date.today() - _dt.timedelta(days=days)).isoformat()
    return sum(r.get("count", 0) for r in rows if str(r.get("day", "")) >= since)


async def split(token: str, env: str, name: str) -> dict:
    """A multivariate flag's percentage split in one environment.
    MCP has no read that returns the per-environment weights' ids, so this one read uses the REST API (same token)."""
    f = next(x for x in await flags(token, env) if x["name"] == name)
    from . import obo
    obo.check(token, "rest:read/featurestates", {})
    opts = await mcp_call(token, "list_feature_multivariate_options", {"project_pk": ws()['project'], "feature_pk": f["id"]})
    opts = {o["id"]: o for o in (opts.get("results", []) if isinstance(opts, dict) else opts)}
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(f"{API}/environments/{ENVS[env]['key']}/featurestates/{f['state_id']}/", headers={"Authorization": f"Token {token}"})
    st = r.json() if r.status_code == 200 else {}
    vals = [{"id": v["id"], "option": v["multivariate_feature_option"], "value": opts.get(v["multivariate_feature_option"], {}).get("string_value"),
             "percent": v["percentage_allocation"]} for v in st.get("multivariate_feature_state_values", [])]
    return {"feature": f, "options": opts, "values": vals}


async def health(token: str, flag: str, env: str) -> dict | None:
    """The latest Flagsmith Feature Health event for a flag in an environment (MCP get_feature_health_events):
    {"status": healthy|unhealthy, "reason": text, "value": the first % in the reason, "at": unix time}. None if none."""
    import datetime as _dt
    rows = await mcp_call(token, "get_feature_health_events", {"project_pk": ws()["project"]})
    rows = rows if isinstance(rows, list) else rows.get("results", []) if isinstance(rows, dict) else []
    fid = next((f["id"] for f in await flags(token, env) if f["name"] == flag), None)
    eid = ENVS[env]["id"] if env in ENVS else None
    evs = [e for e in rows if e.get("feature") == fid and e.get("environment") in (eid, None)]
    if not evs:
        return None
    e = max(evs, key=lambda x: x.get("created_at") or "")
    text = " ".join(b.get("text", "") for b in ((e.get("reason") or {}).get("text_blocks") or []))
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", text)
    at = _dt.datetime.fromisoformat(e["created_at"].replace("Z", "+00:00")).timestamp() if e.get("created_at") else 0
    return {"status": (e.get("type") or "").lower(), "reason": text, "value": float(m.group(1)) if m else None, "at": at,
            "provider": e.get("provider_name")}


async def identity_count(token: str, env: str) -> int | None:
    """How many identities (users) Flagsmith knows in an environment."""
    from . import obo
    obo.check(token, "rest:read/identities", {})
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(f"{API}/environments/{ENVS[env]['key']}/identities/", params={"page_size": 1},
                        headers={"Authorization": f"Token {token}"})
    return r.json().get("count") if r.status_code == 200 else None


_TAGS: dict[int, str] = {}


async def tag_labels(token: str) -> dict[int, str]:
    """Tag id -> label (MCP has no tag tools; one REST read with the person's token, cached)."""
    if not _TAGS:
        from . import obo
        obo.check(token, "rest:read/tags", {})
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(f"{API}/projects/{ws()['project']}/tags/", headers={"Authorization": f"Token {token}"})
        if r.status_code == 200:
            _TAGS.update({t["id"]: t["label"] for t in r.json().get("results", [])})
    return _TAGS


async def my_user_id(token: str) -> int | None:
    from . import obo
    obo.check(token, "rest:read/me", {})
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(f"{API}/auth/users/me/", headers={"Authorization": f"Token {token}"})
    return r.json().get("id") if r.status_code == 200 else None


_CATALOG: list[dict] = []


async def catalog(token: str) -> list[dict]:
    """Every tool the Flagsmith MCP server offers. kind: read | write | delete (from the server's own annotations)."""
    if not _CATALOG:
        for t in await list_tools(token):
            a = t.annotations
            kind = "read" if a and a.read_only_hint else "delete" if a and a.destructive_hint else "write"
            _CATALOG.append({"name": t.name, "description": (t.description or "").strip(), "schema": t.input_schema, "kind": kind})
    return _CATALOG


# ---------------- higher-level helpers (all via MCP) ----------------

def _val(fsv):
    if isinstance(fsv, dict):
        return fsv.get("string_value") if fsv.get("string_value") is not None else (
            fsv.get("boolean_value") if fsv.get("boolean_value") is not None else fsv.get("integer_value"))
    return fsv


FLAG_OWNERS: dict[str, list[str]] = {}   # flag name -> owners' emails, refreshed whenever flags are read (live)


async def flags(token: str, env: str, archived: bool = False) -> list[dict]:
    res = await mcp_call(token, "list_project_features", {"project_pk": ws()['project'], "environment": ENVS[env]["id"],
                                                          "page_size": 100, "is_archived": archived})
    out = []
    for f in res.get("results", []):
        st = f.get("environment_feature_state") or {}
        out.append({"id": f["id"], "name": f["name"], "description": f.get("description") or "",
                    "enabled": st.get("enabled"), "value": _val(st.get("feature_state_value")),
                    "state_id": st.get("id"), "overrides": f.get("num_segment_overrides") or 0,
                    "lifecycle": f.get("lifecycle_stage"), "created": f.get("created_date"),
                    "last_modified": f.get("last_modified_in_current_environment") or f.get("last_modified_in_any_environment"),
                    "variations": [o.get("string_value") for o in f.get("multivariate_options") or [] if o.get("string_value")],
                    "tags": f.get("tags") or [], "owners": [o.get("email") for o in f.get("owners") or [] if isinstance(o, dict)],
                    "code_refs": sum(x.get("count", 0) for x in (f.get("code_references_counts") or []) if isinstance(x, dict))})
    for f in out:
        FLAG_OWNERS[f["name"]] = f["owners"]
    return out


async def flag(token: str, env: str, name: str) -> dict:
    for f in await flags(token, env):
        if f["name"] == name:
            f["segment_overrides"] = await overrides(token, env, f["id"])
            return f
    raise FlagsmithError(f"no flag called {name}", 404)


async def segments(token: str) -> list[dict]:
    res = await mcp_call(token, "list_project_segments", {"project_pk": ws()['project'], "page_size": 100})
    return [{"id": s["id"], "name": s["name"], "rules": s.get("rules", [])} for s in res.get("results", [])]


async def overrides(token: str, env: str, feature_id: int) -> list[dict]:
    res = await mcp_call(token, "list_feature_segments", {"environment": ENVS[env]["id"], "feature": feature_id})
    return [{"feature_segment": x["id"], "segment_id": x["segment"], "segment": x.get("segment_name")}
            for x in res.get("results", [])]


def describe_segment(seg: dict) -> str:
    conds = []

    def walk(rules):
        for r in rules:
            for c in r.get("conditions", []):
                if c["operator"] == "PERCENTAGE_SPLIT":
                    conds.append(f"{c['value']}% of users")
                else:
                    conds.append(f"{c['property']} {c['operator'].lower().replace('_', ' ')} {c['value']}")
            walk(r.get("rules", []))
    walk(seg.get("rules", []))
    return " or ".join(conds) or "no rules"
