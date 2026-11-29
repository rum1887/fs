"""Setting up a watch in conversation: understand "tell me if anyone changes new_checkout in Production", ask for
what's missing (which flag, which environment, for how long), then hand it to the watch engine (`watch/`), which
stores and checks every watch the same way.

    "tell me if anyone changes new_checkout in Production"
    "alert me when dark_mode turns on in prod"
    "let me know if free_shipping_banner changes value in dev"
"""
from __future__ import annotations

import re
import time

from . import flagsmith as fs, store
from .watch import engine, polled

DURATION_OPTIONS = ["Until end of today", "Next 2 days", "Next week", "Until I say stop"]


def parse_duration(text: str, tz) -> tuple[bool, float | None, str]:
    """(found, expires_ts or None for 'until stopped', label). Only what the user said; nothing is assumed."""
    import datetime as dt
    low = text.lower()
    now = dt.datetime.now(tz)
    if re.search(r"until i (say )?stop|until (it'?s )?stopped|until it (ends|finishes|completes)|forever|indefinitely|no end", low):
        return True, None, "until you stop it"
    m = re.search(r"\b(?:for|next|over)\s+(?:the\s+)?(?:next\s+)?(\d+|a|an|one|two|three)\s*(min(?:ute)?s?|hours?|hrs?|days?|weeks?)\b", low) or \
        re.search(r"\bnext\s+(\d+)\s*(min(?:ute)?s?|hours?|days?|weeks?)\b", low) or \
        re.fullmatch(r"\W*(\d+|a|an|one|two|three)\s*(min(?:ute)?s?|hours?|hrs?|days?|weeks?)\W*", low)   # a bare answer: "2 days"
    if m:
        n = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3}.get(m.group(1), None) or int(m.group(1))
        unit = m.group(2)
        delta = dt.timedelta(minutes=n) if unit.startswith("min") else dt.timedelta(hours=n) if unit.startswith("h") else \
            dt.timedelta(weeks=n) if unit.startswith("w") else dt.timedelta(days=n)
        end = now + delta
        return True, end.timestamp(), f"until {end.strftime('%a %d %b %H:%M')}"
    if re.search(r"\b(today|end of (the )?day|until tonight)\b", low):
        end = now.replace(hour=23, minute=59, second=0)
        return True, end.timestamp(), "until the end of today"
    if re.search(r"\b(this week|next week|a week)\b", low):
        end = now + dt.timedelta(days=7)
        return True, end.timestamp(), f"until {end.strftime('%a %d %b')}"
    m = re.search(r"\buntil\s+(monday|tuesday|wednesday|thursday|friday|saturday|sunday|tomorrow)\b", low)
    if m:
        days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
        ahead = 1 if m.group(1) == "tomorrow" else ((days.index(m.group(1)) - now.weekday()) % 7 or 7)
        end = (now + dt.timedelta(days=ahead)).replace(hour=23, minute=59, second=0)
        return True, end.timestamp(), f"until {end.strftime('%a %d %b')}"
    return False, None, ""


def say(owner: str, text: str):
    store.add_message(owner, "self", "assistant", text)


def describe(w: dict) -> str:
    return polled.flag_label(w["flag"], w["env"], w.get("condition") or "any")


def parse(text: str, names: list[str]) -> dict | None:
    low = text.lower()
    if not re.search(r"\b(tell|notify|alert|ping|let)\b.*\b(me|us)\b|\bwatch\b|\bkeep an eye\b|\bwhen(ever)?\b.*\b(changes?|turns?|flips?)\b", low):
        return None
    flag = next((n for n in names if n in low or n.replace("_", " ") in low), None)
    if not flag:
        words = set(re.findall(r"[a-z]{4,}", low))
        cands = [n for n in names if words & set(n.split("_"))]
        flag = cands[0] if len(cands) == 1 else ("?" + "|".join(cands or names))
    env = fs.env_from_text(low)
    cond = "on" if re.search(r"\b(turns?|goes|switch\w*|flips?) on\b|\benabled?\b", low) else \
           "off" if re.search(r"\b(turns?|goes|switch\w*|flips?) off\b|\bdisabled?\b", low) else \
           "value" if re.search(r"\bvalue\b|\btext\b", low) else "any"
    return {"kind": "flag", "flag": flag, "env": env, "condition": cond}


