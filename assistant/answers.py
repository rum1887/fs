"""Short, direct answers and conversation follow-ups.

- "is dark mode on in prod?"          -> "No. dark_mode is off in Production."  (not a full report)
- "what about dev?" / "and in prod?"  -> the last question again, other environment
- "turn the second one on"            -> the second flag from the list I just showed you
- "turn it off"                       -> the flag we were just talking about
- "is new_checkout safe to roll out?" -> state + Harbor checkout numbers + recent changes -> one verdict
"""
from __future__ import annotations

import re
import time

from . import changes, flagsmith as fs, store, team
from .config import CONTEXT as CONTEXT_CFG

# per person: what we were just talking about
CONTEXT: dict[str, dict] = {}
GENERIC = {"new", "v1", "v2", "legacy", "2024", "2025", "2026", "flag", "the", "feature", "old"}
ORDINALS = {"first": 0, "1st": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2, "fourth": 3, "4th": 3, "fifth": 4, "5th": 4, "last": -1}
QUESTION = re.compile(r"^\W*(is|are|was|were|what'?s|whats|what|which|does|do|did|has|have|how|when|where)\b", re.I)
SAFETY = re.compile(r"\b(safe|ready|risky?|ok(ay)?|good idea|should (i|we))\b.*\b(roll ?out|ship|launch|turn (it )?on|enable|release|go live)\b|"
                    r"\b(roll ?out|ship|launch|release)\b.*\b(safe|ready|risky?)\b", re.I)


def env_in(text: str) -> str | None:
    return fs.env_from_text(text)


def find_flags(text: str, names: list[str]) -> list[str]:
    """Flags a sentence refers to: exact names first, then 'dark mode' -> dark_mode, 'checkout' -> new_checkout."""
    low = text.lower()
    exact = [n for n in names if n in low or n.replace("_", " ") in low]
    if exact:
        return exact
    words = set(re.findall(r"[a-z0-9]+", low))
    hits = []
    for n in names:
        parts = [p for p in n.split("_") if p not in GENERIC]
        if parts and any(p in words or p + "s" in words for p in parts):
            hits.append(n)
    return hits


def canonical(text: str, names: list[str]) -> str:
    """'turn dark mode on' -> 'turn dark_mode on' when exactly one flag fits, so the fast rules understand it."""
    if any(n in text.lower() for n in names):
        return text
    hits = find_flags(text, names)
    if len(hits) != 1:
        return text
    name = hits[0]
    parts = [p for p in name.split("_") if p not in GENERIC]
    # replace the longest run of words that names the flag ("dark mode", "the checkout thing" stays as is)
    for phrase in (" ".join(name.split("_")), " ".join(parts), *parts):
        m = re.search(rf"\b{re.escape(phrase)}s?\b", text, re.I)
        if m:
            return text[:m.start()] + name + text[m.end():]
    return text


def remember(me: str, **kw):
    CONTEXT.setdefault(me, {}).update({k: v for k, v in kw.items() if v is not None}, ts=time.time())


def followup(me: str, text: str, names: list[str]) -> str:
    """Rewrite a follow-up into a full request using what we were just talking about. Returns text unchanged otherwise."""
    ctx = CONTEXT.get(me)
    if not ctx or time.time() - ctx["ts"] > CONTEXT_CFG["followup_minutes"] * 60:
        return text
    low = text.lower().strip()
    # "what about prod?" / "and in dev?" / "same for production"
    m = re.fullmatch(r"\W*(what about|how about|and|same for|same in|now)\s+(in\s+)?(the\s+)?(prod|production|live|dev|development|staging)\W*", low)
    if m and ctx.get("text"):
        new_env = env_in(m.group(4))
        old = ctx["text"]
        swapped = re.sub(r"\b(prod|production|live|dev|development|staging)\b", m.group(4), old, flags=re.I)
        return swapped if swapped != old else f"{old} in {new_env}"
    # "the second one", "the last one", "it", "that one", "that flag"
    out = text
    m = re.search(r"\bthe\s+(first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th|last)(\s+(one|flag))?\b", low)
    if m and ctx.get("list"):
        i = ORDINALS[m.group(1)]
        if -len(ctx["list"]) <= i < len(ctx["list"]):
            out = out[:m.start()] + ctx["list"][i] + out[m.end():]
    elif ctx.get("flag") and not find_flags(low, names):
        out = re.sub(r"\b(it|that one|this one|that flag|this flag|that|this)\b", ctx["flag"], out, count=1, flags=re.I)
    if out != text and not env_in(out) and ctx.get("env") and re.search(r"\b(turn|switch|set|enable|disable|flip|watch|roll)\b", low):
        out += f" in {ctx['env']}"
    return out


def is_question(text: str) -> bool:
    return bool(QUESTION.match(text)) and not re.search(r"\b(can you|could you|please)\b", text, re.I)


