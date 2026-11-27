"""Flagsmith Experimentation (beta), run by the agent.

Plain words -> a plan -> a card -> (after a person's yes) Flagsmith calls. Everything is read from and written to Flagsmith:
MCP tools where they exist (metrics, experiments, variations, results), REST only for the three things the MCP server
doesn't offer (warehouse connection, start, refreshing results). Every call runs under the person's own token and an
on-behalf-of grant.

What Flagsmith requires (from its experimentation code and docs):
  - a multivariate flag; every variation needs a `key` (no key -> no exposures recorded); `control` is the flag's own value
  - one active experiment per flag; managing experiments needs environment admin
  - the environment needs exactly one warehouse connection. Self-hosted can use Flagsmith's own database
    (warehouse_type "postgres", config {"source": "flagsmith_database"}): fine for evaluation, not for production volume
  - results appear once each variation has >= 50 identities (and >= 5 conversions for occurrence metrics)
"""
from __future__ import annotations

import re

import httpx

from . import flagsmith as fs, gateway, obo, store

AGGREGATIONS = ["occurrence", "count", "sum", "mean"]
DIRECTIONS = {"increase": "up", "decrease": "down"}
FLAGSMITH_DB = {"source": "flagsmith_database"}
MIN_IDENTITIES, MIN_CONVERSIONS = 50, 5




class NeedsInfo(Exception):
    """Something the person has to tell us. .options: choices to offer."""

    def __init__(self, question: str, options: list[str] | None = None):
        super().__init__(question)
        self.options = options or []


# ---------------- Flagsmith calls ----------------

async def _rest(token: str, method: str, path: str, env: str, body: dict | None = None, write: bool = True):
    """The few experiment endpoints the MCP server doesn't have, with the same person's token and grant."""
    obo.check(token, "rest:experiment" if write else "rest:read_experiment", {"environment": fs.ENVS[env]["id"]})
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.request(method, f"{fs.API}{path}", json=body, headers={"Authorization": f"Token {token}"})
    gateway.log(gateway.CURRENT.get(), f"REST {method} {re.sub(r'environments/[^/]+', 'environments/<env>', path)}", body or {},
                ok=r.status_code < 300)
    if r.status_code >= 300:
        detail = r.text[:300]
        raise fs.FlagsmithError(f"Flagsmith said {r.status_code}: {detail}", r.status_code)
    return r.json() if r.content else {}


def _key(env: str) -> str:
    return fs.ENVS[env]["key"]


async def warehouse(token: str, env: str) -> dict | None:
    res = await _rest(token, "GET", f"/environments/{_key(env)}/warehouse-connections/", env, write=False)
    rows = res if isinstance(res, list) else res.get("results", [])
    return rows[0] if rows else None


async def metrics(token: str, env: str) -> list[dict]:
    res = await fs.mcp_call(token, "list_metrics", {"environment_api_key": _key(env), "page_size": 100})
    return res.get("results", []) if isinstance(res, dict) else []


async def experiments(token: str, env: str) -> list[dict]:
    res = await fs.mcp_call(token, "list_experiments", {"environment_api_key": _key(env), "page_size": 100})
    return res.get("results", []) if isinstance(res, dict) else []


async def _feature(token: str, name: str) -> dict | None:
    async with httpx.AsyncClient(timeout=15) as c:
        obo.check(token, "rest:read_feature", {})
        r = await c.get(f"{fs.API}/projects/{fs.PID}/features/", params={"search": name}, headers={"Authorization": f"Token {token}"})
    return next((f for f in r.json().get("results", []) if f["name"] == name), None) if r.status_code == 200 else None


# ---------------- understanding the request ----------------

def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def _in_words(thing: str, words: str) -> bool:
    """Did the person actually say this (not the model filling it in)? All its meaningful parts appear in their words."""
    parts = [p for p in re.split(r"[_\s]+", thing.lower()) if len(p) > 2]
    low = words.lower().replace("_", " ")
    return bool(parts) and all(p in low or p.rstrip("s") in low for p in parts)


