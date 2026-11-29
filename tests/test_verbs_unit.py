"""Unit tests for the verbs (ask / do / watch / schedule), experiments and reads-anything. No model, app or Flagsmith:
Flagsmith calls are replaced with fakes.

    .venv/bin/python tests/test_verbs_unit.py
"""
import asyncio
import base64
import os
import sys
import tempfile
from pathlib import Path

os.environ["ASSISTANT_DB"] = str(Path(tempfile.mkdtemp()) / "unit.db")
os.environ["AGENT_VAULT_KEY"] = base64.b64encode(b"k" * 32).decode()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from assistant import agent, experiments, flagsmith as fs, fs_reads, obo  # noqa: E402

fails = 0


def check(cond, msg):
    global fails
    print(("PASS " if cond else "FAIL ") + msg)
    fails += 0 if cond else 1


def names(mode):
    t = agent.MODE.set(mode)
    try:
        return {x["function"]["name"] for x in agent.tools_now()}
    finally:
        agent.MODE.reset(t)


# ---- each verb gets its own tools ----
WRITES = {"propose_change", "set_up_experiment", "create_segment", "rollout", "find_stale_flags"}
check(not (names("ask") & WRITES) and not ({"watch", "schedule"} & names("ask")), "ask: reads only")
check({"set_up_experiment", "propose_change", "create_segment"} <= names("do") and "watch" not in names("do"), "do: the change tools")
check("watch" in names("watch") and not (names("watch") & WRITES) and "schedule" not in names("watch"), "watch: watch + reads")
check("schedule" in names("schedule") and not (names("schedule") & WRITES), "schedule: schedule + reads")
check(names("") >= names("ask") | names("do") | names("watch") | names("schedule"), "chat: everything")
check({"get_flags", "flagsmith", "search_flagsmith_tools", "experiment_results"} <= names("ask"), "ask has every read")

# ---- grants for experiments ----
check(obo.needed_scope("create_experiment", {}) .startswith(("write:", "tool:")), "obo: creating an experiment is a write")
check(obo.needed_scope("rest:read_experiment", {}) == "read", "obo: refreshing results is a read")
check(obo.needed_scope("update_feature_multivariate_option", {}) == "project:write", "obo: a variation key is a project write")
check(obo.scopes_for({"kind": "experiment", "env": "Development"}) == ["read", "write:Development", "project:write"],
      "obo: an experiment card's scopes")

# ---- reading anything: diffs ignore noise and say what changed ----
a = {"results": [{"id": 1, "name": "beta testers", "rules": [1]}, {"id": 2, "name": "staff"}], "updated_at": "t1"}
b = {"results": [{"id": 1, "name": "beta testers", "rules": [1, 2]}, {"id": 3, "name": "germany"}], "updated_at": "t2"}
check(fs_reads.digest(fs_reads.stable(a)) == fs_reads.digest(fs_reads.stable(a | {"updated_at": "t9"})), "reads: timestamps don't count as a change")
d = fs_reads.diff(fs_reads.stable(a), fs_reads.stable(b))
check(any("germany" in x and x.startswith("+") for x in d) and any("staff" in x and x.startswith("-") for x in d)
      and any("beta testers" in x and "rules" in x for x in d), f"reads: diff matches items by id ({d})")

# ---- experiments: asks for what's missing, never invents it ----
ENVS = {"Development": {"id": 1, "key": "dev"}, "Production": {"id": 2, "key": "prod"}}
FLAGS = [{"name": "new_checkout", "variations": ["one_page"]}, {"name": "dark_mode", "variations": []}]
FEATURE = {"id": 3, "name": "new_checkout", "initial_value": "control",
           "multivariate_options": [{"id": 9, "string_value": "one_page", "key": None}]}


async def fake_flags(token, env, archived=False):
    return FLAGS


async def fake_none(*a, **k):
    return []


async def fake_feature(token, name):
    return FEATURE if name == "new_checkout" else None


async def fake_wh(token, env):
    return None


fs.flags, experiments.metrics, experiments.experiments = fake_flags, fake_none, fake_none
experiments._feature, experiments.warehouse = fake_feature, fake_wh
ADMIN = {"Development": {"admin": True}, "Production": {"admin": False}}


def ask(words, **kw):
    try:
        with fs.workspace({"org": 1, "project": 1, "project_name": "x", "envs": ENVS}):
            spec = asyncio.run(experiments.plan("t", ADMIN, words, kw.get("flag"), kw.get("env"), kw.get("metric")))
        return spec
    except experiments.NeedsInfo as q:
        return q


q = ask("run an experiment")
check(isinstance(q, experiments.NeedsInfo) and "new_checkout" in str(q) and "dark_mode" not in q.options, "experiment: asks which flag, offers only multivariate ones")
q = ask("run an experiment on dark_mode in dev", flag="dark_mode")
check(isinstance(q, experiments.NeedsInfo) and "no variations" in str(q), "experiment: explains a flag without variations can't be used")
q = ask("experiment on new_checkout", flag="new_checkout")
check(isinstance(q, experiments.NeedsInfo) and "environment" in str(q).lower(), "experiment: asks which environment")
q = ask("experiment on new_checkout in development", flag="new_checkout", env="Development", metric="conversion_rate")
check(isinstance(q, experiments.NeedsInfo) and "winner" in str(q), "experiment: a metric the person didn't say is not used: it asks")
spec = ask("experiment on new_checkout in development, judged by purchase_completed", flag="new_checkout", env="Development",
           metric="purchase_completed")
