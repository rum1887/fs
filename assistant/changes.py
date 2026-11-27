"""A proposed flag change: validate it, check who may make it, describe its impact, execute it via MCP.

Change spec: {"env": "Production", "flag": "dark_mode", "action": "turn_on"|"turn_off"|"set_value"|"remove_override",
              "value": str|None, "segment": str|None}
"""
from __future__ import annotations

import json
import re
import time
from collections import Counter
from pathlib import Path

import httpx

from . import flagsmith as fs

ROOT = Path(__file__).resolve().parent.parent
ACTIONS = {"turn_on", "turn_off", "set_value", "remove_override", "archive", "unarchive", "create", "delete", "set_split"}
PROJECT_ACTIONS = {"archive", "unarchive", "create", "delete"}
NAME_OK = re.compile(r"^[a-z][a-z0-9_]{1,59}$")
# environment words -> this project's environments: flagsmith.env_alias()


class InvalidChange(Exception):
    pass


def _s(v):
    """Small models sometimes send {'type': 'x'} or ['x'] where a string belongs."""
    if isinstance(v, dict):
        v = v.get("value") or v.get("type") or v.get("name") or next(iter(v.values()), None)
    if isinstance(v, list):
        v = v[0] if v else None
    return None if v in (None, "", "null", "None") else str(v).strip()


async def normalize(token: str, raw: dict) -> dict:
    action = (_s(raw.get("action")) or "").lower().replace(" ", "_").replace("-", "_")
    if action == "create":
        flag = re.sub(r"[^a-z0-9_]+", "_", (_s(raw.get("flag")) or "").lower()).strip("_")
        if not NAME_OK.match(flag):
            raise InvalidChange("Flag names use lowercase letters, numbers and underscores, like summer_sale_banner.")
        existing = [f["name"] for f in await fs.flags(token, fs.prod())] + [f["name"] for f in await fs.flags(token, fs.prod(), archived=True)]
        if flag in existing:
            raise InvalidChange(f"There's already a flag called {flag}.")
        return {"env": "Project", "flag": flag, "action": "create", "value": _s(raw.get("value")), "segment": None,
                "description": _s(raw.get("description")) or ""}
    if action in PROJECT_ACTIONS:
        names = [f["name"] for f in await fs.flags(token, fs.prod(), archived=(action == "unarchive"))] + (
            [f["name"] for f in await fs.flags(token, fs.prod(), archived=True)] if action == "delete" else [])
        flag = (_s(raw.get("flag")) or "").lower().replace(" ", "_")
        if flag not in names:
            raise InvalidChange(f"There's no {'archived ' if action == 'unarchive' else ''}flag '{flag}'.")
        return {"env": "Project", "flag": flag, "action": action, "value": None, "segment": None}
    env = fs.env_alias(_s(raw.get("environment") or raw.get("env")))
    if not env:
        raise InvalidChange(f"Which environment: {', '.join(fs.ENVS)}?")
    action = {"enable": "turn_on", "on": "turn_on", "disable": "turn_off", "off": "turn_off", "set": "set_value",
              "update": "set_value", "remove": "remove_override", "clear_override": "remove_override"}.get(action, action)
    if action == "set_value" and (_s(raw.get("value")) or "").lower() in ("on", "true", "enabled", "yes", "off", "false", "disabled", "no"):
        action = "turn_on" if _s(raw.get("value")).lower() in ("on", "true", "enabled", "yes") else "turn_off"   # "set it to on"
        raw = {**raw, "value": None}
    if action == "set_split":   # multivariate: show one variation to N% of users (Flagsmith's own percentage split)
        flag = (_s(raw.get("flag")) or "").lower().replace(" ", "_")
        sp = await fs.split(token, env, flag)
        if not sp["options"]:
            raise InvalidChange(f"{flag} has no variations. It's a plain flag, so use a segment like “10% of users” instead.")
        want = (_s(raw.get("value")) or "").lower()
        opt = next((o for o in sp["options"].values() if (o.get("string_value") or "").lower() == want), None)
        if not opt:
            if len(sp["options"]) != 1:
                raise InvalidChange(f"Which variation? {', '.join(o['string_value'] for o in sp['options'].values())}.")
            opt = next(iter(sp["options"].values()))
        pct = float(_s(raw.get("percent")) or -1)
        if not 0 <= pct <= 100:
            raise InvalidChange("What percentage of users (0 to 100)?")
        return {"env": env, "flag": flag, "action": "set_split", "value": opt["string_value"], "percent": pct, "segment": None}
    if action not in ACTIONS:
        raise InvalidChange(f"Unknown action '{action}'. I can turn a flag on or off, set its value, or remove an override.")
    names = {f["name"]: f for f in await fs.flags(token, env)}
    flag = (_s(raw.get("flag")) or "").lower().replace(" ", "_").replace("-", "_")
    if flag not in names:
        guess = [n for n in names if flag and (flag in n or n in flag)]
        if len(guess) == 1:
            flag = guess[0]
        else:
            raise InvalidChange(f"There's no flag '{flag}'. Flags here: {', '.join(names)}.")
    seg = _s(raw.get("segment"))
    if seg:
        segs = {s["name"].lower(): s["name"] for s in await fs.segments(token)}
        key = seg.lower().strip()
        match = segs.get(key) or next((v for k, v in segs.items() if key in k or k in key or key.rstrip("s") in k), None)
        if not match:
            raise InvalidChange(f"There's no segment '{seg}'. Segments: {', '.join(segs.values())}.")
        seg = match
    value = _s(raw.get("value"))
    if action == "set_value" and value is None:
        raise InvalidChange("What value should it be set to?")
    if action == "remove_override" and not seg:
        raise InvalidChange("Which segment's override should be removed?")
    return {"env": env, "flag": flag, "action": action, "value": value, "segment": seg}


