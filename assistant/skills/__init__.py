"""Skills: short guidance files the agent reads when it works in an area, like Claude Code's skills.

Each skill is a markdown file with a little frontmatter:

    ---
    name: experiments
    description: one line, always shown to the model (the index)
    tools: set_up_experiment, get_experiment_results, ...   # agent tools or Flagsmith MCP tools
    watch: experiment | flag | read                         # optional: what "watch it" means after a change here
    ---
    The guidance, loaded only when one of those tools is used in a turn (so the prompt stays small).

Built-in skills live next to this file. Add your own (team conventions, links to your docs) as .md files in
<fs home>/skills/; a file with the same name as a built-in replaces it.
"""
from __future__ import annotations

import re
from pathlib import Path

_CACHE: dict[str, dict] | None = None


def _parse(text: str) -> dict | None:
    m = re.match(r"---\s*\n(.*?)\n---\s*\n(.*)", text, re.S)
    if not m:
        return None
    meta = {}
    for line in m.group(1).splitlines():
        k, _, v = line.partition(":")
        if k.strip():
            meta[k.strip()] = v.strip()
    if "name" not in meta:
        return None
    meta["tools"] = {t.strip() for t in meta.get("tools", "").split(",") if t.strip()}
    meta["body"] = m.group(2).strip()
    return meta


def load(refresh: bool = False) -> dict[str, dict]:
    global _CACHE
    if _CACHE is not None and not refresh:
        return _CACHE
    from ..config import HOME
    out: dict[str, dict] = {}
    for d in (Path(__file__).parent, Path(HOME) / "skills"):
        for f in sorted(d.glob("*.md")) if d.exists() else []:
            s = _parse(f.read_text())
            if s:
                out[s["name"]] = s
    _CACHE = out
    return out


def index() -> str:
    """One line per skill, for the system prompt."""
    return "\n".join(f"- {s['name']}: {s.get('description', '')}" for s in load().values())


def for_tool(tool: str, args: dict | None = None) -> list[dict]:
    """Skills that apply to this tool call (for the generic `flagsmith` tool: to the Flagsmith tool it calls)."""
    names = {tool}
    if tool == "flagsmith" and isinstance(args, dict) and args.get("tool"):
        names.add(str(args["tool"]))
    if tool == "watch" and isinstance(args, dict) and isinstance(args.get("read"), dict):
        names.add(str(args["read"].get("tool", "")))
    return [s for s in load().values() if s["tools"] & names]
