"""Schema-generated cards, against the real schemas of every Flagsmith write tool (tests/fixtures/flagsmith_mcp_tools.json,
saved from Flagsmith's MCP server). No network: flags and segments are fakes.

    .venv/bin/python tests/test_schema_cards.py
"""
import asyncio
import base64
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ["ASSISTANT_DB"] = str(Path(tempfile.mkdtemp()) / "unit.db")
os.environ["AGENT_VAULT_KEY"] = base64.b64encode(b"k" * 32).decode()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from assistant import flagsmith as fs, schema_cards  # noqa: E402

fails = 0


def check(cond, msg):
    global fails
    print(("PASS " if cond else "FAIL ") + msg)
    fails += 0 if cond else 1


CAT = json.load(open(Path(__file__).parent / "fixtures" / "flagsmith_mcp_tools.json"))
WRITES = [t for t in CAT if t["kind"] != "read"]
ENVS = {"Development": {"id": 1, "key": "devkey"}, "Production": {"id": 2, "key": "prodkey"}}
WS = {"org": 2, "project": 2, "project_name": "shipyard", "envs": ENVS}


async def flags(token, env, archived=False):
    return [{"name": "new_checkout", "id": 3}, {"name": "dark_mode", "id": 1}]


async def segments(token):
    return [{"name": "beta testers", "id": 7}, {"name": "staff", "id": 8}]


fs.flags, fs.segments = flags, segments
tool = lambda n: next(t for t in CAT if t["name"] == n)


def prep(name, args, words):
    try:
        with fs.workspace(WS):
            return asyncio.run(schema_cards.prepare("t", tool(name), args, words))
    except schema_cards.NeedsInfo as q:
        return q


# ---- every write tool: never crashes; with nothing given, asks one question (never invents) ----
crashed = []
for t in WRITES:
    try:
        with fs.workspace(WS):
            asyncio.run(schema_cards.prepare("t", t, {}, "do it"))
    except schema_cards.NeedsInfo:
        pass
    except Exception as e:
        crashed.append(f"{t['name']}: {type(e).__name__} {e}")
check(not crashed, f"all {len(WRITES)} Flagsmith write tools are handled from their schema {crashed[:2]}")

# ---- what it fills, converts and asks ----
r = prep("create_metric", {"name": "test", "aggregation": "occurrence", "direction": "up", "definition": {"version": 1, "event": "purchase"}},
         "create a metric called test in development")
check(isinstance(r, dict) and r["args"]["environment_api_key"] == "devkey" and "environment: Development" in r["lines"],
      f"metric: the environment comes from the person's words, converted to its key ({getattr(r, 'args', r)})")
r = prep("create_metric", {"name": "test", "aggregation": "average", "definition": {"version": 1, "event": "x"}}, "metric test in dev")
check(isinstance(r, schema_cards.NeedsInfo) and "mean" in r.options and r.field == "aggregation",
      "metric: a value outside the schema's allowed list → asks, offering the allowed values")
r = prep("create_metric", {"name": "made_up", "definition": {"version": 1, "event": "x"}}, "create a metric in development")
check(isinstance(r, schema_cards.NeedsInfo) and r.field == "name", "a name the person never said isn't used: it asks")
r = prep("create_metric", {"name": "test"}, "create a metric called test")
check(isinstance(r, schema_cards.NeedsInfo) and r.field == "environment_api_key" and "Development" in r.options,
      "a missing environment → asks, with this project's environments")
r = prep("create_feature_multivariate_option", {"feature": "new_checkout", "string_value": "two_step", "type": "unicode"},
         "add a variation two_step to new_checkout")
check(isinstance(r, dict) and r["args"]["feature"] == 3 and r["args"]["feature_pk"] == 3 and r["args"]["project_pk"] in (2, "2")
      and "flag: new_checkout" in r["lines"], f"variation: flag name → id, project filled from the workspace ({getattr(r, 'args', r)})")
r = prep("create_feature_multivariate_option", {"string_value": "x"}, "add a variation x")
check(isinstance(r, schema_cards.NeedsInfo) and "new_checkout" in r.options, "a missing flag → asks which, listing the flags")
r = prep("create_metric", {"name": "test", "id": 99, "created_at": "2020", "definition": {"version": 1, "event": "e"}},
         "create a metric called test in development")
check(isinstance(r, dict) and "id" not in r["args"] and "created_at" not in r["args"], "fields Flagsmith sets itself are dropped")

# ---- the answer to a question fills that one field ----
q = prep("create_metric", {"name": "test", "definition": {"version": 1, "event": "e"}}, "create a metric called test")
schema_cards.remember("u", tool("create_metric"), {"name": "test", "definition": {"version": 1, "event": "e"}},
                      "create a metric called test", q.field)
p = asyncio.run(schema_cards.answer("u", "t", "Development"))
r = prep("create_metric", p["args"], p["words"]) if p else None
check(isinstance(r, dict) and r["args"]["environment_api_key"] == "devkey", "answering 'Development' completes the same call")
schema_cards.remember("u", tool("create_metric"), {}, "x", "name")
check(asyncio.run(schema_cards.answer("u", "t", "tell me which flags are on in prod")) is None and "u" not in schema_cards.PENDING,
      "a new request isn't taken as the answer")

print(f"\n{'ALL PASSED' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
