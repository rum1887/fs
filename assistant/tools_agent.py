"""Helpers for running any of the Flagsmith MCP server's tools from a card: fill and clean a tool's arguments from its
own schema, make the card, run it once approved (with the approver's own token, so Flagsmith checks their permissions),
and explain a refusal in plain words. The agent picks the tool (`search_flagsmith_tools` in agent.py).
"""
from __future__ import annotations

import json
import re

from . import flagsmith as fs, store, team

say = lambda me, t: store.add_message(me, "self", "assistant", t)


def _short(desc: str) -> str:
    return re.split(r"(?<=[.!?])\s", desc.replace("\n", " "), maxsplit=1)[0][:110]


def segment_args(form: dict) -> dict:
    conds = []
    for c in form.get("conditions", []):
        if c.get("operator") == "PERCENTAGE_SPLIT":
            c = {**c, "property": "$.identity.key", "value": re.sub(r"[^0-9.]", "", str(c.get("value"))) or "10"}
        conds.append({"property": c["property"], "operator": c["operator"], "value": str(c["value"])})
    name = re.sub(r"[^a-z0-9_ %-]+", "", str(form.get("name", "")).lower()).strip()
    return {"project_pk": fs.PID, "name": name, "rules": [{"type": "ALL", "rules": [{"type": "ALL", "conditions": conds}], "conditions": []}]}


def clean_args(args: dict, schema: dict, text: str = "", read: bool = False, ctx: str = "") -> dict:
    """Keep only arguments the tool has, with allowed values. Small models add optional filters with made-up values."""
    props = schema.get("properties", {}) if isinstance(schema, dict) else {}
    required = set(schema.get("required", [])) if isinstance(schema, dict) else set()
    low = text.lower()
    out = {}
    for k, v in args.items():
        if v in (None, "", [], {}) or (props and k not in props):
            continue
        p = props.get(k, {})
        allowed = p.get("enum") or next((x.get("enum") for x in p.get("anyOf", []) if isinstance(x, dict) and x.get("enum") and x["enum"] != [""]), None)
        if not allowed:   # "Filter by status (DRAFT, RUNNING, PAUSED, COMPLETED)": allowed values written in the description
            m = re.search(r"\(([A-Z_]{2,}(?:\s*,\s*[A-Z_]{2,})+)\)", p.get("description", ""))
            allowed = [x.strip() for x in m.group(1).split(",")] if m else None
        if allowed and isinstance(v, str) and v not in allowed:
            v = next((x for x in allowed if x.lower() == v.lower()), None)
            if v is None:
                continue
        # reads: an optional filter stays only if the person mentioned it (ids and paging are dropped; Flagsmith defaults apply)
        known = str(v) in re.findall(r"(?:id|key) ([\w-]+)", ctx)     # an id/key we gave it for something the person named
        if read and k not in required and not known and not (isinstance(v, str) and v.lower() in low):
            continue
        out[k] = v
    return out


def pretty(result, limit: int = 3500) -> str:
    return json.dumps(result, default=str)[:limit]


def tool_card(me: str, tool: dict, args: dict, text: str, title: str | None = None, lines: list[str] | None = None) -> int:
    """A card for any Flagsmith MCP write. Nothing runs until a person presses Apply."""
    verb = "deletes something in" if tool["kind"] == "delete" else "changes"
    spec = {"kind": "tool", "tool": tool["name"], "args": args, "tool_kind": tool["kind"], "env": "Project", "action": "tool",
            "flag": None, "segment": None, "value": None, "lines": lines or []}
    impact = {"audience": f"This {verb} Flagsmith", "now": "-", "after": "-", "reach": "-", "journey": None,
              "existing_overrides": [], "notes": (lines or []) + [_short(tool["description"])], "source": "Flagsmith MCP server (schema-checked)"}
    summary = (title.rstrip(".") + (": " + ", ".join(lines[:2]) if lines else "")) if title else \
        f"{tool['name']}: " + ", ".join(f"{k}={json.dumps(v, default=str)[:40]}" for k, v in args.items())
    cid = store.create_card(me, spec, summary[:200], impact, "self", reason=text)
    store.add_message(me, "self", "card", "", card=cid)
    say(me, f"This {verb} Flagsmith, so it waits for you: check the details and press Apply. "
            "Flagsmith will check your permissions when it runs.")
    return cid


def refused(tool: str, e: Exception) -> str:
    msg = str(e)
    if getattr(e, "status", None) == 403 or "403" in msg or "permission" in msg.lower():
        admins = [team.name(k) for k, p in store.directory().items()
                  if k in team.PEOPLE and (p or {}).get("project", {}).get("admin")]
        return (f"Flagsmith says your account doesn't have permission for {tool}. That's your Flagsmith access, not the agent."
                + (f" Project admins who can: {', '.join(admins)}." if admins else " Ask a project admin to grant it or do it."))
    return f"Flagsmith couldn't do {tool}: {msg[:200]}"


async def run_card(token: str, c: dict) -> str:
    sp = c["spec"]
    res = await fs.mcp_call(token, sp["tool"], sp["args"])
    name = res.get("name") if isinstance(res, dict) else None
    return f"{sp['tool']} done" + (f": {name}" if name else "")
