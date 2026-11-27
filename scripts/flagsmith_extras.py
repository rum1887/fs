"""Free Flagsmith features the assistants use. Idempotent; run after setup_flagsmith.py (it calls this too).

    .venv/bin/python scripts/flagsmith_extras.py

- multivariate: new_checkout gets a "one_page" variation (0% to start), so rollouts use Flagsmith's own % split
- tags: lifetime (temporary / permanent) and owning team, so cleanup and routing can use them
- webhook: each environment tells the assistants the moment a flag changes, and who changed it
"""
from __future__ import annotations

import os

import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
read = lambda p: dict(l.split("=", 1) for l in p.read_text().splitlines() if "=" in l and not l.startswith("#"))
ADM = read(Path(os.environ.get("FLAGSMITH_ADMIN_ENV", ROOT.parent / "flagshield" / ".flagsmith.env")))
CFG = read(ROOT / ".flagsmith-users.env")
API = CFG["FLAGSMITH_API_URL"].rstrip("/") + "/api/v1"
PID = CFG["PROJECT_ID"]
# Flagsmith runs in Docker; the assistants run on the host
HOOK_URL = "http://host.docker.internal:8800/api/hooks/flagsmith"

TAGS = {"temporary": "#f59e0b", "permanent": "#0f766e", "team: checkout": "#6366f1", "team: search": "#ec4899",
        "team: growth": "#14b8a6", "team: platform": "#64748b"}
FLAG_TAGS = {"new_checkout": ["temporary", "team: checkout"], "dark_mode": ["temporary", "team: growth"],
             "free_shipping_banner": ["permanent", "team: growth"], "holiday_banner_2025": ["temporary", "team: growth"],
             "legacy_search_v1": ["temporary", "team: search"]}


def admin() -> httpx.Client:
    tok = httpx.post(API + "/auth/login/", json={"email": ADM["FLAGSMITH_ADMIN_EMAIL"], "password": ADM["FLAGSMITH_ADMIN_PASSWORD"]}).json()["key"]
    return httpx.Client(base_url=API, headers={"Authorization": f"Token {tok}"}, timeout=15)


def ok(r, what):
    if r.status_code >= 400:
        sys.exit(f"{what}: {r.status_code} {r.text[:200]}")
    return r.json() if r.content else {}


def run(c: httpx.Client, secret: str | None = None) -> dict:
    feats = {f["name"]: f for f in ok(c.get(f"/projects/{PID}/features/?page_size=100"), "features")["results"]}
    # multivariate new_checkout
    nc = feats.get("new_checkout")
    if nc and not nc.get("multivariate_options"):
        ok(c.post(f"/projects/{PID}/features/{nc['id']}/mv-options/", json={"type": "unicode", "string_value": "one_page",
                                                                            "default_percentage_allocation": 0, "feature": nc["id"]}), "mv option")
        print("new_checkout: added the one_page variation (0% of users)")
    # tags
    have = {t["label"]: t for t in ok(c.get(f"/projects/{PID}/tags/"), "tags")["results"]}
    for label, color in TAGS.items():
        if label not in have:
            have[label] = ok(c.post(f"/projects/{PID}/tags/", json={"label": label, "color": color, "project": int(PID)}), f"tag {label}")
    for name, labels in FLAG_TAGS.items():
        f = feats.get(name)
        if f and not f.get("tags"):
            ok(c.patch(f"/projects/{PID}/features/{f['id']}/", json={"project": int(PID),
                                                                     "tags": [have[l]["id"] for l in labels]}), f"tag {name}")
    print("tags:", ", ".join(TAGS))
    # webhooks: one per environment, signed with a shared secret
    for env in ("DEV", "PROD"):
        key = CFG[f"{env}_ENV_KEY"]
        hooks = ok(c.get(f"/environments/{key}/webhooks/"), "webhooks")
        hooks = hooks.get("results", hooks) if isinstance(hooks, dict) else hooks
        if not any(h["url"] == HOOK_URL for h in hooks):
            ok(c.post(f"/environments/{key}/webhooks/", json={"url": HOOK_URL, "enabled": True, "secret": secret or ""}), f"webhook {env}")
    print("webhooks ->", HOOK_URL)
    # Feature Health: a webhook provider the app's monitor reports to; agents read health from Flagsmith
    provs = ok(c.get(f"/projects/{PID}/feature-health/providers/"), "health providers")
    if not any(p_["name"] == "Webhook" for p_ in provs):
        ok(c.post(f"/projects/{PID}/feature-health/providers/", json={"name": "Webhook"}), "health provider")
        provs = ok(c.get(f"/projects/{PID}/feature-health/providers/"), "health providers")
    url = next(p_["webhook_url"] for p_ in provs if p_["name"] == "Webhook")
    envfile = ROOT / ".flagsmith-users.env"
    if "HEALTH_WEBHOOK_URL=" not in envfile.read_text():
        with open(envfile, "a") as fh:
            fh.write(f"HEALTH_WEBHOOK_URL={url}\n")
    print("feature health: webhook provider ready")
    return {t: have[t]["id"] for t in TAGS}


if __name__ == "__main__":
    import secrets
    secret = CFG.get("WEBHOOK_SECRET") or secrets.token_urlsafe(24)
    if "WEBHOOK_SECRET" not in CFG:   # keep it next to the other local settings (git-ignored)
        with open(ROOT / ".flagsmith-users.env", "a") as fh:
            fh.write(f"WEBHOOK_SECRET={secret}\n")
    run(admin(), secret)
