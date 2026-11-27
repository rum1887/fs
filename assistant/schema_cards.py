"""Cards for ANY Flagsmith write, generated from the tool's own schema.

Flagsmith's MCP server publishes every tool with a JSON schema (required fields, types, allowed values, descriptions)
and says whether it reads, writes or deletes. This turns a model's proposed call into a checked, readable card:

    prepare(token, tool, args, words) ->
        fills what the workspace knows (project, organisation), converts names to ids (flag, segment, environment),
        drops fields the server sets itself (id, uuid, timestamps), checks types and allowed values, and refuses to
        invent: a required field the person didn't give, or a name they didn't say, becomes a question with options.
    -> {"args": ..., "title": "Create a new user segment ...", "lines": ["name: test", "environment: Development"]}

The person's answer to a question fills that one field and the same call is checked again (answer()).
"""
from __future__ import annotations

import json
import re
import time

from . import flagsmith as fs
from . import tools_agent

SERVER_SET = {"id", "uuid", "created_at", "updated_at", "deleted_at", "page", "page_size", "version", "version_of"}
ENV_PARAMS = {"environment_api_key": "key", "environment": "id", "environment_pk": "id", "environment_id": "id"}
PROJECT_PARAMS = {"project_pk", "project"}
FEATURE_PARAMS = {"feature", "feature_pk", "feature_id"}
SEGMENT_PARAMS = {"segment", "segment_id"}
NAMED = {"name"}                                   # free text the person must have said themselves
PENDING: dict[str, dict] = {}                      # person -> a call waiting for one answer


class NeedsInfo(Exception):
    def __init__(self, question: str, options: list[str] | None = None, field: str | None = None):
        super().__init__(question)
        self.options, self.field = options or [], field


def _types(p: dict) -> set[str]:
    if "anyOf" in p:
        return {t for x in p["anyOf"] for t in _types(x)}
    t = p.get("type")
    return set(t) if isinstance(t, list) else {t} if t else set()


def _enum(p: dict) -> list:
    if "enum" in p:
        return [e for e in p["enum"] if e not in ("", None)]
    for x in p.get("anyOf") or []:
        if x.get("enum"):
            return [e for e in x["enum"] if e not in ("", None)]
    return []


def _human(field: str, p: dict) -> str:
    d = (p.get("description") or "").split("\n")[0].split("(Path parameter)")[0].strip(" .")
    return d if d and not d.startswith("*") else field.replace("__path", "").replace("_pk", "").replace("_", " ")


def _coerce(v, types: set[str]):
    if isinstance(v, str):
        if "integer" in types and re.fullmatch(r"-?\d+", v.strip()):
            return int(v)
        if "number" in types and re.fullmatch(r"-?\d+(\.\d+)?", v.strip()):
            return float(v)
        if "boolean" in types and v.strip().lower() in ("true", "false", "yes", "no", "on", "off"):
            return v.strip().lower() in ("true", "yes", "on")
        if ("object" in types or "array" in types) and v.strip()[:1] in "[{":
            try:
                return json.loads(v)
            except ValueError:
                pass
    return v


def _said(value: str, words: str) -> bool:
    return str(value).lower().replace("_", " ") in words.lower().replace("_", " ")