async def plan(token: str, perms: dict, words: str, flag: str | None, env: str | None, metric: str | None,
               hypothesis: str | None = None, variant_percent: float | None = None, aggregation: str | None = None,
               direction: str | None = None) -> dict:
    """Check everything against Flagsmith and return the plan. Raises NeedsInfo for anything the person must decide."""
    # which flag: must be multivariate
    all_flags = await fs.flags(token, fs.prod())
    names = [f["name"] for f in all_flags]
    mv = [f["name"] for f in all_flags if f.get("variations")]
    if not flag or flag not in names or not _in_words(flag, words):
        said = [n for n in names if _in_words(n, words)]
        if len(said) == 1:
            flag = said[0]
        else:
            raise NeedsInfo("Which flag should the experiment test? It needs a flag with variations"
                            + (f": {', '.join(mv)}." if mv else ", and none of yours has any yet."), mv)
    if flag not in mv:
        raise NeedsInfo(f"{flag} has no variations, and Flagsmith experiments need a multivariate flag. "
                        + (f"Ones that qualify: {', '.join(mv)}. Or add a variation to {flag} first." if mv else
                           f"Add a variation to {flag} first (e.g. “add a variation one_page to {flag}”)."), mv)
    # which environment: the person must say it
    said_env = fs.env_from_text(words)
    env = said_env or (env if env in fs.ENVS and _in_words(env, words) else None)
    admin_envs = [e for e in fs.ENVS if (perms.get(e) or {}).get("admin")]
    if not env:
        raise NeedsInfo("Which environment should it run in? "
                        + (f"You can run experiments in {', '.join(admin_envs)} (it needs environment admin)." if admin_envs
                           else "Running one needs environment admin, which you don't have anywhere yet."), list(fs.ENVS))
    # the metric that decides the winner: never invented
    can_see = bool((perms.get(env) or {}).get("admin"))      # experiment data is admin-only in Flagsmith
    existing = await metrics(token, env) if can_see else []
    if not metric or not _in_words(metric, words):
        names_m = [m["name"] for m in existing]
        raise NeedsInfo("What should decide the winner? "
                        + (f"Metrics already in {env}: {', '.join(names_m)}. Or name the event your app sends, " if names_m else
                           f"There are no metrics in {env} yet: name the event your app sends when it succeeds, ")
                        + "and whether higher or lower is better.",
                        names_m)
    m = next((x for x in existing if _slug(x["name"]) == _slug(metric) or _slug((x.get("definition") or {}).get("event", "")) == _slug(metric)), None)
    new_metric = None if m else {"name": metric.strip(), "event": _slug(metric), "aggregation": aggregation if aggregation in AGGREGATIONS else "occurrence",
                                 "direction": DIRECTIONS.get(direction or "increase", "up")}
    # one active experiment per flag
    feature = await _feature(token, flag)
    if not feature:
        raise NeedsInfo(f"I couldn't read {flag} from Flagsmith; try again in a moment.")
    if can_see and any(_feature_id(e) == feature["id"] and e.get("status") in ("created", "running", "paused") for e in await experiments(token, env)):
        raise NeedsInfo(f"{flag} already has an experiment in {env}, and Flagsmith allows one at a time. "
                        "Ask me how it's doing, or end it first.")
    options = feature.get("multivariate_options") or []
    variants = [{"option": o["id"], "value": o.get("string_value") if o.get("string_value") is not None else o.get("integer_value", o.get("boolean_value")),
                 "key": o.get("key") or _slug(str(o.get("string_value") or f"variant_{o['id']}"))[:50], "needs_key": not o.get("key")}
                for o in options]
    share = variant_percent if variant_percent and 0 < variant_percent < 100 and len(variants) == 1 else round(100 / (len(variants) + 1), 2)
    for v in variants:
        v["percent"] = share
    wh = await warehouse(token, env) if can_see else None
    control = feature.get("initial_value")
    spec = {"kind": "experiment", "env": env, "flag": flag, "action": "experiment", "segment": None, "value": None,
            "experiment": {"name": f"{flag} test", "feature": feature["id"], "control": control,
                           "hypothesis": hypothesis or f"{' / '.join(str(v['value']) for v in variants)} improves {metric.strip()} over {control}",
                           "variants": variants, "rollout": 100, "metric": ({"id": m["id"], "name": m["name"]} if m else new_metric),
                           "connect_warehouse": wh is None, "warehouse": (wh or {}).get("name")}}
    return spec


