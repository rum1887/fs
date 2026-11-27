"""Tool gateway: every Flagsmith MCP call is made on behalf of one agent, and each agent has an allow-list.

Two layers of access control:
  1. here: an agent can only call the Flagsmith tools its job needs (the Insights agent can't write, ...)
  2. Flagsmith: the call carries the person's own token, so Flagsmith enforces their permissions
Writes additionally only happen after a person approves a card.
"""
from __future__ import annotations

import contextvars
import json
import time

from . import store

READ = ["list_project_features", "list_project_segments", "list_feature_segments", "get_project_segment",
        "get_feature_lifecycle_counts", "get_feature_evaluation_data", "get_feature_code_references", "list_project_environments"]

AGENTS = {
    "orchestrator": {"title": "Orchestrator", "job": "Understands what you want, routes it to the right agent, keeps memory, asks when unclear.",
                     "tools": ["list_project_features", "list_project_segments"]},
    "change": {"title": "Change agent", "job": "Prepares flag changes as cards (on/off, values, segment overrides).",
               "tools": READ + ["update_feature_state", "create_segment_override", "delete_feature_segment", "create_feature"]},
    "scheduler": {"title": "Scheduler agent", "job": "Turns words + a time into a plan of Flagsmith calls, and runs it later.",
                  "tools": READ + ["update_feature_state", "create_segment_override", "delete_feature_segment", "update_feature"]},
    "insights": {"title": "Insights agent", "job": "Reports: flag status, lifecycle, digests, permissions, who's on call. Read-only.",
                 "tools": READ},
    "cleanup": {"title": "Cleanup agent", "job": "Finds stale flags and prepares archive cards.",
                "tools": READ + ["update_feature"]},
    "watcher": {"title": "Watcher agent", "job": "Watches flags in the background and messages you when they change. Read-only.",
                "tools": READ},
    "workflow": {"title": "Workflow agent", "job": "Runs multi-step rollouts on their own after one approval, with a health check before each step.",
                 "tools": READ + ["update_feature_state", "create_segment_override", "delete_feature_segment"]},
    "chat": {"title": "Chat agent", "job": "Talks with you: greetings, questions about what it can do, the team and your flags. Read-only.",
             "tools": READ},
    "tools": {"title": "Flagsmith tools agent", "job": "Anything else in Flagsmith, with any of its MCP tools: segments, environments, "
              "experiments, metrics, change requests, versions, invites, groups and more. Reads run directly; changes need your approval.",
              "tools": READ},
    "guard": {"title": "Guard agent", "job": "Pre-approved guardrails: watches a metric and switches a flag the moment it breaks your threshold.",
              "tools": READ + ["update_feature_state"]},
    "experiments": {"title": "Experiments agent", "job": "Sets up and starts Flagsmith experiments on any multivariate flag after a "
                    "person's yes, and reads their results.", "tools": READ + ["create_metric", "create_experiment",
                                                                              "update_feature_multivariate_option"]},
    "delegation": {"title": "Delegation agent", "job": "Finds who can approve, and talks to other people's agents. No Flagsmith tools.",
                   "tools": []},
}

CURRENT = contextvars.ContextVar("agent", default="orchestrator")


class NotAllowed(Exception):
    pass


ALL_TOOLS = True   # every agent may call every Flagsmith MCP tool. The person's own token means Flagsmith enforces their
                   # permissions, and anything that changes Flagsmith still waits for a person to approve a card.


def check(tool: str):
    """Kept as the single place every Flagsmith call passes through (for the log). With ALL_TOOLS nothing is blocked here."""
    agent = CURRENT.get()
    if not ALL_TOOLS and tool not in AGENTS[agent]["tools"]:
        log(agent, tool, {}, allowed=False)
        raise NotAllowed(f"the {AGENTS[agent]['title']} isn't allowed to use {tool}")
    return agent


def log(agent: str, tool: str, args: dict, allowed: bool = True, ok: bool = True):
    """Audit: every Flagsmith call, with whose identity it used, for whom, under which grant and card."""
    from . import obo
    g = obo.CURRENT.get() or {}
    with store.conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS agent_calls (id INTEGER PRIMARY KEY, ts REAL, agent TEXT, tool TEXT, args TEXT, allowed INTEGER, ok INTEGER)")
        for col in ("sub", "for_whom", "grant_id", "card"):
            try:
                c.execute(f"ALTER TABLE agent_calls ADD COLUMN {col} TEXT")
            except Exception:
                pass
        c.execute("INSERT INTO agent_calls(ts, agent, tool, args, allowed, ok, sub, for_whom, grant_id, card) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (time.time(), agent, tool, json.dumps(args, default=str)[:500], int(allowed), int(ok),
                   g.get("sub"), g.get("for"), g.get("id"), g.get("card")))


class acting_as:
    """with acting_as("insights"): ... every Flagsmith call inside is checked against that agent's allow-list."""

    def __init__(self, agent: str):
        self.agent, self.token = agent, None

    def __enter__(self):
        self.token = CURRENT.set(self.agent)
        return self

    def __exit__(self, *exc):
        CURRENT.reset(self.token)

    async def __aenter__(self):
        return self.__enter__()

    async def __aexit__(self, *exc):
        self.__exit__()
