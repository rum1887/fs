"""Which Flagsmith project this code belongs to: the `flagsmith.json` that the official Flagsmith CLI writes
(`flagsmith init`). Read the same way the CLI reads it (github.com/Flagsmith/flagsmith-cli, internal/config):

  - the nearest flagsmith.json walking up from the current folder to the git top level; outside a git repository only
    the current folder counts, so a stray file higher up never applies silently
  - "project" / "organisation": a numeric ID (number or numeric string) or a name
  - "environment": the environment's client-side SDK key; "apiUrl": the Flagsmith API base URL

So a repo bound once with `flagsmith init` makes `fs` (and the VS Code extension) work in that project automatically.
"""
from __future__ import annotations

import json
from pathlib import Path

FILE_NAME = "flagsmith.json"


def _git_top(d: Path) -> Path | None:
    for cur in [d, *d.parents]:
        if (cur / ".git").exists():
            return cur
    return None


def discover(start: str | Path | None = None) -> Path | None:
    d = Path(start or Path.cwd()).resolve()
    stop = _git_top(d) or d
    for cur in [d, *d.parents]:
        f = cur / FILE_NAME
        if f.is_file():
            return f
        if cur == stop:
            return None
    return None


def _ref(v):
    """ID or name, like the CLI's Ref: 12, "12" → 12; "acme-api" → "acme-api"; missing → None."""
    if v is None:
        return None
    if isinstance(v, int):
        return v or None
    s = str(v).strip()
    return int(s) if s.isdigit() else (s or None)


def load(start: str | Path | None = None) -> dict | None:
    """{"path", "project", "organisation", "environment", "api_url"} or None when this code isn't bound."""
    f = discover(start)
    if not f:
        return None
    try:
        d = json.loads(f.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict):
        return None
    return {"path": str(f), "project": _ref(d.get("project")), "organisation": _ref(d.get("organisation")),
            "environment": (d.get("environment") or None), "api_url": (d.get("apiUrl") or None)}


def match(binding: dict, projects: list[dict]) -> dict | None:
    """The project (from /api/projects) this binding names, by ID or by name."""
    p = binding.get("project")
    if p is None:
        return None
    for x in projects:
        if (isinstance(p, int) and x["project"] == p) or (isinstance(p, str) and x["project_name"].lower() == p.lower()):
            return x
    return None
