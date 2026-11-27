"""The team: discovered live from Flagsmith, and choosing who to ask for a change.

People    = your Flagsmith organisation's members (GET /organisations/{id}/users/, readable by any member)
Access    = who has which rights in each environment (GET /environments/{key}/user-permissions/, readable by
            anyone with access to that environment) and, for people who've signed in, their own verified permissions
Time zone = each person's browser, sent at sign-in
team.toml is optional now: an on-call rota (until an on-call tool is connected) and time-zone fallbacks.
"""
from __future__ import annotations

import datetime as dt
import json
import threading
import time
import tomllib
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

ROOT = Path(__file__).resolve().parent.parent
from .config import HOME as _HOME  # noqa: E402
_TOML = _HOME / "team.toml"      # optional: on-call rota and time-zone fallbacks
TEAM = tomllib.loads(_TOML.read_text()) if _TOML.exists() else {}
_CONFIGURED = {p["key"]: p for p in TEAM.get("people", [])}      # optional extras (time zone) by key
PEOPLE: dict[str, dict] = {k: {**p, "live": False} for k, p in _CONFIGURED.items()}   # replaced by discover()
ENV_ACCESS: dict[str, dict[str, dict]] = {}     # env -> key -> {"admin": bool, "permissions": [...]}, live
LAST_LOGIN: dict[str, float] = {}               # key -> unix time of their last Flagsmith sign-in, live
TZ: dict[str, str] = {}                          # key -> IANA time zone from their browser
DISCOVERED_AT = 0.0
_ORG = None
_lock = threading.Lock()


def _key_for(email: str, taken: set) -> str:
    base = email.split("@")[0].lower()
    k, n = base, 2
    while k in taken:
        k, n = f"{base}{n}", n + 1
    return k


def discover(token: str, max_age: float = 60) -> bool:
    """Read members and environment access from Flagsmith with this person's token. True if refreshed."""
    global DISCOVERED_AT
    from . import flagsmith as fs
    global _ORG
    org = fs.ws().get("org")
    if not org or (time.time() - DISCOVERED_AT < max_age and org == _ORG):
        return False
    h = {"Authorization": f"Token {token}"}
    try:
        with httpx.Client(base_url=fs.API, headers=h, timeout=10) as c:
            r = c.get(f"/organisations/{org}/users/")
            if r.status_code != 200:
                return False
            members = r.json()
            access = {}
            for env, e in fs.ENVS.items():
                a = c.get(f"/environments/{e['key']}/user-permissions/")
                access[env] = a.json() if a.status_code == 200 else None     # None: this person can't see that list
    except httpx.HTTPError:
        return False
    with _lock:
        by_email = {p["email"]: k for k, p in PEOPLE.items() if p.get("email")}
        fresh, taken = {}, set()
        for u in members:
            if not u.get("is_organisation_membership_active", True):
                continue
            email = u["email"].lower()
            k = by_email.get(email) or (email.split("@")[0] if email.split("@")[0] in _CONFIGURED else None) or _key_for(email, taken | set(fresh))
            taken.add(k)
            name = " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x).strip() or email.split("@")[0].title()
            fresh[k] = {**_CONFIGURED.get(k, {}), "key": k, "name": name, "email": email, "flagsmith_id": u["id"],
                        "org_role": (u.get("role") or "USER").lower(), "live": True}
            if u.get("last_login"):
                LAST_LOGIN[k] = dt.datetime.fromisoformat(u["last_login"].replace("Z", "+00:00")).timestamp()
        id_to_key = {p["flagsmith_id"]: k for k, p in fresh.items()}
        ENV_ACCESS.clear()                      # this project's environments only
        for env, rows in access.items():
            if rows is None:
                continue
            ENV_ACCESS[env] = {}
            for row in rows:
                uid = row["user"]["id"] if isinstance(row.get("user"), dict) else row.get("user")
                if uid in id_to_key:
                    ENV_ACCESS[env][id_to_key[uid]] = {"admin": row.get("admin", False), "permissions": row.get("permissions", [])}
        for k, p in fresh.items():
            p["role"] = _role(k)
        PEOPLE.clear()
        PEOPLE.update(fresh)
        DISCOVERED_AT, _ORG = time.time(), org
    return True


def _role(k: str) -> str:
    """A label from live access: 'sre' = can change Production, 'developer' = can't (Development only)."""
    from . import flagsmith as fs
    prod = ENV_ACCESS.get(fs.prod(), {}).get(k)
    if prod and (prod["admin"] or "UPDATE_FEATURE_STATE" in prod["permissions"]):
        return "sre"
    return "developer"