async def create(owner: str, token: str, w: dict, text: str) -> str:
    return await polled.create_flag(owner, token, w["flag"], w["env"], w.get("condition") or "any", w.get("expires"),
                                    w.get("until") or "until you stop it", text)


async def handle(owner: str, token: str, perms: dict, text: str) -> None:
    low = text.lower()
    m = re.search(r"(?:stop|cancel|end)\s+watch\w*\s*#?(e?\d+)", low)
    if m:
        from . import preapproved
        ok = engine.stop(owner, m.group(1))
        if ok:
            preapproved.revoke_for_watch(owner, str(engine.parse_id(m.group(1))))
        say(owner, f"Stopped watching #{engine.parse_id(m.group(1))}." if ok else "No such watch.")
        return
    if re.search(r"(what|which|list|show|my)\b.*\bwatch", low):
        ws = engine.active(owner)
        say(owner, "Watching:\n" + "\n".join(f"#{w['id']} {w['label']}" + (time.strftime(" · until %a %d %b %H:%M", time.localtime(w["expires"])) if w["expires"] else " · until you stop it")
                                         + (f" · fired {w['fired']}×" if w["fired"] else "") for w in ws)
            if ws else "Nothing is being watched. Try “tell me if anyone changes new_checkout in Production”.")
        return
    if re.search(r"\b(ask(s|ed)? me|approv|request(s)? (for|to) me|waiting (for|on) me)\b", low):
        say(owner, "Requests for your approval always reach you, no watch needed: a notification, `fs approvals`, and VS Code.")
        return
    names = [f["name"] for f in await fs.flags(token, fs.prod())]
    w = parse(text, names)
    if not w:
        if not re.search(r"\b(watch|notify|alert|keep an eye|tell me|let me know|ping)\b", low):
            say(owner, "That doesn't look like something to watch. Try “tell me if anyone changes new_checkout in Production today”.")
            return
        say(owner, "What should I watch? For example “tell me if anyone changes new_checkout in Production”.")
        return
    if w["kind"] == "flag" and w["flag"].startswith("?"):
        say(owner, "Which flag should I watch?\n⟨options:" + w["flag"][1:] + "⟩")
        PENDING[owner] = {"text": text, "w": w, "missing": "flag"}
        return
    if w["kind"] == "flag" and not w["env"]:
        say(owner, f"Watch {w['flag']} in which environment?\n⟨options:Development|Production⟩")
        PENDING[owner] = {"text": text, "w": w, "missing": "env"}
        return
    await finish(owner, token, w, text)


async def finish(owner: str, token: str, w: dict, text: str):
    """Last step: how long? Ask if the user didn't say."""
    from . import scheduler
    found, exp, label = parse_duration(text, scheduler.tz_of(owner))
    if not found:
        PENDING[owner] = {"text": text, "w": w, "missing": "duration"}
        say(owner, f"For how long should I watch {describe(w)}?\n⟨options:{'|'.join(DURATION_OPTIONS)}⟩")
        return
    say(owner, await create(owner, token, w | {"expires": exp, "until": label}, text))


PENDING: dict[str, dict] = {}


async def answer(owner: str, token: str, text: str) -> bool:
    """A reply to a question the Watcher agent asked."""
    st = PENDING.pop(owner, None)
    if not st:
        return False
    w, a = st["w"], text.strip()
    if st["missing"] == "flag":
        if not re.fullmatch(r"[a-z0-9_]+", a.lower()):
            return False
        w["flag"] = a.lower()
        if not w["env"]:
            PENDING[owner] = {**st, "w": w, "missing": "env"}
            say(owner, f"Watch {w['flag']} in which environment?\n⟨options:Development|Production⟩")
            return True
    elif st["missing"] == "env":
        env = fs.env_alias(a)
        if not env:
            return False          # not an answer to the question: the agent handles it as a new request
        w["env"] = env
    elif st["missing"] == "duration":
        from . import scheduler
        found, exp, label = parse_duration(a.replace("Next", "for the next").replace("Until end of today", "today"), scheduler.tz_of(owner))
        if not found:
            return False
        say(owner, await create(owner, token, w | {"expires": exp, "until": label}, st["text"]))
        return True
    await finish(owner, token, w, st["text"])
    return True
