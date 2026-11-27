"""Show what Flag and Smith can actually do in Flagsmith, per environment, using their own logins.

Writes are no-ops (the current value is written back), so nothing changes.
    .venv/bin/python scripts/check_access.py
"""
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
cfg = dict(l.split("=", 1) for l in (ROOT / ".flagsmith-users.env").read_text().splitlines()
           if "=" in l and not l.startswith("#"))
API = cfg["FLAGSMITH_API_URL"] + "/api/v1"
PID = int(cfg["PROJECT_ID"])
ENVS = {"Development": (int(cfg["DEV_ENV_ID"]), cfg["DEV_ENV_KEY"]), "Production": (int(cfg["PROD_ENV_ID"]), cfg["PROD_ENV_KEY"])}


def login(who):
    c = httpx.Client(base_url=API, timeout=10)
    t = c.post("/auth/login/", json={"email": cfg[f"{who}_EMAIL"], "password": cfg[f"{who}_PASSWORD"]}).json()["key"]
    c.headers["Authorization"] = f"Token {t}"
    return c


def mark(code):
    return "yes" if code < 300 else ("NO (403)" if code == 403 else f"? {code}")


import tomllib
TEAM = tomllib.loads((ROOT / "team.toml").read_text())
for person in TEAM["people"]:
    who, name = person["key"].upper(), f"{person['name']} ({person['role']})"
    c = login(who)
    print(f"\n{name}")
    feats = c.get(f"/projects/{PID}/features/").json()["results"]
    dark = next(f for f in feats if f["name"] == "dark_mode")
    for env_name, (eid, ekey) in ENVS.items():
        read = c.get(f"/projects/{PID}/features/", params={"environment": eid})
        st = c.get("/features/featurestates/", params={"environment": eid, "feature": dark["id"]})
        if st.status_code >= 300:
            print(f"  {env_name:12} read flags: {mark(read.status_code)} | change dark_mode: cannot read state ({st.status_code})")
            continue
        d = next(x for x in st.json()["results"] if not x["feature_segment"] and not x["identity"])
        w = c.put(f"/features/featurestates/{d['id']}/", json={"feature": dark["id"], "environment": eid,
                                                                "enabled": d["enabled"], "feature_state_value": d["feature_state_value"]})
        mine = c.get(f"/environments/{ekey}/my-permissions/")
        mj = mine.json() if mine.status_code == 200 else {}
        exp = c.get(f"/environments/{ekey}/experiments/")
        print(f"  {env_name:12} read flags: {mark(read.status_code)} | change dark_mode: {mark(w.status_code)} | "
              f"experiments: {mark(exp.status_code)} | env admin: {mj.get('admin')} | own permissions: {mj.get('permissions')}")
    mp = c.get(f"/projects/{PID}/my-permissions/")
    print(f"  project      own permissions visible: {mp.json() if mp.status_code == 200 else mp.status_code}")
