"""Save / restore every Shipyard flag's on/off state and value in both environments (used by tests/run_tests.sh).

    .venv/bin/python scripts/flag_snapshot.py save data/flags-before.json
    .venv/bin/python scripts/flag_snapshot.py restore data/flags-before.json
"""
import asyncio
import json
import subprocess
import sys
import os
os.environ.setdefault("AGENT_OBO_ENFORCE", "0")   # an admin script, not an agent
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from assistant import flagsmith as fs, gateway  # noqa: E402

WHO = {"Development": "flag", "Production": "smith"}
mode, path = sys.argv[1], Path(sys.argv[2])
if mode == "save":
    tok = fs.login(fs.CFG["SMITH_EMAIL"], fs.CFG["SMITH_PASSWORD"])
    with gateway.acting_as("insights"):
        snap = {e: {f["name"]: {"enabled": f["enabled"], "value": f["value"]} for f in asyncio.run(fs.flags(tok, e))} for e in fs.ENVS}
    path.write_text(json.dumps(snap, indent=1))
    print(f"saved {sum(len(v) for v in snap.values())} flag states")
else:
    snap = json.loads(path.read_text())
    tok = fs.login(fs.CFG["SMITH_EMAIL"], fs.CFG["SMITH_PASSWORD"])
    with gateway.acting_as("insights"):
        now = {e: {f["name"]: {"enabled": f["enabled"], "value": f["value"]} for f in asyncio.run(fs.flags(tok, e))} for e in fs.ENVS}
    fixed = 0
    for env, flags in snap.items():
        for name, st in flags.items():
            if now.get(env, {}).get(name) not in (None, st):
                args = [sys.executable, str(ROOT / "scripts/fs_as.py"), WHO[env], "set", name, env, "--enabled", str(st["enabled"]).lower()]
                if st["value"] is not None:
                    args += ["--value", str(st["value"])]
                subprocess.run(args, capture_output=True)
                fixed += 1
    print(f"restored {fixed} flag state(s) changed during the tests")