def summary(c: dict) -> str:
    if c["action"] == "create":
        return f"new flag {c['flag']}: create it, off in every environment, tagged temporary" + (f", value “{c['value']}”" if c.get("value") else "")
    if c["action"] == "set_split":
        return f"{c['flag']}: show “{c['value']}” to {c['percent']:g}% of users in {c['env']} (the rest keep the default)"
    if c["action"] == "delete":
        return f"{c['flag']}: delete permanently (every environment; can't be undone)"
    if c["action"] == "archive":
        return f"{c['flag']}: archive (hidden in every environment, reversible)"
    if c["action"] == "unarchive":
        return f"{c['flag']}: restore from the archive"
    who = f"for {c['segment']}" if c["segment"] else "for everyone"
    what = {"turn_on": "turn on", "turn_off": "turn off", "set_value": f"set to “{c['value']}”",
            "remove_override": "remove the override"}[c["action"]]
    return f"{c['flag']}: {what} {who} in {c['env']}"


def required_permission(c: dict) -> str:
    if c.get("action") == "delete":
        return "DELETE_FEATURE"
    if c.get("action") in PROJECT_ACTIONS:
        return "CREATE_FEATURE"   # what Flagsmith checks for editing a feature (incl. archiving)
    return "MANAGE_SEGMENT_OVERRIDES" if c.get("segment") else "UPDATE_FEATURE_STATE"


def allowed(perms: dict, c: dict) -> bool:
    p = perms.get("project" if c["env"] == "Project" else c["env"], {})
    return bool(p.get("admin")) or required_permission(c) in p.get("permissions", [])


# ---------------- impact ----------------