async def plan_metric(token: str, perms: dict, words: str, name: str | None, env: str | None, event: str | None,
                      aggregation: str | None = None, direction: str | None = None) -> dict:
    """A metric for experiments: what event counts, in which environment. Asks for anything the person didn't say."""
    if not name or not _in_words(name, words):
        m = re.search(r"\b(?:called|named)\s+[\"“']?([\w-]+)", words)
        name = m.group(1) if m else None
    if not name:
        raise NeedsInfo("What should the metric be called? For example “checkout completed”.")
    said_env = fs.env_from_text(words)
    env = said_env or (env if env in fs.ENVS and _in_words(env, words) else None)
    admin_envs = [e for e in fs.ENVS if (perms.get(e) or {}).get("admin")]
    if not env:
        raise NeedsInfo(f"Which environment is the metric “{name}” for? Metrics belong to one environment"
                        + (f"; you can create them in {', '.join(admin_envs)} (it needs environment admin)." if admin_envs else "."),
                        list(fs.ENVS))
    if not event or not _in_words(event, words):
        m = re.search(r"\bevent\s+(?:called\s+|named\s+)?[\"“']?([\w.-]+)", words)
        event = m.group(1) if m else None
    if not event:
        raise NeedsInfo(f"Which event does your app send that “{name}” should count? It's the name passed to "
                        "track_event / trackEvent, and it has to match exactly.", [_slug(name)])
    if (perms.get(env) or {}).get("admin"):
        if any(_slug(x["name"]) == _slug(name) for x in await metrics(token, env)):
            raise NeedsInfo(f"There's already a metric called “{name}” in {env}. Use it in an experiment, or pick another name.")
    low = words.lower()
    agg = aggregation if aggregation in AGGREGATIONS else next((a for a in ("sum", "mean", "count") if re.search(rf"\b{a}\b|\b{a}s\b", low)), "occurrence")
    up = not re.search(r"\blower is better\b|\bdecrease\b|\breduce\b|\bfewer\b", low) if not direction else direction != "decrease"
    return {"kind": "metric", "env": env, "flag": None, "action": "metric", "segment": None, "value": None,
            "metric": {"name": name.strip(), "event": _slug(event) if " " in event else event, "aggregation": agg,
                       "direction": "up" if up else "down"}}


def _feature_id(e: dict):
    f = e.get("feature")
    return f.get("id") if isinstance(f, dict) else f


def steps(spec: dict) -> list[str]:
    if spec.get("kind") == "metric":
        m = spec["metric"]
        how = {"occurrence": "users who sent it at least once", "count": "how many times it was sent", "sum": "the total of its values",
               "mean": "the average of its values"}[m["aggregation"]]
        return [f"create the metric “{m['name']}” in {spec['env']}: counts {how} of the event “{m['event']}”, "
                f"{'higher' if m['direction'] == 'up' else 'lower'} is better"]
    x = spec["experiment"]
    out = []
    if x["connect_warehouse"]:
        out.append(f"connect {spec['env']} to Flagsmith's own database to store events (fine for trying it, not for production volume)")
    for v in x["variants"]:
        if v["needs_key"]:
            out.append(f"give the {v['value']} variation the key “{v['key']}” (Flagsmith records no exposures without one)")
    m = x["metric"]
    if "id" in m:
        out.append(f"use the existing metric “{m['name']}”")
    else:
        out.append(f"create the metric “{m['name']}”: {m['aggregation']} of the event “{m['event']}”, "
                   f"{'higher' if m['direction'] == 'up' else 'lower'} is better")
    split = ", ".join([f"{x['control']} (control) {round(100 - sum(v['percent'] for v in x['variants']), 2)}%"]
                      + [f"{v['value']} {v['percent']}%" for v in x["variants"]])
    out.append(f"create the experiment “{x['name']}” on {spec['flag']}: {split}, for {x['rollout']}% of identified users")
    out.append(f"start it (Flagsmith locks {spec['flag']}'s variations in {spec['env']} while it runs)")
    return out


def summary(spec: dict) -> str:
    if spec.get("kind") == "metric":
        return f"metric “{spec['metric']['name']}” in {spec['env']}"
    return f"experiment on {spec['flag']} in {spec['env']}, judged by {spec['experiment']['metric']['name']}"


def impact(spec: dict) -> dict:
    if spec.get("kind") == "metric":
        m = spec["metric"]
        return {"audience": f"experiments in {spec['env']}", "now": "no such metric", "after": f"experiments can be judged by {m['name']}",
                "reach": "nobody: a metric changes no flags", "journey": None, "existing_overrides": [],
                "notes": steps(spec) + [f"Your app must send “{m['event']}” events (Flagsmith SDK, events enabled) for it to measure anything."],
                "source": "Flagsmith Experimentation (beta)"}
    x = spec["experiment"]
    ev = x["metric"].get("event") or x["metric"]["name"]
    return {"audience": f"identified users in {spec['env']}", "now": f"{spec['flag']} serves its normal split",
            "after": "users are split between control and the variations; the flag is locked while it runs",
            "reach": f"{x['rollout']}% of identified users", "journey": None, "existing_overrides": [],
            "notes": steps(spec) + [f"Your app must identify users and send “{ev}” events (Flagsmith SDK, enable_events) "
                                    "for results to appear: at least 50 users per variation."],
            "source": "Flagsmith Experimentation (beta): MCP tools + REST for warehouse/start"}


