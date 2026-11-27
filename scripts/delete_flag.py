"""Delete a Shipyard flag for good (admin login). Used by tests to remove flags they created.

    .venv/bin/python scripts/delete_flag.py <flag_name>
"""
import os
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
adm = dict(l.split("=", 1) for l in (Path(os.environ.get("FLAGSMITH_ADMIN_ENV", ROOT.parent / "flagshield" / ".flagsmith.env"))).read_text().splitlines() if "=" in l and not l.startswith("#"))
cfg = dict(l.split("=", 1) for l in (ROOT / ".flagsmith-users.env").read_text().splitlines() if "=" in l and not l.startswith("#"))
api = cfg["FLAGSMITH_API_URL"].rstrip("/") + "/api/v1"
tok = httpx.post(api + "/auth/login/", json={"email": adm["FLAGSMITH_ADMIN_EMAIL"], "password": adm["FLAGSMITH_ADMIN_PASSWORD"]}).json()["key"]
h = {"Authorization": f"Token {tok}"}
for name in sys.argv[1:]:
    feats = httpx.get(f"{api}/projects/{cfg['PROJECT_ID']}/features/?search={name}", headers=h).json()["results"]
    for f in [f for f in feats if f["name"] == name]:
        r = httpx.delete(f"{api}/projects/{cfg['PROJECT_ID']}/features/{f['id']}/", headers=h)
        print(f"deleted {name}" if r.status_code in (200, 204) else f"could not delete {name}: {r.status_code}")
