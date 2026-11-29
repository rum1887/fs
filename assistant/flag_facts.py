"""Facts about flags for answers: which flag a sentence means, and "is it safe to roll out?" from Flagsmith's own data
(live state, Feature Health, reach, recent changes, open requests, who's on call)."""
from __future__ import annotations

import re
import time

from . import changes, flagsmith as fs, store, team

GENERIC = {"new", "v1", "v2", "legacy", "2024", "2025", "2026", "flag", "the", "feature", "old"}
ORDINALS = {"first": 0, "1st": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2, "fourth": 3, "4th": 3, "fifth": 4, "5th": 4, "last": -1}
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



async def safety(me: str, token: str, text: str, names: list[str]) -> str:
    """'Is X safe to roll out?' -> one verdict with the evidence behind it."""
    hits = find_flags(text, names)
    if len(hits) != 1:
        return ("Which flag do you mean?\n⟨options:" + "|".join(hits or names) + "⟩")
    name = hits[0]
    env = env_in(text) or fs.prod()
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
