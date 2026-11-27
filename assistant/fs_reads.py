"""Reading anything in Flagsmith, for watches and scheduled summaries.

A "read" is one Flagsmith MCP tool marked read-only by the server (list_*, get_*), with arguments checked against the
tool's own schema. Watches compare successive reads; summaries turn reads into plain words. Nothing here can change
Flagsmith: a tool that isn't read-only is refused before any call is made.
"""
from __future__ import annotations

import hashlib
import json

from . import flagsmith as fs, llm, tools_agent

POLL_SECONDS = 300            # Flagsmith data that isn't pushed by webhooks: check every 5 minutes


class NotARead(ValueError):
    pass


# ---------------- derived reads ----------------
# A derived read is computed only from Flagsmith reads (never writes) and returns a set of items:
#   {"items": {key: {"title", "lines": [...], "subject": {"type": "flag", "name": ..., ...}}}}
# The watcher alerts once per item that newly appears. Add one here (a function + a description) and it can be
# watched and summarised like any Flagsmith read; nothing else needs to change.

async def _stale_flags(token: str, args: dict) -> dict:
    from . import scheduler
    days = int(args.get("days", 7))
    only = (args.get("flag") or "").strip()
    found = await scheduler.find_stale(token, days)
    items = {}
    for name, reasons in found["stale"]:
        if only and name != only:
            continue
        envs = found["rows"][name]["envs"]
        live = envs.get(fs.prod()) or next(iter(envs.values()), {})
        items[name] = {"title": f"{name} looks stale", "lines": reasons,
                       "subject": {"type": "flag", "name": name, "env": fs.prod(), "enabled": live.get("enabled"), "value": live.get("value")}}
    return {"items": items}


async def _experiment_winners(token: str, args: dict) -> dict:
    """Running experiments where Flagsmith gives one variation at least `threshold` chance to be best."""
    from . import experiments
    threshold = float(args.get("threshold", 0.95))
    items = {}
    for env in fs.ENVS:
        try:
            exps = await experiments.experiments(token, env)
        except fs.FlagsmithError:
            continue                                  # experiments are admin-only per environment
        for x in exps:
            if x.get("status") != "running":
                continue
            call = {"tool": "get_experiment_results", "args": {"environment_api_key": fs.ENVS[env]["key"], "experiment_id": x["id"]}}
            try:
                res = await _run_tool(token, call)
            except fs.FlagsmithError:
                continue
            parsed = experiments.parse_results(res)
            names = {}
            for m in parsed["metrics"]:
                if m["metric_id"] is not None and not m["name"] and not names:
                    try:
                        names = {x["id"]: x["name"] for x in await experiments.metrics(token, env)}
                    except fs.FlagsmithError:
                        names = {}
                mname = m["name"] or names.get(m["metric_id"]) or f"metric {m['metric_id']}"
                for key, inf in m["inference"].items():
                    if inf["chance"] is None or float(inf["chance"]) < threshold:
                        continue
                    if any((n or 0) < experiments.MIN_IDENTITIES for n in m["users"].values()):
                        continue                          # not enough users yet: Flagsmith's own floor
                    feature = x.get("feature") if isinstance(x.get("feature"), dict) else {}
                    flag = feature.get("name") or x.get("feature_name") or (x.get("name") or "").split(":")[0].strip()
                    lift = inf["lift"]
                    items[f"{env}:{x['id']}:{key}"] = {
                        "title": f"{x['name']}: {key} is the likely winner ({float(inf['chance']):.0%} chance to win)",
                        "lines": [f"{mname}" + (f": lift {float(lift) * 100:+.1f}% vs control" if lift is not None else ""),
                                  "users " + ", ".join(f"{k} {v}" for k, v in m["users"].items()), f"experiment in {env}"],
                        "subject": {"type": "flag", "name": flag, "env": env, "winner": key, "experiment": x["id"]}}
    return {"items": items}


DERIVED = {
    "fs:stale_flags": ("flags that look stale: Flagsmith lifecycle, no app reads for N days, no overrides, not tagged permanent",
                       _stale_flags, {"days": 7, "flag": ""}),
    "fs:experiment_winners": ("running experiments where one variation has at least a 95% chance to be best",
                              _experiment_winners, {"threshold": 0.95}),
}


async def resolve(token: str, tool: str, args: dict | None) -> dict:
    """{tool, args} validated: the tool exists, is read-only, and the arguments fit its schema."""
    if tool in DERIVED:                       # computed from Flagsmith reads only
        defaults = DERIVED[tool][2]
        return {"tool": tool, "args": {k: type(v)((args or {}).get(k, v)) for k, v in defaults.items()}}
    t = next((x for x in await fs.catalog(token) if x["name"] == tool), None)
    if not t:
        raise NotARead(f"Flagsmith has no tool called {tool}")
    if t["kind"] != "read":
        raise NotARead(f"{tool} changes Flagsmith; watches and summaries only read")
    clean = tools_agent.clean_args(args or {}, t["schema"] if isinstance(t["schema"], dict) else {})
    missing = [r for r in (t["schema"].get("required") or []) if r not in clean] if isinstance(t["schema"], dict) else []
    if missing:
        raise NotARead(f"{tool} needs {', '.join(missing)}")
    return {"tool": tool, "args": clean}