def access_label(k: str) -> str:
    if PEOPLE.get(k, {}).get("org_role") == "admin":
        return "organisation admin"
    envs = [e for e, rows in ENV_ACCESS.items() if (a := rows.get(k)) and (a["admin"] or "UPDATE_FEATURE_STATE" in a["permissions"])]
    return ("changes " + " and ".join(envs)) if envs else "view only"


def set_timezone(k: str, tz: str | None) -> None:
    try:
        if tz:
            ZoneInfo(tz)
            TZ[k] = tz
            from . import store
            with store.conn() as c:
                c.execute("CREATE TABLE IF NOT EXISTS timezones (who TEXT PRIMARY KEY, tz TEXT)")
                c.execute("INSERT INTO timezones VALUES (?,?) ON CONFLICT(who) DO UPDATE SET tz=excluded.tz", (k, tz))
    except Exception:
        pass


def timezone(k: str) -> str:
    if k not in TZ:
        try:
            from . import store
            with store.conn() as c:
                c.execute("CREATE TABLE IF NOT EXISTS timezones (who TEXT PRIMARY KEY, tz TEXT)")
                r = c.execute("SELECT tz FROM timezones WHERE who=?", (k,)).fetchone()
            if r:
                TZ[k] = r[0]
        except Exception:
            pass
    return TZ.get(k) or PEOPLE.get(k, {}).get("timezone") or _CONFIGURED.get(k, {}).get("timezone") or "UTC"


def email_to_key(email: str) -> str | None:
    email = (email or "").lower()
    for k, p in PEOPLE.items():
        if p.get("email") == email:
            return k
    k = email.split("@")[0]
    return k if k in PEOPLE and not PEOPLE[k].get("email") else None


def name(key: str) -> str:
    """Display name; safe for someone who has since left the organisation."""
    return PEOPLE.get(key, {}).get("name") or (key or "someone").title()


def first(key: str) -> str:
    return name(key).split()[0]


def _in_window(now_hm: str, frm: str, to: str) -> bool:
    return frm <= now_hm < to if frm < to else (now_hm >= frm or now_hm < to)


def on_call_now(now: dt.datetime | None = None) -> list[str]:
    oc = TEAM.get("oncall")
    if not oc:
        return []
    now = (now or dt.datetime.now(ZoneInfo(oc["timezone"]))).astimezone(ZoneInfo(oc["timezone"]))
    hm = now.strftime("%H:%M")
    return [s["who"] for s in oc["shifts"] if _in_window(hm, s["from"], s["to"]) and s["who"] in PEOPLE]


def can_change(key: str, env: str, verified: dict | None = None, perm: str = "CREATE_FEATURE") -> bool:
    """From Flagsmith only: the person's own permissions (recorded when they sign in), else the environment's
    live access list. Project-wide rights (create/delete flags) are visible only once they've signed in."""
    if PEOPLE.get(key, {}).get("org_role") == "admin":
        return True                          # Flagsmith organisation admins can do everything in the organisation
    if env == "Project":
        if verified and "project" in verified:
            return bool(verified["project"].get("admin")) or perm in verified["project"].get("permissions", [])
        return False
    a = (verified or {}).get(env) or ENV_ACCESS.get(env, {}).get(key)
    if perm == "ENV_ADMIN":                  # experiments need environment admin
        return bool(a) and bool(a.get("admin"))
    return bool(a) and (bool(a.get("admin")) or "UPDATE_FEATURE_STATE" in a.get("permissions", []))


def rank_approvers(env: str, flag: str, requester: str, directory: dict, presence: dict, pending: dict, perm: str = "CREATE_FEATURE") -> list[dict]:
    """Who should approve a change in `env`. directory: key -> verified perms; presence: key -> seconds since seen."""
    oncall = set(on_call_now())
    flag_words = set(flag.replace("_", " ").split())
    out = []
    for key, p in PEOPLE.items():
        if key == requester or not can_change(key, env, directory.get(key), perm):
            continue
        score, why = 0, []
        from . import people
        if key in oncall:
            score += 100; why.append("on call (team rota)")
        seen = presence.get(key)
        if seen is not None and seen < 600:
            score += 40
        elif seen is not None and seen < 6 * 3600:
            score += 15
        why.append(people.describe(key) or "not seen in Flagsmith or the assistant yet")
        knows = people.affinity(key, flag) if flag else None
        if knows:
            score += 20; why.append(knows)
        n = pending.get(key, 0)
        score -= 5 * n
        if n:
            why.append(f"{n} request(s) waiting")
        out.append({"key": key, "name": name(key), "role": p.get("role", ""), "score": score, "why": why,
                    "verified": key in directory})
    return sorted(out, key=lambda x: -x["score"])
