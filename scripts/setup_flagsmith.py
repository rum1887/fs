"""Set up the Flag & Smith scenario on a local self-hosted Flagsmith (idempotent).

Creates in the organisation:
  organisation "Shipyard", project "shipyard" with environments Development and Production
  users  everyone in team.toml (4 developers, 4 SREs), with the Flagsmith rights of their role:
         developer = admin of Development (incl. experiments), view-only Production
         sre       = admin of Production (incl. experiments), can change Development
  demo flags and segments to play with
Credentials go to .flagsmith-users.env (git-ignored, local only).

    .venv/bin/python scripts/setup_flagsmith.py
Needs an organisation admin login: reads FLAGSMITH_ADMIN_EMAIL / _PASSWORD from
FLAGSMITH_ADMIN_ENV (an env file with FLAGSMITH_ADMIN_EMAIL / FLAGSMITH_ADMIN_PASSWORD).
"""
from __future__ import annotations

import os
import secrets
import tomllib
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / ".flagsmith-users.env"
ADMIN_ENV = Path(os.environ.get("FLAGSMITH_ADMIN_ENV", ROOT.parent / "flagshield" / ".flagsmith.env"))
API = os.environ.get("FLAGSMITH_API_URL", "http://localhost:8010").rstrip("/") + "/api/v1"
ORG = "Shipyard"
PROJECT = "shipyard"

TEAM = tomllib.loads((ROOT / "team.toml").read_text())


def people() -> dict:
    """team.toml people, with the Flagsmith rights of their role."""
    out = {}
    for p in TEAM["people"]:
        role = TEAM["roles"][p["role"]]
        first, last = p["name"].split(" ", 1)
        out[p["key"]] = {"first": first, "last": last, "email": f"{p['key']}@shipyard.test", "role": p["role"],
                         "admin_envs": role["admin_envs"], "project": role["project"], "env": role["env"]}
    return out


PEOPLE = people()

FLAGS = [
    ("new_checkout", True, "control", "Redesigned checkout. Variants via multivariate options. Journey: payment step."),
    ("dark_mode", False, None, "Dark theme for the storefront. Journey: all pages."),
    ("free_shipping_banner", True, "Free shipping over $50", "Banner text on the home page. Journey: home."),
    # leftovers for the stale-flag demo: no app reads these any more
    ("holiday_banner_2025", False, "Season's greetings: 20% off", "Last year's holiday promo banner. Journey: home."),
    ("legacy_search_v1", True, None, "Old search backend toggle, replaced in the search rewrite. Journey: search."),
]
SEGMENTS = [
    ("beta testers", [{"property": "plan", "operator": "EQUAL", "value": "beta"}]),
    ("staff", [{"property": "role", "operator": "EQUAL", "value": "staff"}]),
    ("10% of users", [{"property": "$.identity.key", "operator": "PERCENTAGE_SPLIT", "value": "10"}]),
]


def read_env(p: Path) -> dict:
    if not p.exists():
        return {}
    return dict(l.split("=", 1) for l in p.read_text().splitlines() if "=" in l and not l.startswith("#"))


def ok(r, what):
    if r.status_code >= 300:
        sys.exit(f"{what} failed: {r.status_code} {r.text[:300]}")
    return r.json() if r.content else {}


