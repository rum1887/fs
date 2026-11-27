"""The Flagsmith tools agent: any of the Flagsmith MCP server's tools, chosen from plain words.

    request ─► 1. pick one tool from all of them (short list, strict JSON enum)          ~1-2 s
            ─► 2. fill its arguments from its own schema + real IDs for this project      ~1-3 s
            ─► read tool   : run it now with your token, answer in plain words
               write/delete: a card with the exact tool + arguments; nothing runs until you press Apply
Flagsmith checks your permissions on every call (your own token), so that is the only limit.
"""
from __future__ import annotations

import json
import re

import httpx

from . import flagsmith as fs, llm, store, team

say = lambda me, t: store.add_message(me, "self", "assistant", t)


def _short(desc: str) -> str:
    return re.split(r"(?<=[.!?])\s", desc.replace("\n", " "), maxsplit=1)[0][:110]


async def _ollama(system: str, user: str, schema: dict | str, temp: float = 0) -> dict | None:
    """(name kept for history) one JSON answer from whichever model is configured"""
    return await llm.json(system, user, schema, temperature=temp)


async def context(token: str) -> str:
    """Real IDs the arguments can refer to."""
    lines = [f"project_pk / project id: {fs.PID}"]
    try:
        orgs = await fs.mcp_call(token, "list_organizations", {})
        orgs = orgs.get("results", orgs) if isinstance(orgs, dict) else orgs
        lines.append("organisations: " + ", ".join(f"{o['name']} (id {o['id']})" for o in orgs[:5]))
    except Exception:
        pass
    lines.append("environments: " + ", ".join(f"{n} (id {e['id']}, api key {e['key']})" for n, e in fs.ENVS.items()))
    try:
        lines.append("flags/features: " + ", ".join(f"{f['name']} (id {f['id']})" for f in await fs.flags(token, fs.prod())))
        lines.append("segments: " + ", ".join(f"{s['name']} (id {s['id']})" for s in await fs.segments(token)))
    except Exception:
        pass
    return "\n".join(lines)


# Segments: Flagsmith wants nested rules (ALL -> ANY -> conditions). A small model fills this flat form instead.
SEGMENT_FORM = {"type": "object", "required": ["name", "conditions"], "properties": {
    "name": {"type": "string"},
    "conditions": {"type": "array", "items": {"type": "object", "required": ["property", "operator", "value"], "properties": {
        "property": {"type": "string", "description": "trait name, e.g. country, plan, role; or $.identity.key for a % split"},
        "operator": {"type": "string", "enum": ["EQUAL", "NOT_EQUAL", "CONTAINS", "NOT_CONTAINS", "GREATER_THAN", "LESS_THAN",
                                               "IN", "REGEX", "PERCENTAGE_SPLIT", "IS_SET", "IS_NOT_SET"]},
        "value": {"type": "string"}}}}}}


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


async def handle(me: str, token: str, perms: dict, text: str) -> None:
    cat = await fs.catalog(token)
    by_name = {t["name"]: t for t in cat}
    # 1. which tool
    menu = "\n".join(f"{t['name']} [{t['kind']}]: {_short(t['description'])}" for t in cat)
    pick = await _ollama(
        "Pick the ONE Flagsmith MCP tool that does what the person asks. 'none' if no tool fits. Tools:\n" + menu,
        text, {"type": "object", "required": ["tool"], "properties": {"tool": {"type": "string", "enum": list(by_name) + ["none"]}}})
    tool = by_name.get((pick or {}).get("tool", "none"))
    if not tool:
        say(me, "I couldn't match that to anything Flagsmith can do. Could you say it another way? "
                "For example “list the segments”, “create a segment for users in Germany” or “show experiments”.")
        return
    # 2. its arguments
    ctx = await context(token)
    schema = tool["schema"] if isinstance(tool["schema"], dict) else {"type": "object"}
    if tool["name"] == "create_project_segment":
        form = await _ollama("Describe the segment the person wants: a short lowercase name and its conditions on user traits "
                             "(e.g. country EQUAL Germany, plan EQUAL beta; '10% of users' is PERCENTAGE_SPLIT with value 10).",
                             text, SEGMENT_FORM)
        args = segment_args(form) if form and form.get("conditions") else None
    else:
        sys_ = (f"Fill in the arguments for the Flagsmith tool {tool['name']}: {tool['description'][:600]}\n"
                f"Real values you can use:\n{ctx}\n"
                f"Required arguments: {', '.join(schema.get('required', [])) or 'none'}. Include those, plus optional ones ONLY if the "
                "request clearly asks for them (a name, a filter it mentions). Leave every other optional argument out. "
                "Never make up ids or values. Answer with the JSON arguments.")
        args = await _ollama(sys_, text, schema) or await _ollama(sys_ + "\nJSON schema: " + json.dumps(schema)[:4000], text, "json")
    if args is None:
        say(me, f"I found the right tool ({tool['name']}) but couldn't work out its details. Could you be more specific?")
        return
    args = clean_args(args, schema, text, read=tool["kind"] == "read", ctx=ctx)
    missing = [r for r in schema.get("required", []) if r not in args]
    if missing:
        say(me, f"To use {tool['name']} I still need: {', '.join(missing)}. What should {'they' if len(missing) > 1 else 'it'} be?")
        return
    # 3a. reads run now
    if tool["kind"] == "read":
        try:
            res = await fs.mcp_call(token, tool["name"], args)
        except fs.FlagsmithError as e:
            say(me, refused(tool["name"], e))
            return
        ans = await _ollama("Answer the person's question from this Flagsmith data in plain words: short bullet points, "
                            "names not ids where possible, no JSON. Answer with JSON {reply}.",
                            f"Question: {text}\nData from {tool['name']}: {pretty(res)}",
                            {"type": "object", "required": ["reply"], "properties": {"reply": {"type": "string"}}})
        say(me, ((ans or {}).get("reply") or pretty(res, 1200)) + f"\n(from {tool['name']})")
        return
    # 3b. writes and deletes: a card; nothing runs until a person presses Apply
    tool_card(me, tool, args, text)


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
