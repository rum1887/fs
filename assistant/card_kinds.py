"""Every kind of card in one place: how it looks, what Apply does, what an approver's decision does, and what the
requester is told. Adding a kind is one class here; the routes (routes/cards.py) never branch on kinds.

    change       a flag change (the default): on/off, value, override, split, archive, delete
    tool         any Flagsmith MCP write tool, with its exact arguments
    experiment   set up and start an experiment (also "metric")
    schedule     a job that runs later, once or on repeat
    workflow     a rollout in steps, with a health check before each
    preapproval  "when this watch fires, do X": armed until it expires

Every write runs under a short signed grant for that one card (obo.grant), with the applier's or approver's own
Flagsmith token, so Flagsmith checks their permissions on every call.
"""
from __future__ import annotations

import asyncio
import json
import time

from fastapi import HTTPException

from . import agent, changes, experiments, followups, gateway, obo, preapproved, scheduler, store, team, tools_agent, workflow_agent
from . import flagsmith as fs
from .cards import time_until
from .sessions import auth_for
from .watch import engine as watch_engine

first = team.first


def say(who: str, text: str) -> None:
    store.add_message(who, "self", "assistant", text)


def _note(note: str) -> str:
    return f" “{note}”" if note else ""


def exec_agent(spec: dict) -> str:
    return "cleanup" if spec.get("action") in ("archive", "unarchive", "delete") else "change"


def offer_watch_change(owner: str, spec: dict) -> None:
    """A flag just changed: offer to watch it (unless it's gone or the person already watches it)."""
    if spec.get("action") in ("delete", "archive") or spec.get("env") in (None, "Project") or not spec.get("flag"):
        return
    if any((w["spec"].get("flag") or w["spec"].get("feature")) == spec["flag"] and (w["spec"].get("env") or w["spec"].get("environment")) == spec["env"]
           for w in watch_engine.active(owner)):
        return
    followups.offer_watch(owner, f"{spec['flag']} in {spec['env']}", flag=spec["flag"], env=spec["env"])


def resume(owner: str, cid: int) -> None:
    asyncio.create_task(agent.resume_after_approval(owner, cid, auth_for))   # follow-ups the agent saved for after this card


class Change:
    """A flag change. The default kind."""
    what = "your request"

    def view(self, c: dict, v: dict) -> None:
        pass

    def sent(self, c: dict, a: str, why: str) -> str:
        return f"Sent to {first(a)} ({why}). I'll tell you when {first(a)} decides."

    async def apply(self, c: dict, s: dict) -> dict:
        k, cid = s["key"], c["id"]
        try:
            with gateway.acting_as(exec_agent(c["spec"])), obo.grant(k, exec_agent(c["spec"]), obo.scopes_for(c["spec"]),
                                                                     ttl=120, card=cid, reason=f"apply card #{cid}"):
                result = await changes.execute(s["token"], c["spec"])
        except fs.FlagsmithError as e:
            store.update_card(cid, status="failed", result=str(e)[:300])
            say(k, f"Flagsmith refused that: {str(e)[:160]}")
            return {"ok": True}
        store.update_card(cid, status="executed", decided_by=k, result=result)
        say(k, f"Done: {c['summary']}.")
        offer_watch_change(k, c["spec"])
        resume(k, cid)
        return {"ok": True}

    def decline(self, c: dict, a: str, note: str) -> None:
        store.update_card(c["id"], status="declined", decided_by=a, decision_note=note)
        say(c["owner"], f"{first(a)} declined {self.what} ({c['summary']})." + _note(note))

    async def approve(self, c: dict, s: dict, note: str, segment: str | None) -> dict:
        a, k, cid = s["key"], c["owner"], c["id"]
        spec, narrowed = dict(c["spec"]), None
        if segment and segment != spec.get("segment"):       # approved for a narrower audience
            narrowed, spec["segment"] = segment, segment
            try:
                spec = await changes.normalize(s["token"], spec | {"environment": spec["env"]})
            except changes.InvalidChange as e:
                raise HTTPException(400, str(e))
        if not changes.allowed(s["perms"], spec):            # re-check the approver really can, right now
            raise HTTPException(403, "Flagsmith says you can't make this change")
        store.update_card(cid, status="approved", decided_by=a, decision_note=note, spec=spec, summary=changes.summary(spec))
        try:
            # the approver lends their access for this one card, for two minutes
            with gateway.acting_as(exec_agent(spec)), obo.grant(a, exec_agent(spec), obo.scopes_for(spec), ttl=120, card=cid,
                                                               for_whom=k, reason=f"approved card #{cid} for {k}"):
                result = await changes.execute(s["token"], spec)
        except fs.FlagsmithError as e:
            store.update_card(cid, status="failed", result=str(e)[:300])
            say(a, f"Flagsmith refused card #{cid}: {str(e)[:160]}")
            say(k, f"{first(a)} approved, but Flagsmith refused the change: {str(e)[:160]}")
            return {"ok": False}
        store.update_card(cid, status="executed", result=result)
        when = time.strftime("%H:%M")
        extra = f" Approved for {narrowed} only (narrower than asked)." if narrowed else ""
        say(a, f"Approved and applied {first(k)}'s card #{cid} at {when}: {changes.summary(spec)}.{extra}")
        say(k, f"Good news: {first(a)} approved it at {when}. {changes.summary(spec)} is live.{extra}" + _note(note))
        offer_watch_change(k, spec)
        resume(k, cid)
        return {"ok": True}


