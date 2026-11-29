"""On-behalf-of (OBO) authorization for every Flagsmith call.

Flagsmith can't issue scoped tokens, so the app is the token broker. Agents never hold a person's Flagsmith token
directly: every call must run under a DELEGATION GRANT, a signed, short-lived, revocable statement of

    sub    whose Flagsmith identity is used (their token, so Flagsmith enforces their permissions)
    act    which agent acts (agent, change, scheduler, workflow, watcher, ...)
    for    on behalf of whom, when someone lends their access (an approver acting for a requester)
    scope  what it may do: read · write:<Environment> · project:write|create|delete · tool:<mcp tool>
    card   the approved card it belongs to (writes need one)
    exp    when it stops working

Grants are issued only at entry points that a person caused: a chat turn (read-only), applying or approving a card
(write, for that card, two minutes), and approved schedules / rollouts / pre-approved actions (write, for their card).
Every call is checked against the current grant and logged with it.
"""
from __future__ import annotations

import base64
import contextvars
import hashlib
import hmac
import json
import os
import time
import uuid

from . import store

CURRENT: contextvars.ContextVar[dict | None] = contextvars.ContextVar("obo_grant", default=None)
_TOKENS: dict[str, str] = {}          # person -> their Flagsmith token (in memory; also kept encrypted in the vault)
ENFORCE = os.environ.get("AGENT_OBO_ENFORCE", "1") != "0"


class NotDelegated(Exception):
    """A Flagsmith call without a grant that allows it."""


def _key() -> bytes:
    from . import vault
    return hmac.new(vault._master_key(), b"obo-grant-signing", hashlib.sha256).digest()


def _table(c):
    c.execute("""CREATE TABLE IF NOT EXISTS grants (id TEXT PRIMARY KEY, sub TEXT, act TEXT, for_whom TEXT, scopes TEXT,
                 card INTEGER, reason TEXT, created REAL, exp REAL, revoked INTEGER DEFAULT 0, uses INTEGER DEFAULT 0)""")


# ---------------- tokens ----------------

def register(person: str, token: str) -> None:
    """At sign-in: remember the person's Flagsmith token, encrypted in the vault so background jobs survive restarts."""
    from . import vault
    _TOKENS[person] = token
    vault.put(person, "flagsmith-session", {"token": token}, label="Flagsmith sign-in")


def token_for(person: str) -> str | None:
    if person in _TOKENS:
        return _TOKENS[person]
    from . import vault
    try:
        t = (vault.get(person, "flagsmith-session") or {}).get("token")
    except Exception:
        t = None
    if t:
        _TOKENS[person] = t
    return t


def forget(person: str) -> str | None:
    """At sign-out: drop the token everywhere and revoke the person's open grants."""
    from . import vault
    t = _TOKENS.pop(person, None) or token_for(person)
    _TOKENS.pop(person, None)
    vault.delete(person, "flagsmith-session")
    with store.conn() as c:
        _table(c)
        c.execute("UPDATE grants SET revoked=1 WHERE sub=? AND exp>?", (person, time.time()))
    return t


def owner_of(token: str) -> str | None:
    return next((p for p, t in _TOKENS.items() if t == token), None)


# ---------------- grants ----------------

def issue(sub: str, act: str, scopes: list[str], ttl: float = 300, card: int | None = None, for_whom: str | None = None,
          reason: str = "") -> dict:
    g = {"id": uuid.uuid4().hex[:12], "sub": sub, "act": act, "for": for_whom, "scopes": sorted(set(scopes)), "card": card,
         "exp": time.time() + ttl}
    body = base64.urlsafe_b64encode(json.dumps(g, sort_keys=True).encode()).decode()
    g["token"] = body + "." + base64.urlsafe_b64encode(hmac.new(_key(), body.encode(), hashlib.sha256).digest()).decode()
    with store.conn() as c:
        _table(c)
        c.execute("INSERT INTO grants(id, sub, act, for_whom, scopes, card, reason, created, exp) VALUES (?,?,?,?,?,?,?,?,?)",
                  (g["id"], sub, act, for_whom, json.dumps(g["scopes"]), card, reason[:200], time.time(), g["exp"]))
    return g


