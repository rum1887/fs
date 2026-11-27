"""A separate Flagsmith organisation for the evals, so eval runs never reach the real Shipyard org's watches (idempotent).

Organisation "fs-evals", project "shipyard-evals", environments Development and Production, with the same flags, tags,
segments and new_checkout variation as the demo project, and the Shipyard team (team.toml) with their role's rights,
as eval-only accounts <key>@fs-evals.test that are members of this org only (a sign-in is recorded in every org the
person belongs to, so the real accounts would leak "logged in" events into the real org's change feed).
No organisation or environment webhooks: nothing in this org is sent to any agent.
Writes the ids/keys and the eval accounts' passwords to evals/.eval-org.env (git-ignored, chmod 600, local only).

    .venv/bin/python scripts/setup_eval_org.py
"""
from __future__ import annotations

import secrets
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from flagsmith_extras import ADM, API, CFG, FLAG_TAGS, TAGS, ok  # noqa: E402
from setup_flagsmith import FLAGS, PEOPLE, SEGMENTS, read_env  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "evals" / ".eval-org.env"
ORG, PROJECT = "fs-evals", "shipyard-evals"
EMAIL_DOMAIN = "fs-evals.test"


def admin() -> httpx.Client:
    """flagsmith_extras.admin(), with room for a slow sign-in (its 5 s default can time out on a busy local Flagsmith)."""
    r = httpx.post(API + "/auth/login/", json={"email": ADM["FLAGSMITH_ADMIN_EMAIL"], "password": ADM["FLAGSMITH_ADMIN_PASSWORD"]}, timeout=90)
    tok = ok(r, "admin login")["key"]
    return httpx.Client(base_url=API, headers={"Authorization": f"Token {tok}"}, timeout=90)


def rows(x):
    return x.get("results", x) if isinstance(x, dict) else x