class Tool(Change):
    """Any Flagsmith MCP write tool, with its exact arguments."""

    def view(self, c: dict, v: dict) -> None:
        sp = c["spec"]
        v.update(kind="tool", tool=sp["tool"], args=sp["args"], tool_kind=sp["tool_kind"], narrower=[], lines=sp.get("lines") or [])

    async def _run(self, c: dict, actor: str, token: str, owner: str, note: str = "") -> bool:
        cid = c["id"]
        try:
            with gateway.acting_as("tools"), obo.grant(actor, "tools", obo.scopes_for(c["spec"]), ttl=120, card=cid,
                                                       for_whom=None if actor == owner else owner, reason=f"card #{cid}"):
                result = await tools_agent.run_card(token, c)
        except fs.FlagsmithError as e:
            store.update_card(cid, status="failed", result=str(e)[:300])
            say(owner, tools_agent.refused(c["spec"]["tool"], e))
            return False
        store.update_card(cid, status="executed", decided_by=actor, decision_note=note, result=result)
        say(owner, ("" if actor == owner else f"{first(actor)} approved it. ") + f"Done: {result}.")
        return True

    async def apply(self, c: dict, s: dict) -> dict:
        await self._run(c, s["key"], s["token"], s["key"])
        return {"ok": True}

    async def approve(self, c: dict, s: dict, note: str, segment: str | None) -> dict:
        return {"ok": await self._run(c, s["key"], s["token"], c["owner"], note)}


class Experiment(Change):
    """Set up and start an experiment (or create a metric)."""
    what = "the experiment"

    def view(self, c: dict, v: dict) -> None:
        v.update(kind="experiment", steps=experiments.steps(c["spec"]), narrower=[])

    async def run(self, c: dict, actor: str, token: str, owner: str, note: str = "") -> bool:
        """With `actor`'s access for this one card, then offer to keep an eye on it."""
        cid = c["id"]
        try:
            with gateway.acting_as("experiments"), obo.grant(actor, "experiments", obo.scopes_for(c["spec"]), ttl=180, card=cid,
                                                             for_whom=None if actor == owner else owner, reason=f"card #{cid}"):
                result = await experiments.execute(token, c["spec"])
        except fs.FlagsmithError as e:
            store.update_card(cid, status="failed", decided_by=actor, result=str(e)[:300])
            say(owner, tools_agent.refused("the experiment", e) if getattr(e, "status", 0) == 403
                else f"Flagsmith refused part of the experiment setup: {str(e)[:200]}. Anything done before that step stays done.")
            return False
        store.update_card(cid, status="executed", decided_by=actor, decision_note=note, result=result)
        by = "" if actor == owner else f"{first(actor)} approved it. "
        say(owner, f"{'🧪 ' if c['spec'].get('kind') == 'experiment' else ''}{by}Done: {result}.")
        st = c["spec"].get("started")
        if st:
            reads = experiments.results_reads(st["env"], st["id"])
            followups.offer_watch(owner, f"experiment {st['name']} ({st['env']})", call=reads[2], tell_me_when=agent.EXPERIMENT_WATCH,
                                  summary_calls=reads, ask="How is this experiment doing: status, users per variation, lift and chance "
                                  "to be best for each metric, and any warnings (not enough data yet, traffic not splitting as configured).",
                                  prompt="Want me to keep an eye on it? I can tell you when Flagsmith sees a winner, enough data or a "
                                         "traffic problem, or send you a summary on a schedule.")
        resume(owner, cid)
        return True

    async def apply(self, c: dict, s: dict) -> dict:
        await self.run(c, s["key"], s["token"], s["key"])
        return {"ok": True}

    async def approve(self, c: dict, s: dict, note: str, segment: str | None) -> dict:
        if not (s["perms"].get(c["spec"]["env"]) or {}).get("admin"):
            raise HTTPException(403, "Running an experiment needs environment admin, and Flagsmith says you aren't one here")
        return {"ok": await self.run(c, s["key"], s["token"], c["owner"], note)}