# ---------------- carrying it out (after a person's yes) ----------------

async def execute(token: str, spec: dict) -> str:
    if spec.get("kind") == "metric":
        m = spec["metric"]
        made = await fs.mcp_call(token, "create_metric", {"environment_api_key": _key(spec["env"]), "name": m["name"], "aggregation": m["aggregation"],
                                                          "direction": m["direction"], "definition": {"version": 1, "event": m["event"]}})
        return f"metric #{made.get('id')} “{m['name']}” created in {spec['env']}"
    env, x = spec["env"], spec["experiment"]
    key = _key(env)
    if x["connect_warehouse"] and not await warehouse(token, env):
        await _rest(token, "POST", f"/environments/{key}/warehouse-connections/", env,
                    {"warehouse_type": "postgres", "config": FLAGSMITH_DB})
    for v in x["variants"]:
        if v["needs_key"]:
            await fs.mcp_call(token, "update_feature_multivariate_option",
                              {"project_pk": fs.PID, "feature_pk": x["feature"], "id__path": v["option"], "id": v["option"],
                               "feature": x["feature"], "type": "unicode", "string_value": str(v["value"]), "key": v["key"]})
    m = x["metric"]
    if "id" not in m:
        same = next((y for y in await metrics(token, env) if (y.get("definition") or {}).get("event") == m["event"] or y["name"] == m["name"]), None)
        if same:
            m = {"id": same["id"], "name": same["name"]}
    if "id" not in m:
        made = await fs.mcp_call(token, "create_metric", {"environment_api_key": key, "name": m["name"], "aggregation": m["aggregation"],
                                                          "direction": m["direction"], "definition": {"version": 1, "event": m["event"]}})
        m = {"id": made["id"], "name": made["name"]}
    exp = await fs.mcp_call(token, "create_experiment", {
        "environment_api_key": key, "feature": x["feature"], "name": x["name"], "hypothesis": x["hypothesis"],
        "metrics": [{"metric": m["id"], "expected_direction": "increase"}],
        "experiment_rollout": {"enabled": True, "rollout_percentage": x["rollout"],
                               "feature_state_value": {"type": "unicode", "value": x["control"]},
                               "multivariate_feature_state_values": [{"multivariate_feature_option": v["option"], "percentage_allocation": v["percent"]}
                                                                     for v in x["variants"]]}})
    await _rest(token, "POST", f"/environments/{key}/experiments/{exp['id']}/start/", env)
    spec["started"] = {"id": exp["id"], "name": x["name"], "env": env}
    return f"experiment #{exp['id']} “{x['name']}” is running in {env}"


def results_reads(env: str, exp_id: int) -> list[dict]:
    """The Flagsmith reads that say how an experiment is doing: what watches and summaries use."""
    a = {"environment_api_key": _key(env), "experiment_id": exp_id}
    return [{"tool": "get_experiment", "args": a}, {"tool": "get_experiment_exposures", "args": a},
            {"tool": "get_experiment_results", "args": a}]


# ---------------- how is it doing ----------------

async def report(token: str, env: str | None = None, flag: str | None = None) -> str:
    """Plain-words status of experiments, straight from Flagsmith's own results."""
    envs = [env] if env in fs.ENVS else list(fs.ENVS)
    lines = []
    for e in envs:
        try:
            exps = await experiments(token, e)
        except fs.FlagsmithError as err:
            if getattr(err, "status", None) == 403 or "403" in str(err):
                lines.append(f"{e}: you can't see experiments here (it needs environment admin).")
                continue
            raise
        exps = [x for x in exps if not flag or flag in str(x.get("feature")) or flag in x.get("name", "")]
        if not exps:
            lines.append(f"{e}: no experiments.")
            continue
        for x in exps:
            lines.append(await _one(token, e, x))
    return "\n".join(lines)


async def _one(token: str, env: str, x: dict) -> str:
    head = f"{x['name']} ({env}, {x.get('status')})"
    if x.get("status") == "created":
        return f"{head}: not started yet."
    key = _key(env)
    try:
        await _rest(token, "POST", f"/environments/{key}/experiments/{x['id']}/results/refresh/", env, write=False)
    except fs.FlagsmithError:
        pass                                     # refreshed in the last 5 minutes, or not ready: read what's there
    exp = await fs.mcp_call(token, "get_experiment_exposures", {"environment_api_key": key, "experiment_id": x["id"]})
    res = await fs.mcp_call(token, "get_experiment_results", {"environment_api_key": key, "experiment_id": x["id"]})
    if not exp and not res:
        return f"{head}: no data yet. Flagsmith hasn't seen any exposures; check the app identifies users and sends events."
    try:
        names = {m["id"]: m["name"] for m in await metrics(token, env)}
    except fs.FlagsmithError:
        names = {}
    return f"{head}: " + _describe(exp, res, names)