check(isinstance(spec, dict) and spec["experiment"]["metric"]["event"] == "purchase_completed", "experiment: plan with the person's metric")
st = experiments.steps(spec) if isinstance(spec, dict) else []
check(any("database" in x for x in st) and any("key" in x for x in st) and st[-1].startswith("start"),
      "experiment: plan connects storage, keys the variation, then starts")
check(isinstance(spec, dict) and spec["experiment"]["variants"][0]["percent"] == 50, "experiment: even split by default")

# ---- metrics: a real metric card; asks for environment and event; never a segment ----
def ask_metric(words, **kw):
    try:
        with fs.workspace({"org": 1, "project": 1, "project_name": "x", "envs": ENVS}):
            return asyncio.run(experiments.plan_metric("t", ADMIN, words, kw.get("name"), kw.get("env"), kw.get("event")))
    except experiments.NeedsInfo as q:
        return q


q = ask_metric("create a metric called test for me", name="test")
check(isinstance(q, experiments.NeedsInfo) and "environment" in str(q).lower(), "metric: asks which environment")
q = ask_metric("create a metric called test in development", name="test", env="Development")
check(isinstance(q, experiments.NeedsInfo) and "event" in str(q).lower(), "metric: asks which event the app sends (never guesses)")
spec = ask_metric("create a metric called test in development for the event purchase_completed", name="test", env="Development",
                  event="purchase_completed")
check(isinstance(spec, dict) and spec["kind"] == "metric" and spec["metric"]["event"] == "purchase_completed"
      and spec["metric"]["aggregation"] == "occurrence" and spec["metric"]["direction"] == "up", "metric: a plan with sensible defaults")
check(obo.scopes_for({"kind": "metric", "env": "Development"}) == ["read", "write:Development"], "metric: grant scopes")
check("create_metric" in names("do") and "create_metric" not in names("ask"), "metric: a do action, not an ask one")

# ---- skills: index always, guidance on first use of an area's tools ----
from assistant import skills, followups, scheduler_agent, watcher_agent  # noqa: E402
check({"flags", "experiments", "segments", "watching", "scheduling"} <= set(skills.load()), "skills: built-ins load")
check([k["name"] for k in skills.for_tool("flagsmith", {"tool": "get_experiment_results"})] == ["experiments"],
      "skills: the generic flagsmith tool picks up the skill of the Flagsmith tool it calls")
check("experiments:" in agent.RULES and "never pick a metric" not in agent.RULES, "skills: only the index is in the prompt")

# ---- follow-ups: one offer, the answer handled exactly ----
made = {}


async def fake_proceed(me, token, perms, text, intent, when, names, segs, via):
    made["schedule"] = (intent, when)


async def fake_create_read(me, token, call, label, cond, exp, until, text):
    made["watch"] = (call, cond, exp)
    return "watching"


from assistant.watch import polled  # noqa: E402
scheduler_agent.proceed, polled.create_read = fake_proceed, fake_create_read
calls = [{"tool": "list_project_segments", "args": {"project_pk": 1}}]
followups.offer_summary("u", "segments", calls, "which segments exist?")
check("u" in followups.OFFERS, "follow-up: a summary is offered after a question answered from reads")
followups.offer_summary("u", "segments", calls, "which segments exist?")
check(asyncio.run(followups.handle("u", "t", {}, "every day at 9am")) and made["schedule"][0]["calls"] == calls
      and made["schedule"][1]["time"] == "09:00", "follow-up: 'every day at 9am' schedules exactly those reads")
followups.LAST.clear()
followups.offer_watch("u", "experiment x", call={"tool": "get_experiment_results", "args": {}}, tell_me_when="a winner",
                      summary_calls=calls, ask="how is it")
check(asyncio.run(followups.handle("u", "t", {}, "watch it")) and "u" in followups.OFFERS, "follow-up: 'watch it' asks for how long")
check(asyncio.run(followups.handle("u", "t", {}, "until I say stop")) and made["watch"][1] == "a winner" and made["watch"][2] is None,
      "follow-up: the answer finishes the watch, with the right read and condition")
followups.LAST.clear()
followups.offer_watch("u", "dark_mode in Development", flag="dark_mode", env="Development")
check(asyncio.run(followups.handle("u", "t", {}, "no thanks")) and "u" not in followups.OFFERS, "follow-up: 'no thanks' closes it")
followups.LAST.clear()
followups.offer_watch("u", "dark_mode in Development", flag="dark_mode", env="Development")
check(not asyncio.run(followups.handle("u", "t", {}, "what flags do we have?")) and "u" not in followups.OFFERS,
      "follow-up: a new question goes to the agent and closes the offer")