def make_schedule(c: dict, executor: str) -> dict:
    sp, w = c["spec"], c["spec"]["when"]
    return scheduler.create(c["owner"], sp["task"], w["repeat"], w["time"], sp["params"], w.get("day"), w.get("date"),
                            executor=executor, card=c["id"])


class Schedule(Change):
    """A job that runs later, once or on repeat, with the access of whoever applied or approved it."""
    what = "your scheduled request"

    def view(self, c: dict, v: dict) -> None:
        sp = c["spec"]
        v.update(kind="schedule", when=sp["when"], calls=sp["calls"], task=sp["task"], narrower=[])

    def sent(self, c: dict, a: str, why: str) -> str:
        return f"Sent to {first(a)} ({why}). If {first(a)} approves, it runs {c['spec']['when']['label']} with their access."

    async def apply(self, c: dict, s: dict) -> dict:
        sch = make_schedule(c, s["key"])
        store.update_card(c["id"], status="scheduled", decided_by=s["key"], result=f"schedule #{sch['id']}")
        say(s["key"], f"Scheduled #{sch['id']}: {scheduler.describe(sch)}. Next run {time_until(sch['next_run'])}, with your Flagsmith access.")
        return {"ok": True}

    async def approve(self, c: dict, s: dict, note: str, segment: str | None) -> dict:
        a, k = s["key"], c["owner"]
        if c["spec"]["task"] == "flag_change" and not changes.allowed(s["perms"], c["spec"]["params"]):
            raise HTTPException(403, "Flagsmith says you can't make this change")
        sch = make_schedule(c, a)
        store.update_card(c["id"], status="scheduled", decided_by=a, decision_note=note, result=f"schedule #{sch['id']}")
        say(a, f"You approved {first(k)}'s job #{sch['id']}: {scheduler.describe(sch)}. It will run with your access.")
        say(k, f"{first(a)} approved. Scheduled #{sch['id']}: {scheduler.describe(sch)} (runs as {first(a)})." + _note(note))
        return {"ok": True}


class Workflow(Change):
    """A rollout in steps, with a health check before each."""
    what = "the rollout"

    def view(self, c: dict, v: dict) -> None:
        v.update(kind="workflow", steps=c["spec"]["wf"]["steps"], narrower=[])
        with workflow_agent.conn() as cx:
            r = cx.execute("SELECT id, status, steps FROM workflows WHERE card=?", (c["id"],)).fetchone()
        if r:
            v.update(workflow={"id": r["id"], "status": r["status"]}, steps=json.loads(r["steps"]))

    def sent(self, c: dict, a: str, why: str) -> str:
        return f"Sent to {first(a)} ({why}). If {first(a)} approves, the rollout runs with their access."

    async def apply(self, c: dict, s: dict) -> dict:
        wid = workflow_agent.start(c, s["key"])
        store.update_card(c["id"], status="scheduled", decided_by=s["key"], result=f"workflow #{wid}")
        say(s["key"], f"🧭 Workflow #{wid} started. I'll message you after each step.")
        return {"ok": True}

    async def approve(self, c: dict, s: dict, note: str, segment: str | None) -> dict:
        a, k = s["key"], c["owner"]
        wid = workflow_agent.start(c, a)
        store.update_card(c["id"], status="scheduled", decided_by=a, decision_note=note, result=f"workflow #{wid}")
        say(a, f"You approved {first(k)}'s rollout: workflow #{wid} runs with your access, step by step.")
        say(k, f"🧭 {first(a)} approved. Workflow #{wid} started; I'll message you after each step." + _note(note))
        return {"ok": True}