async def _reach(token: str, env: str, flag_id: int | None, share: float | None = None, trait_segment: bool = False) -> str:
    """Reach, from Flagsmith only: identities in the environment and how often apps read the flag (analytics)."""
    ids = await fs.identity_count(token, env)
    reads = await fs.reads(token, flag_id, env) if flag_id else None
    who = ("unknown number of" if ids is None else
           f"~{round(ids * share)} of {ids}" if share is not None else
           f"a subset of {ids}" if trait_segment else f"all {ids}")
    return f"{who} identities in {env}" + (f" · flag read {reads} times in 7 days" if reads is not None else "") + " (Flagsmith)"


async def impact(token: str, c: dict, notes: list[str]) -> dict:
    if c["action"] == "set_split":
        sp = await fs.split(token, c["env"], c["flag"])
        now_pct = next((v["percent"] for v in sp["values"] if v["value"] == c["value"]), 0)
        return {"audience": f"{c['percent']:g}% of users in {c['env']}, picked by Flagsmith (each user always gets the same variation)",
                "now": f"{now_pct:g}% see {c['value']}", "after": f"{c['percent']:g}% see {c['value']}",
                "reach": await _reach(token, c["env"], sp["feature"]["id"], c["percent"] / 100),
                "journey": None, "existing_overrides": [], "notes": [],
                "source": "Flagsmith (multivariate split, identities, analytics)"}
    if c["action"] == "create":
        return {"audience": "nobody yet: it starts off in every environment", "now": "doesn't exist", "after": "exists, off",
                "reach": "none until someone turns it on and an app reads it", "journey": None, "existing_overrides": [],
                "notes": [c["description"]] if c.get("description") else [], "source": "Flagsmith (project)"}
    if c["action"] in PROJECT_ACTIONS:
        fid = next((f["id"] for f in await fs.flags(token, fs.prod()) + await fs.flags(token, fs.prod(), archived=True) if f["name"] == c["flag"]), None)
        reads = {}
        for e in fs.ENVS:
            reads[e] = (await fs.reads(token, fid, e) if fid else None) or 0
        return {"audience": "every environment (the flag stops being served)", "now": "active", "after":
                {"archive": "archived", "delete": "deleted for good"}.get(c["action"], "active"),
                "reach": " · ".join(f"{e}: read {n} times in 7 days" for e, n in reads.items()) + " (Flagsmith analytics)",
                "journey": None, "existing_overrides": [], "notes": [n for n in notes if c["flag"] in n][:3],
                "source": "Flagsmith (lifecycle, analytics)"}
    f = await fs.flag(token, c["env"], c["flag"])
    seg_desc, share = None, None
    if c["segment"]:
        seg = next((s for s in await fs.segments(token) if s["name"] == c["segment"]), None)
        seg_desc = fs.describe_segment(seg) if seg else None
        if seg_desc and "% of users" in seg_desc:
            share = float(seg_desc.split("%")[0].split()[-1]) / 100
    reach = await _reach(token, c["env"], f["id"], share, trait_segment=bool(c["segment"]) and share is None)
    journey = f["description"].split("Journey:")[-1].strip().rstrip(".") if "Journey:" in f["description"] else None
    now = ("on" if f["enabled"] else "off") + (f" · value “{f['value']}”" if f["value"] not in (None, "") else "")
    after = {"turn_on": "on", "turn_off": "off", "set_value": f"value “{c['value']}”",
             "remove_override": "back to the default"}[c["action"]]
    related = [n for n in notes if c["flag"] in n or (journey and journey.split()[0].lower() in n.lower())][:3]
    return {
        "audience": f"{c['segment']} ({seg_desc})" if c["segment"] else f"everyone in {c['env']}",
        "reach": reach,
        "journey": journey, "now": now, "after": after,
        "existing_overrides": [o["segment"] for o in f.get("segment_overrides", [])],
        "notes": related, "source": "Flagsmith (flag, segment rules, identities, analytics)",
    }


# ---------------- execute (MCP, with the token of whoever is applying it) ----------------