def main():
    a = admin()
    org = next((o for o in rows(ok(a.get("/organisations/"), "organisations")) if o["name"] == ORG), None) \
        or ok(a.post("/organisations/", json={"name": ORG}), "create organisation")
    if str(org["id"]) == CFG.get("ORGANISATION_ID"):
        sys.exit("refusing: that's the real organisation")
    proj = next((p for p in rows(ok(a.get("/projects/", params={"organisation": org["id"]}), "projects")) if p["name"] == PROJECT), None) \
        or ok(a.post("/projects/", json={"name": PROJECT, "organisation": org["id"]}), "create project")
    if str(proj["id"]) == CFG.get("PROJECT_ID"):
        sys.exit("refusing: that's the real project")
    pid = proj["id"]
    env_by = {e["name"]: e for e in rows(ok(a.get("/environments/", params={"project": pid}), "environments"))}
    for name in ("Development", "Production"):
        if name not in env_by:
            env_by[name] = ok(a.post("/environments/", json={"name": name, "project": pid}), f"create {name}")

    # people: the Shipyard team, as eval-only accounts (<key>@fs-evals.test) that belong to this org alone. Flagsmith
    # records every sign-in in each organisation the person belongs to, so the real accounts would still put
    # "logged in" events into the real org's change feed on every eval run.
    cfg = read_env(OUT)
    real = {p["email"] for p in PEOPLE.values()}
    link = ok(a.post(f"/organisations/{org['id']}/invite-links/", json={"role": "USER"}), "invite link")
    for key, p in PEOPLE.items():
        email, pw = f"{key}@{EMAIL_DOMAIN}", cfg.get(f"{key.upper()}_PASSWORD") or secrets.token_urlsafe(16)
        c = httpx.Client(base_url=API, timeout=90)
        r = c.post("/auth/login/", json={"email": email, "password": pw})
        if r.status_code != 200:
            r = c.post("/auth/users/", json={"email": email, "password": pw, "re_password": pw,
                                              "first_name": p["first"], "last_name": p["last"]})
            ok(r, f"sign up {p['first']} (eval)")
        c.headers["Authorization"] = f"Token {r.json()['key']}"
        c.post(f"/users/join/link/{link['hash']}/")     # no-op if already a member
        cfg[f"{key.upper()}_EMAIL"], cfg[f"{key.upper()}_PASSWORD"] = email, pw
    members = ok(a.get(f"/organisations/{org['id']}/users/"), "users")
    stray = [{"id": u["id"]} for u in members if u["email"].lower() in real]   # real accounts don't belong here
    if stray:
        ok(a.post(f"/organisations/{org['id']}/remove-users/", json=stray), "remove real accounts")
        members = ok(a.get(f"/organisations/{org['id']}/users/"), "users")
    users = {u["email"]: u["id"] for u in members}

    def set_perms(url, uid, perms, is_admin=False):
        row = next((x for x in ok(a.get(url), "list perms") if x["user"]["id"] == uid), None)
        body = {"user": uid, "permissions": perms, "admin": is_admin}
        ok(a.put(f"{url}{row['id']}/", json=body) if row else a.post(url, json=body), "grant perms")

    for key, p in PEOPLE.items():
        uid = users.get(cfg[f"{key.upper()}_EMAIL"])
        if uid is None:
            continue
        set_perms(f"/projects/{pid}/user-permissions/", uid, p["project"])
        for env_name, perms in p["env"].items():
            set_perms(f"/environments/{env_by[env_name]['api_key']}/user-permissions/", uid, perms,
                      env_name in p.get("admin_envs", []))

    # flags, segments, tags, the new_checkout variation (same definitions as the demo project)
    have = {f["name"] for f in ok(a.get(f"/projects/{pid}/features/?page_size=100"), "features")["results"]}
    for name, enabled, value, desc in FLAGS:
        if name not in have:
            body = {"name": name, "default_enabled": enabled, "description": desc}
            if value is not None:
                body["initial_value"] = value
            ok(a.post(f"/projects/{pid}/features/", json=body), f"create {name}")
    have_s = {s["name"] for s in ok(a.get(f"/projects/{pid}/segments/"), "segments")["results"]}
    for name, conds in SEGMENTS:
        if name not in have_s:
            ok(a.post(f"/projects/{pid}/segments/", json={"name": name, "project": pid,
                                                           "rules": [{"type": "ALL", "rules": [{"type": "ANY", "conditions": conds}]}]}),
               f"segment {name}")
    feats = {f["name"]: f for f in ok(a.get(f"/projects/{pid}/features/?page_size=100"), "features")["results"]}
    nc = feats.get("new_checkout")
    if nc and not nc.get("multivariate_options"):
        ok(a.post(f"/projects/{pid}/features/{nc['id']}/mv-options/", json={"type": "unicode", "string_value": "one_page",
                                                                            "default_percentage_allocation": 0, "feature": nc["id"]}), "mv option")
    tags = {t["label"]: t for t in ok(a.get(f"/projects/{pid}/tags/"), "tags")["results"]}
    for label, color in TAGS.items():
        if label not in tags:
            tags[label] = ok(a.post(f"/projects/{pid}/tags/", json={"label": label, "color": color, "project": pid}), f"tag {label}")
    for name, labels in FLAG_TAGS.items():
        f = feats.get(name)
        if f and not f.get("tags"):
            ok(a.patch(f"/projects/{pid}/features/{f['id']}/", json={"project": pid, "tags": [tags[l]["id"] for l in labels]}), f"tag {name}")

    # no webhooks in this org, ever: warn if someone added one
    hooks = rows(ok(a.get(f"/organisations/{org['id']}/webhooks/"), "org webhooks"))
    for e in env_by.values():
        hooks += rows(ok(a.get(f"/environments/{e['api_key']}/webhooks/"), "env webhooks"))
    if hooks:
        print(f"WARNING: {len(hooks)} webhook(s) exist in {ORG}; evals expect none (remove them in Flagsmith)")

    vals = cfg | {"ORGANISATION_ID": org["id"], "PROJECT_ID": pid,
                  "DEV_ENV_ID": env_by["Development"]["id"], "DEV_ENV_KEY": env_by["Development"]["api_key"],
                  "PROD_ENV_ID": env_by["Production"]["id"], "PROD_ENV_KEY": env_by["Production"]["api_key"]}
    OUT.write_text("# The evals' own Flagsmith org (scripts/setup_eval_org.py). Generated; local only. Do not commit.\n"
                   + "\n".join(f"{k}={v}" for k, v in vals.items()) + "\n")
    OUT.chmod(0o600)
    print(f"organisation '{ORG}' (id {org['id']}), project '{PROJECT}' (id {pid}): Development env "
          f"{env_by['Development']['id']}, Production env {env_by['Production']['id']}; {len(PEOPLE)} eval-only people (<key>@{EMAIL_DOMAIN})")
    print(f"ids and eval passwords written to {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