def verify(signed: str) -> dict:
    body, _, sig = signed.partition(".")
    good = base64.urlsafe_b64encode(hmac.new(_key(), body.encode(), hashlib.sha256).digest()).decode()
    if not hmac.compare_digest(sig, good):
        raise NotDelegated("the delegation grant's signature is wrong")
    g = json.loads(base64.urlsafe_b64decode(body))
    if time.time() > g["exp"]:
        raise NotDelegated("the delegation grant has expired")
    with store.conn() as c:
        _table(c)
        r = c.execute("SELECT revoked FROM grants WHERE id=?", (g["id"],)).fetchone()
    if not r or r["revoked"]:
        raise NotDelegated("the delegation grant was revoked")
    return g


class grant:
    """with / async with obo.grant(sub, act, scopes, ...): every Flagsmith call inside runs under this grant."""

    def __init__(self, sub: str, act: str, scopes: list[str], ttl: float = 300, card: int | None = None,
                 for_whom: str | None = None, reason: str = ""):
        self.args = (sub, act, scopes, ttl, card, for_whom, reason)

    def __enter__(self):
        self.g = issue(*self.args)
        self.var = CURRENT.set(self.g)
        return self.g

    def __exit__(self, *exc):
        CURRENT.reset(self.var)

    async def __aenter__(self):
        return self.__enter__()

    async def __aexit__(self, *exc):
        self.__exit__()


# ---------------- the check every call goes through ----------------

def needed_scope(tool: str, args: dict) -> str:
    """The scope a Flagsmith call needs."""
    from . import flagsmith as fs
    if tool.startswith(("list_", "get_")) or tool.startswith("rest:read"):
        return "read"
    if tool == "rest:delete_feature":
        return "project:delete"
    if tool == "create_feature":
        return "project:create"
    if tool in ("update_feature", "update_feature_multivariate_option"):
        return "project:write"
    if tool in ("update_feature_state", "create_segment_override", "delete_feature_segment",
                "create_metric", "update_metric", "create_experiment", "update_experiment", "rest:experiment"):
        env_ref = args.get("environment") or args.get("environment_api_key") or args.get("environment_pk")
        env = next((n for n, e in fs.ENVS.items() if env_ref in (e["id"], e["key"], str(e["id"]))), None)
        if env:
            return f"write:{env}"
        if tool == "delete_feature_segment":   # identified by id only: allowed with any environment write scope
            return "write:*"
    return f"tool:{tool}"


def check(token: str, tool: str, args: dict) -> dict | None:
    """Raise NotDelegated unless the current grant allows this call with this token. Returns the grant."""
    g = CURRENT.get()
    if not ENFORCE:
        return g
    if not g:
        raise NotDelegated(f"{tool}: no delegation grant (Flagsmith calls only run on someone's behalf)")
    verify(g["token"])
    owner = owner_of(token)
    if owner and owner != g["sub"]:
        raise NotDelegated(f"{tool}: the grant is for {g['sub']}, not for the holder of this token")
    need = needed_scope(tool, args)
    have = set(g["scopes"])
    ok = need in have or (need == "write:*" and any(s.startswith("write:") for s in have)) or (need == "read" and have)
    if need.startswith(("write:", "project:", "tool:")) and not g.get("card"):
        ok = False                           # every write belongs to an approved card
    if not ok:
        raise NotDelegated(f"{tool}: needs “{need}”, the grant for {g['act']} allows {', '.join(g['scopes'])}")
    with store.conn() as c:
        _table(c)
        c.execute("UPDATE grants SET uses=uses+1 WHERE id=?", (g["id"],))
    return g


def scopes_for(spec: dict) -> list[str]:
    """The scopes needed to carry out a change card."""
    from . import changes
    if spec.get("kind") == "tool":
        return ["read", f"tool:{spec['tool']}"]
    if spec.get("kind") == "experiment":      # variation keys are project-level; the rest is the environment
        return ["read", f"write:{spec['env']}", "project:write"]
    if spec.get("kind") == "metric":
        return ["read", f"write:{spec['env']}"]
    a = spec.get("action")
    if a in changes.PROJECT_ACTIONS:
        return ["read", {"create": "project:create", "delete": "project:delete"}.get(a, "project:write")]
    return ["read", f"write:{spec.get('env')}"]