async def execute(token: str, c: dict) -> str:
    if c["action"] == "create":
        labels = {v: k for k, v in (await fs.tag_labels(token)).items()}
        uid = await fs.my_user_id(token)
        args = {"project_pk": fs.PID, "name": c["flag"], "type": "STANDARD", "default_enabled": False,
                "initial_value": c.get("value"), "description": c.get("description") or None,
                "tags": [labels["temporary"]] if "temporary" in labels else []}     # new flags are temporary until someone says otherwise
        if uid:
            args["owners"] = [uid]
        await fs.mcp_call(token, "create_feature", args)
        return f"{summary(c)}: done"
    if c["action"] == "set_split":
        sp = await fs.split(token, c["env"], c["flag"])
        f = sp["feature"]
        vals = [{"id": v["id"], "multivariate_feature_option": v["option"],
                 "percentage_allocation": c["percent"] if v["value"] == c["value"] else v["percent"]} for v in sp["values"]]
        await fs.mcp_call(token, "update_feature_state", {"id__path": f["state_id"], "environment": fs.ENVS[c["env"]]["id"], "feature": f["id"],
                                                          "enabled": True, "feature_state_value": {"type": "unicode", "string_value": f["value"]},
                                                          "multivariate_feature_state_values": vals})
        return f"{summary(c)}: done"
    if c["action"] == "delete":
        # Flagsmith's MCP server has no delete-feature tool, so this one call uses the REST API, with the same person's token
        from . import gateway, obo
        obo.check(token, "rest:delete_feature", {})
        f = next(x for x in await fs.flags(token, fs.prod()) + await fs.flags(token, fs.prod(), archived=True) if x["name"] == c["flag"])
        async with httpx.AsyncClient(timeout=15) as cl:
            r = await cl.delete(f"{fs.API}/projects/{fs.PID}/features/{f['id']}/", headers={"Authorization": f"Token {token}"})
        gateway.log(gateway.CURRENT.get(), "REST delete feature", {"feature": c["flag"]}, ok=r.status_code in (200, 204))
        if r.status_code not in (200, 204):
            raise fs.FlagsmithError(f"Flagsmith refused to delete {c['flag']} ({r.status_code}): you need the Delete feature permission", r.status_code)
        return f"{summary(c)}: done"
    if c["action"] in PROJECT_ACTIONS:
        f = next(x for x in await fs.flags(token, fs.prod(), archived=(c["action"] == "unarchive")) if x["name"] == c["flag"])
        await fs.mcp_call(token, "update_feature", {"id__path": f["id"], "project_pk": fs.PID, "name": f["name"],
                                                    "is_archived": c["action"] == "archive"})
        return f"{summary(c)}: done"
    env = fs.ENVS[c["env"]]
    f = await fs.flag(token, c["env"], c["flag"])
    current_val = f["value"]
    fsv = {"type": "unicode", "string_value": c["value"] if c["action"] == "set_value" else current_val}
    if not c["segment"]:
        enabled = {"turn_on": True, "turn_off": False}.get(c["action"], f["enabled"])
        await fs.mcp_call(token, "update_feature_state", {"id__path": f["state_id"], "environment": env["id"],
                                                          "feature": f["id"], "enabled": enabled, "feature_state_value": fsv})
        return f"{summary(c)}: done"
    seg = next(s for s in await fs.segments(token) if s["name"] == c["segment"])
    existing = next((o for o in f["segment_overrides"] if o["segment_id"] == seg["id"]), None)
    if existing:
        await fs.mcp_call(token, "delete_feature_segment", {"id": existing["feature_segment"]})
    if c["action"] == "remove_override":
        return f"{summary(c)}: done" if existing else f"{summary(c)}: there was no override"
    enabled = c["action"] != "turn_off"
    await fs.mcp_call(token, "create_segment_override", {"environment_api_key": env["key"], "feature_pk": f["id"],
                                                         "enabled": enabled, "feature_state_value": fsv,
                                                         "feature_segment": {"segment": seg["id"]}})
    return f"{summary(c)}: done"
