"""The next step, offered once: after something is done, "want me to watch it?"; after a question is answered from
Flagsmith, "want this as a regular summary?". The person's answer is handled here, deterministically, so the watch or
schedule points at exactly what was done or read (no model guessing ids).
"""
from __future__ import annotations

import re
import time

from . import scheduler, scheduler_agent, store, watcher_agent
from .watch import polled

OFFERS: dict[str, dict] = {}      # person -> the one open offer
LAST: dict[tuple[str, str], float] = {}   # (person, what) -> when it was last offered, so we don't nag
TTL, QUIET = 3600, 1800


def _new_request(low: str) -> bool:
    """An answer to "for how long?" / "when?" is short ("a week", "every day at 9am"). A full request isn't."""
    import re as _re
    if _re.search(r"\b(watch|keep an eye on|summari[sz]e) (it|that|this)\b", low):
        return False                  # "watch it for a week": about the thing we offered
    return len(low.split()) > 7 or bool(_re.search(r"\b(tell me|let me know|notify|alert|watch|turn|set|create|delete|"
                                                     r"what|which|who|how|show|list|run|schedule)\b", low))


def _say(owner: str, text: str, options: list[str]) -> None:
    store.add_message(owner, "self", "assistant", text + "\n⟨options:" + "|".join(options) + "⟩")
    if owner in OFFERS:
        OFFERS[owner]["options"] = [o.lower() for o in options]   # our own buttons always count as answers


def _open(owner: str, what: str, offer: dict) -> bool:
    if time.time() - LAST.get((owner, what), 0) < QUIET:
        return False
    LAST[(owner, what)] = time.time()
    OFFERS[owner] = offer | {"ts": time.time()}
    return True


def offer_watch(owner: str, label: str, flag: str | None = None, env: str | None = None, call: dict | None = None,
                tell_me_when: str = "", prompt: str | None = None, summary_calls: list[dict] | None = None, ask: str = "") -> None:
    """After a change: watch the flag (instant, webhooks) or a Flagsmith read (every 5 minutes). With summary_calls the
    person can pick a scheduled summary instead."""
    if _open(owner, f"watch:{label}", {"type": "watch", "label": label, "flag": flag, "env": env, "call": call, "when": tell_me_when,
                                       "calls": summary_calls, "ask": ask}):
        opts = ["watch it for a day", "watch it for a week"] + (["summary every day at 9am"] if summary_calls else []) + ["no thanks"]
        _say(owner, prompt or f"Want me to watch {label}? I'll tell you if it changes, and who changed it.", opts)


def ask_duration(owner: str, spec: dict, text: str) -> None:
    """A clear event watch that's missing only its duration: ask, and finish it from the answer."""
    from .watch import engine
    OFFERS[owner] = {"type": "watch", "label": engine.describe_spec(spec), "spec": spec, "words": text, "awaiting": "duration",
                     "ts": time.time()}
    _say(owner, f"For how long should I watch for {engine.describe_spec(spec)}?", ["today", "the next 2 days", "a week", "until I say stop"])


def ask_target(owner: str, spec: dict, text: str, kind: str, field: str, choices: dict[str, dict]) -> None:
    """ "Watch for an experiment" without saying which: ask, listing the real ones (and "any")."""
    noun = kind.replace("_", " ")
    OFFERS[owner] = {"type": "target", "spec": spec, "words": text, "kind": kind, "field": field, "choices": choices,
                     "awaiting": "target", "ts": time.time()}
    _say(owner, f"Which {noun}?" + ("" if choices else f" (I can't see any {noun}s yet.)"), [f"any {noun}"] + list(choices)[:8])


def offer_summary(owner: str, label: str, calls: list[dict], ask: str) -> None:
    """After a question answered from Flagsmith reads: the same reads, summarised on a schedule."""
    if calls and _open(owner, f"summary:{label}", {"type": "summary", "label": label, "calls": calls, "ask": ask}):
        _say(owner, f"Want this as a regular summary?", ["every day at 9am", "every Monday at 9am", "no thanks"])