followups.offer_watch("u", "dark_mode in Development", flag="dark_mode", env="Development")
check("u" not in followups.OFFERS, "follow-up: the same offer isn't repeated within 30 minutes")

followups.LAST.clear()
followups.ask_duration("u", {"kinds": ["segment"]}, "tell me when someone creates a segment")
check(not asyncio.run(followups.handle("u", "t", {}, "tell me if anyone edits a flag this week")) and "u" not in followups.OFFERS,
      "follow-up: a new request isn't taken as the answer to an old 'for how long?'")
followups.LAST.clear()
async def fake_create(me, token, w, text):
    made["flag_watch"] = w
    return "watching"


watcher_agent.create = fake_create
followups.offer_watch("u", "x", flag="dark_mode", env="Development")
check(asyncio.run(followups.handle("u", "t", {}, "watch it for a day")) and made["flag_watch"]["flag"] == "dark_mode", "follow-up: 'watch it for a day' (our own option) is an answer")

# ---- "watch for an experiment": which one? then what about it? ----
from assistant import agent as _agent  # noqa: E402
made.clear()


async def fake_exps(token, env):
    return [{"name": "checkout test", "id": 4}] if env == "Development" else []


async def fake_create_event(me, token, spec, words, exp, until):
    made["event"] = spec
    return "watching"


experiments.experiments, _agent.create_event_watch = fake_exps, fake_create_event
import assistant.agent  # noqa: E402,F401
with fs.workspace({"org": 1, "project": 1, "project_name": "x", "envs": ENVS}):
    followups.LAST.clear()
    asked = asyncio.run(_agent._ask_which("u", "t", {"kinds": ["experiment"]}, "watch for an experiment"))
    check(asked and followups.OFFERS["u"]["type"] == "target" and "checkout test" in followups.OFFERS["u"]["choices"],
          "which-one: 'watch for an experiment' asks which, listing the real experiments")
    check(not asyncio.run(_agent._ask_which("u2", "t", {"kinds": ["segment"]}, "tell me if anyone edits a segment")),
          "which-one: 'anyone edits a segment' means any: no question")
    asyncio.run(followups.handle("u", "t", {}, "checkout test"))
    check(followups.OFFERS["u"]["type"] == "about", "which-one: a specific experiment → asks what about it")
    asyncio.run(followups.handle("u", "t", {}, "its results (a winner, enough data, traffic problems)"))
    check(followups.OFFERS["u"].get("awaiting") == "duration" and followups.OFFERS["u"]["call"]["args"]["experiment_id"] == 4
          and followups.OFFERS["u"]["spec"] is None, "which-one: 'its results' (our own 8-word button) → a results watch on experiment 4")
    asyncio.run(followups.handle("u", "t", {}, "today"))
    check(made.get("watch") and made["watch"][0]["tool"] == "get_experiment_results", "which-one: the duration finishes the results watch")
    followups.LAST.clear()
    asyncio.run(_agent._ask_which("u", "t", {"kinds": ["experiment"]}, "watch for an experiment"))
    asyncio.run(followups.handle("u", "t", {}, "any experiment"))
    asyncio.run(followups.handle("u", "t", {}, "today"))
    check(made.get("event") == {"kinds": ["experiment"]}, f"which-one: 'any experiment' → every experiment's lifecycle ({made.get('event')})")

# ---- flagsmith.json (written by the Flagsmith CLI's `flagsmith init`): read the way the CLI reads it ----
from assistant import repo_binding  # noqa: E402
root = Path(tempfile.mkdtemp())
(root / "repo" / ".git").mkdir(parents=True)
(root / "repo" / "src" / "deep").mkdir(parents=True)
(root / "flagsmith.json").write_text('{"project": 999}')                      # a stray file ABOVE the repo
check(repo_binding.load(root / "repo" / "src" / "deep") is None, "flagsmith.json: a stray file above the git root never applies")
(root / "repo" / "flagsmith.json").write_text('{"project": "12", "environment": "devkey", "apiUrl": "http://x"}')
b = repo_binding.load(root / "repo" / "src" / "deep")
check(b and b["project"] == 12 and b["environment"] == "devkey", "flagsmith.json: found walking up to the git root; \"12\" is an ID")
(root / "repo" / "flagsmith.json").write_text('{"project": "Shipyard"}')
projects = [{"project": 2, "project_name": "shipyard"}, {"project": 3, "project_name": "storefront"}]
check(repo_binding.match(repo_binding.load(root / "repo"), projects)["project"] == 2, "flagsmith.json: a project name matches, ignoring case")
outside = Path(tempfile.mkdtemp()) / "a" / "b"
outside.mkdir(parents=True)
(outside.parent / "flagsmith.json").write_text('{"project": 3}')
check(repo_binding.load(outside) is None and repo_binding.load(outside.parent)["project"] == 3,
      "flagsmith.json: outside a git repo only the current folder counts")
check(repo_binding.match({"project": "nope"}, projects) is None, "flagsmith.json: a project you can't see doesn't match")

print(f"\n{'ALL PASSED' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