def parse_results(res) -> dict:
    """Flagsmith's experiment results (beta) → {as_of, final, srm, metrics: [{metric_id, users, conversions, inference}]}.
    Real shape (Flagsmith 2.x): {"results": {"as_of", "is_final", "payload": {"metrics": [{"metric_id", "variants":
    {key: {"n", "sum", "sum_squares"}}, "inference": {key: {"lift", "ci_low", "ci_high", "chance_to_win"}}}], "srm_p_value"}}}"""
    r = (res or {}).get("results", res) if isinstance(res, dict) else {}
    payload = (r or {}).get("payload") or r or {}
    out = {"as_of": (r or {}).get("as_of"), "final": bool((r or {}).get("is_final")), "srm": payload.get("srm_p_value"), "metrics": []}
    for m in payload.get("metrics") or []:
        variants = m.get("variants") or {}
        if isinstance(variants, list):                        # tolerate a list form
            variants = {(v.get("key") or v.get("variant") or "?"): v for v in variants}
        inf = m.get("inference") or {}
        out["metrics"].append({
            "metric_id": m.get("metric_id"), "name": (m.get("metric") or {}).get("name") if isinstance(m.get("metric"), dict) else m.get("name"),
            "users": {k: v.get("n") for k, v in variants.items()}, "conversions": {k: v.get("sum") for k, v in variants.items()},
            "inference": {k: {"chance": v.get("chance_to_win", v.get("chance_to_be_best")), "lift": v.get("lift"),
                              "ci": (v.get("ci_low"), v.get("ci_high"))} for k, v in inf.items()}})
    return out


def _describe(exp, res, names: dict | None = None) -> str:
    """Flagsmith's numbers in plain words: users per variation, chance to win, lift, and the warnings that matter."""
    r = parse_results(res)
    for m in r["metrics"]:
        m["name"] = m["name"] or (names or {}).get(m["metric_id"])
    parts = []
    for m in r["metrics"]:
        users = m["users"]
        if users:
            parts.append("users " + ", ".join(f"{k} {v}" for k, v in users.items()))
            short = [k for k, v in users.items() if (v or 0) < MIN_IDENTITIES]
            if short:
                parts.append(f"still collecting data (Flagsmith needs {MIN_IDENTITIES} users per variation; {', '.join(short)} below that)")
        for k, inf in m["inference"].items():
            bits = [k]
            if inf["chance"] is not None:
                bits.append(f"{float(inf['chance']):.0%} chance to win")
            if inf["lift"] is not None:
                bits.append(f"lift {float(inf['lift']) * 100:+.1f}% vs control")
            lo, hi = inf["ci"]
            if lo is not None and hi is not None and lo < 0 < hi:
                bits.append("the interval still includes no effect")
            parts.append(f"{m['name'] or 'metric ' + str(m['metric_id'])}: " + ", ".join(bits))
    if r["srm"] is not None and float(r["srm"]) < 0.01:
        parts.append("⚠ traffic isn't splitting as configured (sample ratio mismatch): don't trust the result yet")
    if r["as_of"]:
        parts.append(f"as of {r['as_of'][:16].replace('T', ' ')} UTC" + (" (final)" if r["final"] else ""))
    return "; ".join(parts) or "Flagsmith has no results yet."


def _variant_counts(exp) -> dict:
    if not isinstance(exp, dict):
        return {}
    rows = exp.get("variants") or exp.get("exposures") or exp.get("results") or []
    out = {}
    for r in rows if isinstance(rows, list) else []:
        k = r.get("variant_key") or r.get("key") or r.get("variant") or "?"
        out[str(k)] = r.get("identities") or r.get("count") or r.get("exposures") or 0
    return out


def card(me: str, spec: dict, words: str, perms: dict) -> int:
    from . import people, team
    ok = bool((perms.get(spec["env"]) or {}).get("admin"))
    cands = [] if ok else team.rank_approvers(spec["env"], spec["flag"], me, store.directory(), people.presence(),
                                              store.pending_counts(), perm="ENV_ADMIN")
    cid = store.create_card(me, spec, summary(spec), impact(spec), "self" if ok else "approval", cands, reason=words)
    return cid