async def run(token: str, call: dict):
    if call["tool"] in DERIVED:
        return await DERIVED[call["tool"]][1](token, call["args"])
    return await _run_tool(token, call)


async def _run_tool(token: str, call: dict):
    """One read. Experiment results are computed on demand, so ask Flagsmith to refresh them first (at most every 5 min)."""
    if call["tool"] in ("get_experiment_results", "get_experiment_exposures"):
        from . import experiments
        env = next((n for n, e in fs.ENVS.items() if e["key"] == call["args"].get("environment_api_key")), None)
        if env:
            what = "results" if call["tool"].endswith("results") else "exposures"
            try:
                await experiments._rest(token, "POST", f"/environments/{fs.ENVS[env]['key']}/experiments/"
                                                       f"{call['args'].get('experiment_id')}/{what}/refresh/", env, write=False)
            except fs.FlagsmithError:
                pass                      # refreshed recently: read what's there
    return await fs.mcp_call(token, call["tool"], call["args"])


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()[:16]


VOLATILE = {"updated_at", "last_modified", "computed_at", "refreshed_at", "created_at", "as_of", "timestamp"}


def stable(value):
    """The value without fields that change on every read (timestamps), so 'changed' means something changed."""
    if isinstance(value, dict):
        return {k: stable(v) for k, v in value.items() if k not in VOLATILE}
    if isinstance(value, list):
        return [stable(v) for v in value]
    return value


def diff(old, new, path: str = "", out: list | None = None, limit: int = 8) -> list[str]:
    """What changed, as short lines: `results[2].name: "a" → "b"`, `+ results[3]`, `- rules[0]`."""
    out = [] if out is None else out
    if len(out) >= limit:
        return out
    if isinstance(old, dict) and isinstance(new, dict):
        for k in sorted(set(old) | set(new)):
            p = f"{path}.{k}" if path else k
            if k not in old:
                out.append(f"+ {p}: {_short(new[k])}")
            elif k not in new:
                out.append(f"- {p}")
            else:
                diff(old[k], new[k], p, out, limit)
    elif isinstance(old, list) and isinstance(new, list):
        ids = lambda xs: {x.get("id", x.get("name")): x for x in xs if isinstance(x, dict) and ("id" in x or "name" in x)}
        o, n = ids(old), ids(new)
        if o and n and len(o) == len(old) and len(n) == len(new):          # match list items by id/name, not position
            for k in n.keys() - o.keys():
                out.append(f"+ {path}[{_label(n[k])}]")
            for k in o.keys() - n.keys():
                out.append(f"- {path}[{_label(o[k])}]")
            for k in o.keys() & n.keys():
                diff(o[k], n[k], f"{path}[{_label(n[k])}]", out, limit)
        else:
            for i in range(max(len(old), len(new))):
                if i >= len(old):
                    out.append(f"+ {path}[{i}]: {_short(new[i])}")
                elif i >= len(new):
                    out.append(f"- {path}[{i}]")
                else:
                    diff(old[i], new[i], f"{path}[{i}]", out, limit)
    elif old != new:
        out.append(f"{path}: {_short(old)} → {_short(new)}")
    return out[:limit]


def _label(x: dict) -> str:
    return str(x.get("name") or x.get("id"))


def _short(v) -> str:
    s = json.dumps(v, default=str)
    return s if len(s) <= 60 else s[:57] + "…"


async def judge(condition: str, old, new, changes: list[str]) -> tuple[bool, str]:
    """Does this change match what the person asked to hear about? The model decides; a plain diff is the fallback."""
    if not condition.strip():
        return True, "; ".join(changes)
    r = await llm.json(
        "You watch Flagsmith data for a person. Given what they asked to be told about, the previous and current data and "
        "what changed, decide whether to notify them. Only notify if the change matches their request. The message is one "
        "or two plain sentences with the facts (names, numbers), no speculation.",
        json.dumps({"tell_me_when": condition, "changed": changes, "before": _trim(old), "now": _trim(new)}, default=str),
        {"type": "object", "properties": {"notify": {"type": "boolean"}, "message": {"type": "string"}}, "required": ["notify", "message"]})
    if not r:
        return True, "; ".join(changes)      # model unavailable: say what changed rather than stay silent
    return bool(r.get("notify")), r.get("message") or "; ".join(changes)


async def summarize(ask: str, results: list[tuple[dict, object]]) -> str:
    """Plain-words summary of some reads, for a scheduled report."""
    data = [{"tool": c["tool"], "args": c["args"], "result": _trim(v)} for c, v in results]
    r = await llm.json(
        "Summarise Flagsmith data for a person, answering what they asked for. Use only the data given; quote names and "
        "numbers; say plainly when there's no data yet. At most 8 short lines.",
        json.dumps({"they_asked_for": ask, "data": data}, default=str),
        {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]})
    if r and r.get("summary"):
        return r["summary"]
    return "\n".join(f"{c['tool']}: {tools_agent.pretty(v, 600)}" for c, v in results)


def _trim(v, limit: int = 4000):
    s = json.dumps(v, default=str)
    return v if len(s) <= limit else s[:limit] + "…"
