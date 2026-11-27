"""A second organisation and project with different environment names, for testing project choice and discovery.

Org "Acme Labs", project "storefront", environments "Staging" and "prod-eu", one flag "beta_banner".
Flag Shipworth joins it: can change Staging, can only view prod-eu. Idempotent.
"""
import os
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
read = lambda p: dict(l.split("=", 1) for l in p.read_text().splitlines() if "=" in l and not l.startswith("#"))
ADM, CFG = read(Path(os.environ.get("FLAGSMITH_ADMIN_ENV", ROOT.parent / "flagshield" / ".flagsmith.env"))), read(ROOT / ".flagsmith-users.env")
API = CFG["FLAGSMITH_API_URL"].rstrip("/") + "/api/v1"


def ok(r, what):
    if r.status_code >= 400:
        raise SystemExit(f"{what}: {r.status_code} {r.text[:200]}")
    return r.json() if r.content else {}


tok = httpx.post(API + "/auth/login/", json={"email": ADM["FLAGSMITH_ADMIN_EMAIL"], "password": ADM["FLAGSMITH_ADMIN_PASSWORD"]}).json()["key"]
a = httpx.Client(base_url=API, headers={"Authorization": f"Token {tok}"}, timeout=15)
orgs = ok(a.get("/organisations/"), "orgs")
orgs = orgs.get("results", orgs)
org = next((o for o in orgs if o["name"] == "Acme Labs"), None) or ok(a.post("/organisations/", json={"name": "Acme Labs"}), "org")
projs = ok(a.get("/projects/", params={"organisation": org["id"]}), "projects")
proj = next((p for p in projs if p["name"] == "storefront"), None) or ok(a.post("/projects/", json={"name": "storefront", "organisation": org["id"]}), "project")
envs = {e["name"]: e for e in ok(a.get("/environments/", params={"project": proj["id"]}), "envs").get("results", [])}
for name in ("Staging", "prod-eu"):
    if name not in envs:
        envs[name] = ok(a.post("/environments/", json={"name": name, "project": proj["id"]}), f"env {name}")
feats = ok(a.get(f"/projects/{proj['id']}/features/"), "features")["results"]
if not any(f["name"] == "beta_banner" for f in feats):
    ok(a.post(f"/projects/{proj['id']}/features/", json={"name": "beta_banner", "default_enabled": False, "description": "Banner for the beta"}), "flag")
link = ok(a.post(f"/organisations/{org['id']}/invite-links/", json={"role": "USER"}), "invite link")
ftok = httpx.post(API + "/auth/login/", json={"email": CFG["FLAG_EMAIL"], "password": CFG["FLAG_PASSWORD"]}).json()["key"]
httpx.post(f"{API}/users/join/link/{link['hash']}/", headers={"Authorization": f"Token {ftok}"})
uid = next(u["id"] for u in ok(a.get(f"/organisations/{org['id']}/users/"), "users") if u["email"] == CFG["FLAG_EMAIL"])


def grant(url, perms, admin=False):
    rows = ok(a.get(url), "perms")
    row = next((x for x in rows if x["user"]["id"] == uid), None)
    body = {"user": uid, "permissions": perms, "admin": admin}
    ok(a.put(f"{url}{row['id']}/", json=body) if row else a.post(url, json=body), "grant")


grant(f"/projects/{proj['id']}/user-permissions/", ["VIEW_PROJECT"])
grant(f"/environments/{envs['Staging']['api_key']}/user-permissions/", ["VIEW_ENVIRONMENT", "UPDATE_FEATURE_STATE"])
grant(f"/environments/{envs['prod-eu']['api_key']}/user-permissions/", ["VIEW_ENVIRONMENT"])
print(f"Acme Labs / storefront (project {proj['id']}): Staging, prod-eu; Flag can change Staging, view prod-eu")
