"""The evals' own Flagsmith organisation (made by scripts/setup_eval_org.py), and the few direct Flagsmith actions the
harness takes there: set a baseline, snapshot and restore flag states. Never touches the real Shipyard project, so eval
runs can't fire the real org's audit webhook, watches or notifications.

People sign in with the eval org's own accounts (<key>@fs-evals.test, in .eval-org.env), which belong to no other org.
"""
from __future__ import annotations

from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
ENVFILE = ROOT / "evals" / ".eval-org.env"
_read = lambda p: dict(l.split("=", 1) for l in p.read_text().splitlines() if "=" in l and not l.startswith("#")) if p.exists() else {}
USERS = _read(ROOT / ".flagsmith-users.env")
API = USERS.get("FLAGSMITH_API_URL", "http://localhost:8010").rstrip("/") + "/api/v1"
WHO = {"Development": "flag", "Production": "smith"}     # who restores each environment
_E: dict = {}


def load() -> dict:
    """The eval org's ids/keys, as environment variables for the eval app. Refuses to run without them."""
    if not ENVFILE.exists():
        raise SystemExit("Evals need their own Flagsmith organisation, so they never set off real watches.\n"
                         "Create it once:  .venv/bin/python scripts/setup_eval_org.py   (writes evals/.eval-org.env)")
    e = _read(ENVFILE)
    need = ("ORGANISATION_ID", "PROJECT_ID", "DEV_ENV_ID", "DEV_ENV_KEY", "PROD_ENV_ID", "PROD_ENV_KEY")
    if any(not e.get(k) for k in need):
        raise SystemExit("evals/.eval-org.env is incomplete; run scripts/setup_eval_org.py again")
    if e["PROJECT_ID"] == USERS.get("PROJECT_ID") or e["ORGANISATION_ID"] == USERS.get("ORGANISATION_ID"):
        raise SystemExit("evals/.eval-org.env points at the real organisation/project; refusing to run")
    _E.update(e)
    creds("flag"), creds("smith")
    return {k: e[k] for k in need}


def creds(who: str) -> dict:
    """The eval-only account for a Shipyard person, e.g. flag -> flag@fs-evals.test."""
    e = _E or _read(ENVFILE)
    if not e.get(f"{who.upper()}_EMAIL") or e[f"{who.upper()}_EMAIL"] == USERS.get(f"{who.upper()}_EMAIL"):
        raise SystemExit(f"no eval-only account for {who}; run scripts/setup_eval_org.py again")
    return {"email": e[f"{who.upper()}_EMAIL"], "password": e[f"{who.upper()}_PASSWORD"]}


def _envs() -> dict:
    return {"Development": (int(_E["DEV_ENV_ID"]), _E["DEV_ENV_KEY"]), "Production": (int(_E["PROD_ENV_ID"]), _E["PROD_ENV_KEY"])}


_clients: dict[str, httpx.Client] = {}


def _login(who: str) -> httpx.Client:
    if who not in _clients:
        c = httpx.Client(base_url=API, timeout=90)
        r = c.post("/auth/login/", json=creds(who))
        if r.status_code != 200:
            raise SystemExit(f"eval org: {who} couldn't sign in to Flagsmith ({r.status_code})")
        c.headers["Authorization"] = "Token " + r.json()["key"]
        _clients[who] = c
    return _clients[who]


def _feature(c: httpx.Client, flag: str) -> dict:
    res = c.get(f"/projects/{_E['PROJECT_ID']}/features/", params={"search": flag}).json()["results"]
    return next(f for f in res if f["name"] == flag)


def set_flag(who: str, flag: str, env: str, enabled: bool | None = None, value: str | None = None) -> int:
    c, (eid, _) = _login(who), _envs()[env]
    feat = _feature(c, flag)
    states = c.get("/features/featurestates/", params={"environment": eid, "feature": feat["id"]}).json()["results"]
    d = next(s for s in states if not s["feature_segment"] and not s["identity"])
    body = {"feature": feat["id"], "environment": eid, "enabled": d["enabled"], "feature_state_value": d["feature_state_value"]}
    if enabled is not None:
        body["enabled"] = enabled
    if value is not None:
        body["feature_state_value"] = {"type": "unicode", "string_value": value}
    return c.put(f"/features/featurestates/{d['id']}/", json=body).status_code


def clear_overrides(who: str, flag: str, env: str) -> None:
    c, (eid, _) = _login(who), _envs()[env]
    feat = _feature(c, flag)
    for fseg in c.get("/features/feature-segments/", params={"environment": eid, "feature": feat["id"]}).json()["results"]:
        c.delete(f"/features/feature-segments/{fseg['id']}/")


def snapshot() -> dict:
    """{env: {flag: {"enabled", "value"}}} for every flag's environment default."""
    c, out = _login("smith"), {}
    feats = c.get(f"/projects/{_E['PROJECT_ID']}/features/?page_size=100").json()["results"]
    for env, (eid, _) in _envs().items():
        states = c.get("/features/featurestates/", params={"environment": eid, "page_size": 500}).json()["results"]
        by_id = {s["feature"]: s for s in states if not s["feature_segment"] and not s["identity"]}
        out[env] = {f["name"]: {"enabled": by_id[f["id"]]["enabled"], "value": by_id[f["id"]]["feature_state_value"]}
                    for f in feats if f["id"] in by_id}
    return out


def restore(snap: dict) -> int:
    now, fixed = snapshot(), 0
    for env, flags in snap.items():
        for name, st in flags.items():
            if now.get(env, {}).get(name) not in (None, st):
                set_flag(WHO[env], name, env, st["enabled"], None if st["value"] is None else str(st["value"]))
                fixed += 1
    return fixed
