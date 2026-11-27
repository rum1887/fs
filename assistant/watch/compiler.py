"""Plain words -> an event-watch spec, without a model when the words are clear.

Flagsmith's event vocabulary is small and fixed (events.KINDS), so most requests map directly:
"tell me if anyone deletes a flag" -> kinds=[flag], actions=[deleted]. Only names the person actually wrote become
filters. When the words don't map cleanly (none or several readings), this returns None and the agent's model
decides, with the same validation afterwards.
"""
from __future__ import annotations

import re

from .. import flagsmith as fs

# (kind, pattern) in priority order: the first group that matches decides the kind
KIND_WORDS: list[tuple[str, str]] = [
    ("health", r"\b(un)?health(y)?\b|\bhealth (status|check)|\bgoes? (bad|red)"),
    ("auth", r"\block(ed)?[ -]?out\b|\blog(s|ged)? ?in\b|\bsign(s|ed)? ?in\b|\blogin\b|\b2fa\b|\bpassword\b"),
    ("change_request", r"\bchange requests?\b"),
    ("phased_rollout", r"\bphased rollouts?\b"),
    ("release_pipeline", r"\b(release )?pipelines?\b"),
    ("warehouse", r"\bwarehouse\b"),
    ("metric", r"\bmetrics?\b"),
    ("experiment", r"\bexperiments?\b|\ba/?b tests?\b"),
    ("dependency", r"\bdepend(s|ency|encies)\b"),
    ("identity_override", r"\b(identity|user) overrides?\b|\boverrides? for (a |one )?(user|identity)\b"),
    ("segment_override", r"\boverrides?\b"),
    ("variation", r"\bvariations?\b|\bvariants?\b|\b(% |percent(age)? )?split\b"),
    ("segment", r"\bsegments?\b|\baudiences?\b"),
    ("environment", r"\b(new|create[sd]?|add(s|ed)?) (an? )?environments?\b|\benvironment settings\b"),
    ("flag", r"\bflags?\b|\bfeatures?\b"),
]
ACTION_WORDS: list[tuple[str, str]] = [
    ("deleted", r"\b(delete[sd]?|deleting|remove[sd]?|removing|archive[sd]?)\b"),
    ("created", r"\b(create[sd]?|creating|add(s|ed)?|adding|new)\b"),
    ("locked_out", r"\block(ed)?[ -]?out\b"),
    ("login_failed", r"\bfail(s|ed)? to (log|sign) ?in\b|\bfailed (log|sign) ?ins?\b"),
    ("approved", r"\bapprove[sd]?\b"),
    ("committed", r"\bcommit(s|ted)?\b"),
    ("published", r"\bpublish(es|ed)?\b"),
    ("updated", r"\b(edit(s|ed)?|editing|update[sd]?|updating|change[sd]?|changing|modif(y|ies|ied))\b"),
]
EXPERIMENT_STATES = {"started": r"\bstart(s|ed)?\b", "paused": r"\bpause[sd]?\b", "completed": r"\b(end(s|ed)?|complete[sd]?|finish(es|ed)?)\b"}
NUMBERS = re.compile(r"\b(result|winner|lift|chance|exposure|conversion|significan|how .* doing)", re.I)   # → a polled read, not an event


STALE = re.compile(r"\b(stale|unused|dead|abandoned|forgotten)\b.*\bflags?\b|\bflags?\b.*\b(goes|go|gone|become|becomes|are|is|get|gets) "
                   r"(stale|unused|dead)|\bnobody (reads|uses|evaluates)\b|\bno (app|one) (reads|uses)\b")


WINNER = re.compile(r"\bexperiments?\b.*\b(winner|wins|won|clear(ly)? (better|best)|underperform\w*|loser|losing)\b|"
                    r"\b(winner|winning|losing|underperforming) (variant|variation)s?\b|"
                    r"\b(variant|variation)s?\b.*\b(underperform\w*|losing|loses|lost|wins|winner|clear(ly)? (better|worse|best))\b")