async def prepare(token: str, tool: dict, args: dict, words: str) -> dict:
    """Check a write call against its schema. Raises NeedsInfo for anything the person must decide."""
    sch = tool["schema"] if isinstance(tool["schema"], dict) else {}
    props, required = sch.get("properties") or {}, set(sch.get("required") or [])
    # keep what the schema knows; a required field missing from its properties (Flagsmith's create_metric lists
    # `definition` as required but not as a property) is still kept
    a = {k: v for k, v in (args or {}).items() if (k in props or k in required) and (k not in SERVER_SET or k in required)
         and v not in ("", None)}
    shown: dict[str, str] = {}

    # what the workspace already knows
    for k in PROJECT_PARAMS & set(props):
        if k in required or k in a:
            a[k] = str(fs.PID) if "string" in _types(props[k]) and "integer" not in _types(props[k]) else fs.PID
            shown["project"] = fs.ws().get("project_name") or str(fs.PID)
    if "organisation_pk" in props:
        a["organisation_pk"] = fs.ws().get("org")

    # environments: names → the form the tool wants; from the person's words if missing
    for k, form in ENV_PARAMS.items():
        if k not in props or (k not in required and k not in a):
            continue
        v = a.get(k)
        env = next((n for n, e in fs.ENVS.items() if v in (n, e["key"], e["id"], str(e["id"]))), None) if v is not None else None
        env = env or fs.env_from_text(words)
        if not env:
            raise NeedsInfo("Which environment?", list(fs.ENVS), k)
        a[k] = fs.ENVS[env][form]
        shown["environment"] = env

    # flags and segments: names → ids
    if FEATURE_PARAMS & set(props):
        flags = await fs.flags(token, fs.prod())
        for k in FEATURE_PARAMS & set(props):
            if k not in required and k not in a:
                continue
            v = a.get(k)
            f = next((x for x in flags if v in (x["name"], x["id"], str(x["id"]))), None) if v is not None else None
            if not f:
                named = [x for x in flags if _said(x["name"], words)]
                f = named[0] if len(named) == 1 else None
            if not f:
                raise NeedsInfo("Which flag?", [x["name"] for x in flags][:12], k)
            a[k] = f["id"]
            shown["flag"] = f["name"]
    if SEGMENT_PARAMS & set(props):
        segs = await fs.segments(token)
        for k in SEGMENT_PARAMS & set(props):
            if k not in required and k not in a:
                continue
            v = a.get(k)
            sg = next((x for x in segs if v in (x["name"], x["id"], str(x["id"]))), None) if v is not None else None
            if not sg:
                named = [x for x in segs if _said(x["name"], words)]
                sg = named[0] if len(named) == 1 else None
            if not sg:
                raise NeedsInfo("Which segment?", [x["name"] for x in segs][:12], k)
            a[k] = sg["id"]
            shown["segment"] = sg["name"]

    # names are the person's own words
    for k in NAMED & set(props):
        if k in a and not _said(a[k], words):
            a.pop(k)
        if k in required and k not in a:
            raise NeedsInfo(f"What should it be called?", [], k)

    # types and allowed values
    for k, v in list(a.items()):
        p = props.get(k, {})
        v = a[k] = _coerce(v, _types(p))
        allowed = _enum(p)
        if allowed and v not in allowed:
            raise NeedsInfo(f"{_human(k, p).capitalize()}: which one?", [str(x) for x in allowed], k)

    missing = [k for k in required if k not in a]
    if missing:
        k = missing[0]
        p = props.get(k, {})
        raise NeedsInfo(f"{tool['name'].replace('_', ' ').capitalize()} needs {_human(k, p)}. What should it be?",
                        [str(x) for x in _enum(p)], k)

    title = re.split(r"(?<=[.!?])\s", (tool.get("description") or tool["name"]).strip())[0]
    lines = [f"{k}: {v}" for k, v in shown.items()] + \
            [f"{_human(k, props.get(k, {}))}: {v if isinstance(v, (str, int, float, bool)) else json.dumps(v, default=str)[:120]}"
             for k, v in a.items()
             if k not in PROJECT_PARAMS | set(ENV_PARAMS) | FEATURE_PARAMS | SEGMENT_PARAMS | {"organisation_pk"}]
    return {"args": a, "title": title, "lines": lines}


def remember(owner: str, tool: dict, args: dict, words: str, field: str | None) -> None:
    PENDING[owner] = {"tool": tool, "args": dict(args or {}), "words": words, "field": field, "ts": time.time()}


async def answer(owner: str, token: str, text: str) -> dict | None:
    """The person's reply to the question a pending call asked. Returns the card result, or None if it isn't an answer."""
    p = PENDING.get(owner)
    if not p or time.time() - p["ts"] > 1800:
        PENDING.pop(owner, None)
        return None
    low = text.strip()
    if len(low.split()) > 8 or re.search(r"\b(tell me|watch|what|which|who|how|show|list|schedule)\b", low, re.I):
        PENDING.pop(owner, None)          # a new request, not an answer
        return None
    PENDING.pop(owner, None)
    if p["field"]:
        p["args"][p["field"]] = low.strip(" .\"'“”")
    return {"tool": p["tool"], "args": p["args"], "words": p["words"] + " " + low}


def card(me: str, tool: dict, ready: dict, text: str) -> int:
    return tools_agent.tool_card(me, tool, ready["args"], text, title=ready["title"], lines=ready["lines"])