async def handle(me: str, token: str, perms: dict, text: str) -> bool:
    """The answer to an open offer. True if handled; anything else closes the offer and goes to the agent."""
    offer = OFFERS.get(me)
    if not offer or time.time() - offer["ts"] > TTL:
        OFFERS.pop(me, None)
        return False
    low, tz = text.lower().strip(), scheduler.tz_of(me)
    ours = low in (offer.get("options") or [])
    if offer["type"] in ("target", "about") and (ours or not _new_request(low)):
        return await _answer_target(me, token, offer, text)
    if offer.get("awaiting") and _new_request(low) and not ours:
        OFFERS.pop(me, None)          # a whole new request, not an answer to the question we asked
        return False
    if re.fullmatch(r"(no|nope|no thanks?|not now|nah|skip)\W*", low):
        OFFERS.pop(me, None)
        store.add_message(me, "self", "assistant", "OK.")
        return True
    summary_words = re.search(r"\bsummar|\breport|every|daily|weekly|\d\s*(am|pm)", low)
    if offer["type"] == "watch" and not (summary_words and offer.get("calls")) and (
            re.search(r"\bwatch|keep an eye|alert|notify|tell me", low) or offer.get("awaiting") == "duration"):
        found, exp, until = watcher_agent.parse_duration(low, tz)
        if not found:
            offer["awaiting"] = "duration"
            _say(me, f"For how long should I watch {offer['label']}?", ["today", "for a week", "until I say stop"])
            return True
        OFFERS.pop(me, None)
        if offer.get("spec"):                       # an event watch waiting for its duration
            from .agent import create_event_watch
            await create_event_watch(me, token, offer["spec"], offer["words"] + " " + text, exp, until)
            if not offer.get("call"):
                return True
        if offer.get("call") and offer.get("spec"):  # …plus its results
            msg = await polled.create_read(me, token, offer["call"], offer["label"], offer.get("when") or "", exp, until, text)
            store.add_message(me, "self", "assistant", msg)
            return True
        if offer.get("call"):
            msg = await polled.create_read(me, token, offer["call"], offer["label"], offer.get("when") or "", exp, until, text)
        else:
            msg = await watcher_agent.create(me, token, {"kind": "flag", "flag": offer["flag"], "env": offer["env"], "condition": "any",
                                                         "expires": exp, "until": until}, text)
        store.add_message(me, "self", "assistant", msg)
        return True
    if offer.get("calls") and (summary_words or offer.get("awaiting") == "when"):
        when = scheduler_agent.parse_when(low, tz)
        if not when:
            offer["awaiting"] = "when"
            _say(me, f"When should I send it?", ["every day at 9am", "every Monday at 9am"])
            return True
        OFFERS.pop(me, None)
        intent = {"task": "flagsmith_report", "calls": offer["calls"], "label": offer["label"], "ask": offer["ask"]}
        await scheduler_agent.proceed(me, token, perms, text, intent, when, [], [], True)
        return True
    OFFERS.pop(me, None)          # they moved on
    return False


async def _answer_target(me: str, token: str, offer: dict, text: str) -> bool:
    """Which one, then (for an experiment) what about it; then on to the duration."""
    from .agent import EXPERIMENT_WATCH, create_event_watch
    from .watch import engine
    low = text.lower().strip()
    spec, words = dict(offer["spec"]), offer["words"] + " " + text
    if offer["type"] == "target":
        pick = next((n for n in offer["choices"] if n.lower() == low or n.lower() in low), None)
        if not pick and not low.startswith("any"):
            _say(me, f"Which {offer['kind'].replace('_', ' ')}? Pick one of these, or “any”.",
                 [f"any {offer['kind'].replace('_', ' ')}"] + list(offer["choices"])[:8])
            return True
        if pick:
            spec[offer["field"]] = pick
            if offer["kind"] == "experiment":       # a specific experiment: its lifecycle, its results, or both
                OFFERS[me] = {**offer, "type": "about", "spec": spec, "words": words, "pick": pick, "ts": time.time()}
                _say(me, f"What should I watch about {pick}?",
                     ["when it starts, pauses or ends", "its results (a winner, enough data, traffic problems)", "both"])
                return True
    call = None
    if offer["type"] == "about":
        info = offer["choices"].get(offer["pick"], {})
        from . import experiments
        reads = experiments.results_reads(info["env"], info["id"]) if info.get("env") else []
        results, lifecycle = "result" in low or "winner" in low, "start" in low or "end" in low or "pause" in low
        if "both" in low:
            results = lifecycle = True
        if not (results or lifecycle):
            _say(me, f"What should I watch about {offer['pick']}?", ["when it starts, pauses or ends", "its results", "both"])
            return True
        call = reads[2] if results and reads else None
        if not lifecycle:
            spec = None
    OFFERS.pop(me, None)
    found, exp, until = watcher_agent.parse_duration(words, scheduler.tz_of(me))
    label = (engine.describe_spec(spec) if spec else "") + (" + " if spec and call else "") + \
            (f"results of {offer.get('pick')}" if call else "")
    if not found:
        OFFERS[me] = {"type": "watch", "label": label, "spec": spec, "words": words, "call": call,
                      "when": EXPERIMENT_WATCH if call else "", "awaiting": "duration", "ts": time.time()}
        _say(me, f"For how long should I watch {label}?", ["today", "the next 2 days", "a week", "until I say stop"])
        return True
    if spec:
        await create_event_watch(me, token, spec, words, exp, until)
    if call:
        store.add_message(me, "self", "assistant",
                          await polled.create_read(me, token, call, f"results of {offer.get('pick')}", EXPERIMENT_WATCH, exp, until, words))
    return True