def main():
    admin_cfg, cfg = read_env(ADMIN_ENV), read_env(OUT)
    admin = httpx.Client(base_url=API, timeout=15)
    tok = ok(admin.post("/auth/login/", json={"email": admin_cfg["FLAGSMITH_ADMIN_EMAIL"],
                                               "password": admin_cfg["FLAGSMITH_ADMIN_PASSWORD"]}), "admin login")["key"]
    admin.headers["Authorization"] = f"Token {tok}"
    # Its own organisation: the free plan allows one project per organisation, and this keeps
    # Flag & Smith fully separate from anything else on the instance.
    org = next((o for o in ok(admin.get("/organisations/"), "organisations")["results"] if o["name"] == ORG), None)
    if not org:
        org = ok(admin.post("/organisations/", json={"name": ORG}), "create organisation")

    # project + environments
    proj = next((p for p in ok(admin.get("/projects/", params={"organisation": org["id"]}), "projects") if p["name"] == PROJECT), None)
    if not proj:
        proj = ok(admin.post("/projects/", json={"name": PROJECT, "organisation": org["id"]}), "create project")
    envs = ok(admin.get("/environments/", params={"project": proj["id"]}), "environments")
    envs = envs.get("results", envs) if isinstance(envs, dict) else envs
    env_by = {e["name"]: e for e in envs}
    for name in ("Development", "Production"):
        if name not in env_by:
            env_by[name] = ok(admin.post("/environments/", json={"name": name, "project": proj["id"]}), f"create {name}")

    # people
    link = ok(admin.post(f"/organisations/{org['id']}/invite-links/", json={"role": "USER"}), "invite link")
    for key, p in PEOPLE.items():
        pw = cfg.get(f"{key.upper()}_PASSWORD") or secrets.token_urlsafe(16)
        c = httpx.Client(base_url=API, timeout=15)
        r = c.post("/auth/login/", json={"email": p["email"], "password": pw})
        if r.status_code != 200:
            r = c.post("/auth/users/", json={"email": p["email"], "password": pw, "re_password": pw,
                                              "first_name": p["first"], "last_name": p["last"]})
            ok(r, f"sign up {p['first']}")
        c.headers["Authorization"] = f"Token {r.json()['key']}"
        c.post(f"/users/join/link/{link['hash']}/")  # no-op if already a member
        cfg[f"{key.upper()}_EMAIL"], cfg[f"{key.upper()}_PASSWORD"] = p["email"], pw
    users = {u["email"]: u["id"] for u in ok(admin.get(f"/organisations/{org['id']}/users/"), "users")}

    def set_perms(url, uid, perms, is_admin=False):
        existing = ok(admin.get(url), "list perms")
        row = next((x for x in existing if x["user"]["id"] == uid), None)
        body = {"user": uid, "permissions": perms, "admin": is_admin}
        if row:
            ok(admin.put(f"{url}{row['id']}/", json=body), "update perms")
        else:
            ok(admin.post(url, json=body), "grant perms")

    for key, p in PEOPLE.items():
        uid = users[p["email"]]
        set_perms(f"/projects/{proj['id']}/user-permissions/", uid, p["project"])
        for env_name, perms in p["env"].items():
            set_perms(f"/environments/{env_by[env_name]['api_key']}/user-permissions/", uid, perms,
                      env_name in p.get("admin_envs", []))

    # demo flags and segments
    have = {f["name"] for f in ok(admin.get(f"/projects/{proj['id']}/features/"), "features")["results"]}
    for name, enabled, value, desc in FLAGS:
        if name not in have:
            body = {"name": name, "default_enabled": enabled, "description": desc}
            if value is not None:
                body["initial_value"] = value
            ok(admin.post(f"/projects/{proj['id']}/features/", json=body), f"create {name}")
    have_s = {s["name"] for s in ok(admin.get(f"/projects/{proj['id']}/segments/"), "segments")["results"]}
    for name, conds in SEGMENTS:
        if name not in have_s:
            ok(admin.post(f"/projects/{proj['id']}/segments/", json={
                "name": name, "project": proj["id"],
                "rules": [{"type": "ALL", "rules": [{"type": "ANY", "conditions": conds}]}]}), f"segment {name}")

    cfg.update(FLAGSMITH_API_URL=API.removesuffix("/api/v1"), ORGANISATION_ID=str(org["id"]), PROJECT_ID=str(proj["id"]),
               DEV_ENV_ID=str(env_by["Development"]["id"]), DEV_ENV_KEY=env_by["Development"]["api_key"],
               PROD_ENV_ID=str(env_by["Production"]["id"]), PROD_ENV_KEY=env_by["Production"]["api_key"])
    OUT.write_text("# Flag & Smith local test users. Generated; local only. Do not commit.\n"
                   + "\n".join(f"{k}={v}" for k, v in cfg.items()) + "\n")
    OUT.chmod(0o600)
    print(f"project '{PROJECT}' (id {proj['id']}): Development env {env_by['Development']['id']}, "
          f"Production env {env_by['Production']['id']}")
    for key, p in PEOPLE.items():
        print(f"  {p['first']} {p['last']:<12} {p['role']:<9} {p['email']}")
    print(f"passwords in {OUT.name}")
    # multivariate new_checkout, tags, webhooks (free Flagsmith features the assistants use)
    import subprocess
    subprocess.run([sys.executable, str(ROOT / "scripts" / "flagsmith_extras.py")], check=False)


if __name__ == "__main__":
    main()
