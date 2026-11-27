"""Tiny helper: act in Flagsmith as one Shipyard person (their own login), for tests and demos.

    .venv/bin/python scripts/fs_as.py flag set dark_mode Development --enabled true
    .venv/bin/python scripts/fs_as.py flag set free_shipping_banner Development --value "Free shipping today"
    .venv/bin/python scripts/fs_as.py flag override new_checkout Development "beta testers" one_page
    .venv/bin/python scripts/fs_as.py flag clear-overrides new_checkout Development
"""
import argparse
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
CFG = dict(l.split("=", 1) for l in (ROOT / ".flagsmith-users.env").read_text().splitlines() if "=" in l and not l.startswith("#"))
API = CFG["FLAGSMITH_API_URL"] + "/api/v1"
PID = int(CFG["PROJECT_ID"])
ENVS = {"Development": (int(CFG["DEV_ENV_ID"]), CFG["DEV_ENV_KEY"]), "Production": (int(CFG["PROD_ENV_ID"]), CFG["PROD_ENV_KEY"])}


def login(who):
    c = httpx.Client(base_url=API, timeout=10)
    r = c.post("/auth/login/", json={"email": CFG[f"{who.upper()}_EMAIL"], "password": CFG[f"{who.upper()}_PASSWORD"]})
    c.headers["Authorization"] = "Token " + r.json()["key"]
    return c


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("who"); ap.add_argument("action", choices=["set", "override", "clear-overrides"])
    ap.add_argument("flag"); ap.add_argument("env", choices=list(ENVS))
    ap.add_argument("segment", nargs="?"); ap.add_argument("value", nargs="?")
    ap.add_argument("--enabled", choices=["true", "false"]); ap.add_argument("--value", dest="val")
    a = ap.parse_args()
    c = login(a.who)
    eid, ekey = ENVS[a.env]
    feat = next(f for f in c.get(f"/projects/{PID}/features/", params={"search": a.flag}).json()["results"] if f["name"] == a.flag)
    states = c.get("/features/featurestates/", params={"environment": eid, "feature": feat["id"]}).json()["results"]
    if a.action == "set":
        d = next(s for s in states if not s["feature_segment"] and not s["identity"])
        body = {"feature": feat["id"], "environment": eid, "enabled": d["enabled"], "feature_state_value": d["feature_state_value"]}
        if a.enabled:
            body["enabled"] = a.enabled == "true"
        if a.val is not None:
            body["feature_state_value"] = {"type": "unicode", "string_value": a.val}
        r = c.put(f"/features/featurestates/{d['id']}/", json=body)
    elif a.action == "override":
        seg = next(s for s in c.get(f"/projects/{PID}/segments/").json()["results"] if s["name"] == a.segment)
        fs = c.post("/features/feature-segments/", json={"feature": feat["id"], "segment": seg["id"], "environment": eid})
        if fs.status_code >= 300:
            sys.exit(f"{a.who}: {fs.status_code} {fs.text[:200]}")
        r = c.post("/features/featurestates/", json={"feature": feat["id"], "environment": eid, "feature_segment": fs.json()["id"],
                                                     "enabled": True, "feature_state_value": {"type": "unicode", "string_value": a.value}})
    else:
        for fseg in c.get("/features/feature-segments/", params={"environment": eid, "feature": feat["id"]}).json()["results"]:
            c.delete(f"/features/feature-segments/{fseg['id']}/")
        print(f"{a.who}: cleared overrides on {a.flag} in {a.env}")
        return
    print(f"{a.who}: {a.action} {a.flag} in {a.env} -> {r.status_code}" + (f" {r.text[:120]}" if r.status_code >= 300 else ""))


if __name__ == "__main__":
    main()
