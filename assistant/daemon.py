"""fs daemon: keep fs running in the background, started at login and restarted if it stops.

Two jobs:
  agent   `fs up`      Flagsmith's MCP server + the fs agent (watches, schedules, webhooks) on 127.0.0.1:<port>
  alerts  `fs alerts`  your alerts as desktop notifications, no terminal needed (needs `fs login` once)

macOS: launchd user agents (~/Library/LaunchAgents/dev.fs-agent.*.plist). Linux: systemd user units.
Logs: <fs home>/data/logs/.

    fs daemon install | uninstall | status | logs [agent|alerts] | restart
"""
from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .config import HOME

LABEL = "dev.fs-agent"
JOBS = {"agent": ["up"], "alerts": ["alerts"]}
LOGS = Path(HOME) / "data" / "logs"


def _fs_command() -> list[str]:
    """How to run this same fs (this Python, this package), whatever PATH launchd gives us."""
    return [sys.executable, "-m", "assistant.cli"]


def _path() -> str:
    """launchd starts jobs with a bare PATH; keep the folders where uvx, ollama and docker live."""
    want = [str(Path(sys.executable).parent), str(Path.home() / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin",
            "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    for tool in ("uvx", "ollama", "docker"):
        p = shutil.which(tool)
        if p:
            want.insert(0, str(Path(p).parent))
    return ":".join(dict.fromkeys(want))


# ---------------- macOS (launchd) ----------------

def _plist_path(job: str) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.{job}.plist"


def _plist(job: str) -> dict:
    return {
        "Label": f"{LABEL}.{job}",
        "ProgramArguments": _fs_command() + JOBS[job],
        "WorkingDirectory": str(HOME),
        "EnvironmentVariables": {"PATH": _path(), "FS_HOME": str(HOME), "PYTHONUNBUFFERED": "1", "FS_DAEMON": "1"},
        "RunAtLoad": True,
        "KeepAlive": True,                 # restart it if it ever stops
        "ThrottleInterval": 20,            # but not more often than every 20 s
        "ProcessType": "Background",
        "SoftResourceLimits": {"NumberOfFiles": 4096},   # launchd's default is 256
        "StandardOutPath": str(LOGS / f"{job}.log"),
        "StandardErrorPath": str(LOGS / f"{job}.log"),
    }


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _unload(job: str, wait: float = 15) -> None:
    """Stop and unregister a job, and wait until launchd has really let go of it."""
    _launchctl("bootout", f"{_domain()}/{LABEL}.{job}")
    end = time.time() + wait
    while time.time() < end and _launchctl("print", f"{_domain()}/{LABEL}.{job}").returncode == 0:
        time.sleep(0.5)


# ---------------- Linux (systemd --user) ----------------

def _unit_path(job: str) -> Path:
    return Path.home() / ".config" / "systemd" / "user" / f"fs-{job}.service"


def _unit(job: str) -> str:
    cmd = " ".join(f'"{x}"' for x in _fs_command() + JOBS[job])
    return f"""[Unit]
Description=fs {job} (personal Flagsmith agent)
After=network-online.target

[Service]
ExecStart={cmd}
WorkingDirectory={HOME}
Environment=PATH={_path()} FS_HOME={HOME} PYTHONUNBUFFERED=1 FS_DAEMON=1
Restart=always
RestartSec=20
StandardOutput=append:{LOGS / f'{job}.log'}
StandardError=append:{LOGS / f'{job}.log'}

[Install]
WantedBy=default.target
"""


# ---------------- commands ----------------

def install(jobs: list[str]) -> None:
    LOGS.mkdir(parents=True, exist_ok=True)
    for job in jobs:
        if sys.platform == "darwin":
            p = _plist_path(job)
            p.parent.mkdir(parents=True, exist_ok=True)
            _unload(job)                                                    # replace an older version cleanly
            p.write_bytes(plistlib.dumps(_plist(job)))
            for _ in range(10):                  # launchd can still be tearing the old one down: retry briefly
                r = _launchctl("bootstrap", _domain(), str(p))
                if r.returncode == 0:
                    break
                time.sleep(1)
            print(f"  {job}: " + ("installed, running, starts at login" if r.returncode == 0 else f"failed: {r.stderr.strip()}"))
        elif shutil.which("systemctl"):
            p = _unit_path(job)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(_unit(job))
            subprocess.run(["systemctl", "--user", "daemon-reload"])
            r = subprocess.run(["systemctl", "--user", "enable", "--now", f"fs-{job}.service"], capture_output=True, text=True)
            print(f"  {job}: " + ("installed, running, starts at login" if r.returncode == 0 else f"failed: {r.stderr.strip()}"))
        else:
            sys.exit("fs daemon needs macOS (launchd) or Linux with systemd. Otherwise run `fs up` and `fs alerts` yourself.")


def uninstall(jobs: list[str]) -> None:
    for job in jobs:
        if sys.platform == "darwin":
            _unload(job)
            _plist_path(job).unlink(missing_ok=True)
        elif shutil.which("systemctl"):
            subprocess.run(["systemctl", "--user", "disable", "--now", f"fs-{job}.service"], capture_output=True)
            _unit_path(job).unlink(missing_ok=True)
        print(f"  {job}: removed (stopped; won't start at login)")


def state(job: str) -> dict:
    """{installed, running, pid, last_exit}"""
    if sys.platform == "darwin":
        installed = _plist_path(job).exists()
        r = _launchctl("print", f"{_domain()}/{LABEL}.{job}")
        out = r.stdout if r.returncode == 0 else ""
        pid = next((ln.split("=")[1].strip() for ln in out.splitlines() if ln.strip().startswith("pid =")), None)
        last = next((ln.split("=")[1].strip() for ln in out.splitlines() if "last exit code" in ln), None)
        return {"installed": installed, "loaded": bool(out), "running": bool(pid), "pid": pid, "last_exit": last}
    if shutil.which("systemctl"):
        r = subprocess.run(["systemctl", "--user", "is-active", f"fs-{job}.service"], capture_output=True, text=True)
        return {"installed": _unit_path(job).exists(), "loaded": True, "running": r.stdout.strip() == "active", "pid": None, "last_exit": None}
    return {"installed": False, "loaded": False, "running": False, "pid": None, "last_exit": None}


def status() -> int:
    bad = 0
    for job in JOBS:
        s = state(job)
        if s["running"]:
            print(f"  ● {job:<7} running (pid {s['pid']})" if s["pid"] else f"  ● {job:<7} running")
        elif s["installed"]:
            bad += 1
            print(f"  ○ {job:<7} installed but not running" + (f" (last exit {s['last_exit']})" if s["last_exit"] else "")
                  + f": see fs daemon logs {job}")
        else:
            print(f"  ○ {job:<7} not installed (fs daemon install)")
    return bad


def logs(job: str, lines: int = 40) -> None:
    p = LOGS / f"{job}.log"
    if not p.exists():
        print(f"no log yet for {job}")
        return
    print("".join(p.read_text(errors="replace").splitlines(keepends=True)[-lines:]))


def wait_running(job: str, seconds: float = 20) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if state(job)["running"]:
            return True
        time.sleep(1)
    return False