def compile_words(words: str, flags: list[str], segments: list[str], people: dict[str, dict]) -> dict | None:
    low = words.lower()
    if WINNER.search(low) and not re.search(r"\bresults? of\b", low):    # any experiment that gets a clear winner
        m = re.search(r"(\d{2})\s*%", low)
        return {"read": "fs:experiment_winners", "threshold": int(m.group(1)) / 100 if m else 0.95}
    named = [f for f in flags if re.search(rf"\b{re.escape(f.lower())}\b", low)]
    one_flag_unread = len(named) == 1 and re.search(r"\b(no|zero|0) (app )?reads?\b|\bstops? being (read|used|evaluated)\b|"
                                                    r"\bnobody (reads|uses)\b|\bno longer (read|used)\b", low)
    if STALE.search(low) or one_flag_unread:      # a polled read: Flagsmith's lifecycle, reads, overrides, tags
        m = re.search(r"\b(\d+)\s*days?\b", low) if one_flag_unread else \
            re.search(r"\b(?:no reads?|unused|not read|nobody reads? it)\s+(?:in|for)\s+(\d+)\s*days?", low)
        out = {"read": "fs:stale_flags", "days": int(m.group(1)) if m else 7}
        if one_flag_unread:
            out["flag"] = named[0]                # "tell me when legacy_search_v1 has no reads for 3 days"
        return out
    if NUMBERS.search(low):
        return None                                   # experiment results etc. change without events
    named_flags = [f for f in flags if re.search(rf"\b{re.escape(f.lower())}\b", low) or f.replace("_", " ").lower() in low]
    named_segs = [s for s in segments if s.lower() in low]
    kinds = [k for k, pat in KIND_WORDS if re.search(pat, low)]
    listed = len(kinds) > 1 and re.search(r"\b(and|or)\b|,", low)      # "segments and flags being deleted"
    if "flag" in kinds and len(kinds) > 1 and not listed:
        kinds.remove("flag")                          # "override on a flag", "flag health": the specific kind wins
    if not kinds and named_flags:
        kinds = ["flag_state"]
    if not kinds and named_segs:
        kinds = ["segment"]
    if "segment" in kinds and named_flags and not named_segs and len(kinds) == 1:
        kinds = ["segment_override"]                  # "new_checkout's segment rules" is about the flag's override
    author = _author(low, people)
    if not kinds and author:                          # "tell me if Smith changes anything"
        return {"kinds": [], "author": author}
    if not kinds or (len(kinds) > 1 and not listed):
        return None                                   # nothing, or several readings: let the model decide
    kind = kinds[0]
    spec: dict = {"kinds": list(kinds)}
    bare = re.sub(r"\bchange requests?\b|\bphased rollouts?\b|\brelease pipelines?\b", " ", low)   # names that contain action words
    acts = [a for a, pat in ACTION_WORDS if re.search(pat, bare)]
    if "flag" in spec["kinds"]:
        rest = [k for k in spec["kinds"] if k != "flag"]
        if re.search(r"\b(turn(s|ed)?|switch(es|ed)?|toggle[sd]?)\b(\s+\S+){0,3}?\s+(on|off)\b|\btoggle[sd]?\b|\b(enable|disable)[sd]?\b|\bvalue\b", low):
            spec["kinds"], acts = rest + ["flag_state"], []      # on/off and values live in environments
        elif not set(acts) & {"created", "deleted"}:
            # what people call "a flag changing": its definition, its on/off and value, its overrides and its split
            spec["kinds"] = rest + ["flag", "flag_state", "segment_override", "variation"]
    if kind == "health":
        spec["status"] = "healthy" if re.search(r"\b(recover|healthy again|back to healthy)\b", low) and "unhealthy" not in low else "unhealthy"
        acts = []
    elif kind == "auth":
        acts = [a for a in acts if a in ("locked_out", "login_failed")] or (["logged_in"] if re.search(r"\b(log|sign)(s|ged|ed)? ?in\b", low) else [])
    elif kind == "experiment":
        acts = [s for s, pat in EXPERIMENT_STATES.items() if re.search(pat, low)] + [a for a in acts if a in ("created", "deleted")]
    elif kind == "segment" and acts == ["updated"]:
        acts = ["updated"]
    if acts and kind not in ("health",):
        spec["actions"] = sorted(set(acts))
    if named_flags[:1] and kind not in ("segment", "auth", "metric", "warehouse"):
        spec["feature"] = named_flags[0]
    if named_segs[:1] and kind in ("segment", "segment_override", "variation"):
        spec["segment"] = named_segs[0]
    env = fs.env_from_text(low)
    if env and kind not in ("flag", "segment", "auth", "release_pipeline", "metric", "dependency"):
        spec["environment"] = env
    if author:
        spec["author"] = author
    if re.search(r"\b(anyone else|someone else|other than me|not me|except me)\b", low):
        spec["not_me"] = True
    return spec


def _author(low: str, people: dict[str, dict]) -> str | None:
    """A teammate named as the one making changes: "by smith", "if smith changes…"."""
    for k, p in people.items():
        first = (p.get("name") or "").split(" ")[0].lower()
        for n in {k.lower(), first} - {""}:
            if re.search(rf"\bby {re.escape(n)}\b|\b(if|when|whenever) {re.escape(n)} (change|edit|delete|create|turn|touch|update)", low):
                return p.get("email")
    return None