async def flag_question(me: str, token: str, text: str, names: list[str]) -> str | None:
    """A direct answer about one flag, or None if the question isn't about a single flag."""
    hits = find_flags(text, names)
    if len(hits) != 1:
        return None
    name, low = hits[0], text.lower()
    envs = [env_in(text)] if env_in(text) else list(fs.ENVS)
    rows = {e: await fs.flag(token, e, name) for e in envs}
    labels = await fs.tag_labels(token)
    for f in rows.values():
        f["tag_labels"] = [labels.get(t) for t in f.get("tags", []) if labels.get(t)]
    remember(me, flag=name, env=envs[0] if len(envs) == 1 else None, text=text)

    def state(f):
        s = "on" if f["enabled"] else "off"
        return s + (f" with value “{f['value']}”" if f["value"] not in (None, "") else "")

    def extras(f):
        bits = []
        if f["segment_overrides"]:
            bits.append("its own setting for " + ", ".join(o["segment"] or f"segment {o['segment_id']}" for o in f["segment_overrides"]))
        if f.get("lifecycle"):
            bits.append(f"Flagsmith marks it {f['lifecycle']}")
        if f.get("tag_labels"):
            bits.append("tagged " + ", ".join(f["tag_labels"]))
        return (" (" + "; ".join(bits) + ")") if bits else ""

    asks_on = re.search(r"\b(on|enabled|live|active)\b", low) and not re.search(r"\b(value|set to)\b", low)
    asks_off = re.search(r"\b(off|disabled)\b", low)
    if len(envs) == 1:
        f = rows[envs[0]]
        lead = ""
        if asks_on or asks_off:
            want_on = bool(asks_on)
            lead = ("Yes. " if f["enabled"] == want_on else "No. ")
        return f"{lead}{name} is {state(f)} in {envs[0]}{extras(f)}."
    lines = [f"• {e}: {state(f)}{extras(f)}" for e, f in rows.items()]
    return f"{name}:\n" + "\n".join(lines)


async def safety(me: str, token: str, text: str, names: list[str]) -> str:
    """'Is X safe to roll out?' -> one verdict with the evidence behind it."""
    hits = find_flags(text, names)
    if len(hits) != 1:
        return ("Which flag do you mean?\n⟨options:" + "|".join(hits or names) + "⟩")
    name = hits[0]
    env = env_in(text) or fs.prod()
    remember(me, flag=name, env=env, text=text)
    f = await fs.flag(token, env, name)
    evidence, worries = [], []
    evidence.append(f"Now: {'on' if f['enabled'] else 'off'}" + (f" (“{f['value']}”)" if f["value"] not in (None, "") else "")
                    + f" in {env}" + (f", with its own setting for {', '.join(o['segment'] or '?' for o in f['segment_overrides'])}"
                                       if f["segment_overrides"] else ""))
    healthy, metric = True, None
    for e in dict.fromkeys((fs.dev(), env)):      # Flagsmith Feature Health, per environment
        h = await fs.health(token, name, e)
        if not h:
            evidence.append(f"Health in {e}: no reports in Flagsmith yet")
            worries.append(f"no health data for {e}")
        else:
            evidence.append(f"Health in {e} (Flagsmith): {h['status']}: {h['reason']}")
            if h["status"] == "unhealthy":
                healthy, metric = False, f"Flagsmith reports it unhealthy in {e}: {h['reason']}"
                worries.append(f"unhealthy in {e}")
    evidence.append("Reach: " + await changes._reach(token, env, f["id"]))
    since = time.time() - 7 * 86400
    with store.conn() as c:
        recent = [dict(r) for r in c.execute("SELECT * FROM cards WHERE status='executed' AND updated>=? ORDER BY updated DESC", (since,))]
        waiting = [dict(r) for r in c.execute("SELECT * FROM cards WHERE status IN ('proposed','sent')")]
    import json as _j
    recent = [r for r in recent if _j.loads(r["spec"]).get("flag") == name]
    waiting = [r for r in waiting if _j.loads(r["spec"]).get("flag") == name]
    if recent:
        evidence.append("Changed recently: " + "; ".join(f"{r['summary']} by {team.first(r['decided_by'] or r['owner'])}" for r in recent[:3]))
    if waiting:
        worries.append(f"{len(waiting)} request(s) for this flag still open")
    oncall = [team.first(k) for k in team.on_call_now() if team.PEOPLE.get(k, {}).get("role") == "sre"]
    evidence.append("On call to approve or roll back: " + (", ".join(oncall) or "nobody right now"))
    if not oncall:
        worries.append("no SRE on call right now")

    if not healthy:
        verdict = f"Not yet. {metric}."
    elif worries:
        verdict = "Probably, but carefully: " + "; ".join(worries) + "."
    else:
        verdict = "Looks safe."
    how = (f"\nSafest way: “roll out {name} in {env.lower()}: staff, then beta testers, then everyone, 1 hour apart”. "
           "I check the numbers before each step and pause if they drop.") if healthy else ""
    return verdict + "\n" + "\n".join(f"• {e}" for e in evidence) + how