class PreApproval(Change):
    """“When this watch fires, do X”: armed until it expires, at most N runs, never a permanent delete."""
    what = "the pre-approval"

    def view(self, c: dict, v: dict) -> None:
        v.update(kind="preapproval", steps=(c["impact"] or {}).get("notes", []), narrower=[])

    def _arm(self, c: dict, who: str) -> str:
        try:
            return preapproved.arm(c["id"], who)
        except ValueError as e:
            raise HTTPException(400, str(e))

    async def apply(self, c: dict, s: dict) -> dict:
        try:
            until = preapproved.arm(c["id"], s["key"])
        except ValueError as e:
            store.update_card(c["id"], status="failed", result=str(e))
            raise HTTPException(400, str(e))
        store.update_card(c["id"], status="scheduled", decided_by=s["key"], result=f"armed until {until}")
        say(s["key"], f"🔐 Armed: {c['summary'].removeprefix('pre-approve: ')}. Revoke any time: fs revoke {c['id']}")
        return {"ok": True}

    def decline(self, c: dict, a: str, note: str) -> None:
        super().decline(c, a, note)
        preapproved.revoke(c["owner"], c["id"])

    async def approve(self, c: dict, s: dict, note: str, segment: str | None) -> dict:
        a, k, cid = s["key"], c["owner"], c["id"]
        if not changes.allowed(s["perms"], {"env": c["spec"]["env"], "action": c["spec"]["action"], "segment": None}):
            raise HTTPException(403, "Flagsmith says you can't make this change, so you can't pre-approve it")
        until = self._arm(c, a)
        store.update_card(cid, status="scheduled", decided_by=a, decision_note=note, result=f"armed until {until}")
        say(k, f"🔐 {first(a)} pre-approved it: {c['summary'].removeprefix('pre-approve: ')} "
               f"(runs with {first(a)}'s access). Revoke any time: fs revoke {cid}")
        say(a, f"You pre-approved {first(k)}'s card #{cid} until {until}. Revoke any time: fs revoke {cid}")
        return {"ok": True}


KINDS: dict[str, Change] = {"change": Change(), "tool": Tool(), "experiment": Experiment(), "metric": Experiment(),
                            "schedule": Schedule(), "workflow": Workflow(), "preapproval": PreApproval()}


def of(c: dict) -> Change:
    return KINDS.get(c["spec"].get("kind") or "change", KINDS["change"])


def view(c: dict, viewer: str) -> dict:
    """A card as the CLI and VS Code show it, with what this viewer may do with it."""
    v = {k: c[k] for k in ("id", "owner", "summary", "impact", "reason", "status", "needs", "approver",
                           "decided_by", "decision_note", "result", "created", "updated", "candidates", "spec")}
    v["owner_name"] = team.name(c["owner"])
    v["approver_name"] = team.name(c["approver"]) if c["approver"] else None
    v["can_apply"] = viewer == c["owner"] and c["needs"] == "self" and c["status"] == "proposed"
    v["can_send"] = viewer == c["owner"] and c["needs"] == "approval" and c["status"] == "proposed"
    v["can_cancel"] = viewer == c["owner"] and c["status"] in ("proposed", "sent")
    v["can_decide"] = viewer == c["approver"] and c["status"] == "sent"
    v["narrower"] = [s for s in ("staff", "beta testers", "10% of users") if s != (c["spec"].get("segment") or "")]
    of(c).view(c, v)
    return v
