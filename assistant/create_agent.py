"""Creating flags, in conversation (runs as the Change agent, which may call create_feature).

    "create a flag called summer_sale_banner"      -> card
    "add a new flag for the summer sale banner"     -> suggests summer_sale_banner, asks to confirm
    "can u create a new flag for me?"               -> asks what it's for / its name
A new flag always starts off in every environment, so creating it changes nothing for customers.
"""
from __future__ import annotations

import re

from . import brain, flagsmith as fs, store

PENDING: dict[str, dict] = {}     # owner -> {"description": ...} while we wait for a name
STOP = {"a", "an", "the", "new", "flag", "feature", "for", "to", "that", "which", "me", "my", "our", "us", "please", "can", "you", "u",
        "create", "add", "make", "set", "up", "i", "want", "would", "like", "we", "need", "it", "called", "named", "toggle"}
say = lambda me, t: store.add_message(me, "self", "assistant", t)


def is_create(text: str) -> bool:
    return bool(re.search(r"\b(create|add|make|set up|new)\b.{0,40}\b(flags?|feature|toggle)\b|\bnew (feature )?flag\b", text, re.I))


def parse(text: str, names: list[str]) -> tuple[str | None, str]:
    low = text.strip().rstrip("?.!")
    m = re.search(r"[\"'“‘`]([A-Za-z][\w\- ]{1,59})[\"'”’`]", low) or re.search(r"\b(?:called|named|name it|name)\s+([A-Za-z][\w\-]{1,59})", low, re.I)
    name = m.group(1) if m else next((w for w in re.findall(r"\b[a-z][a-z0-9]*_[a-z0-9_]+\b", low.lower()) if w not in names), None)
    d = re.search(r"\b(?:for|to|that|which)\s+(?!me\b|us\b)(.+)$", low, re.I)
    desc = d.group(1).strip() if d else ""
    if name and desc.lower().startswith(name.lower()):
        desc = ""
    return (re.sub(r"[^a-z0-9_]+", "_", name.lower()).strip("_") if name else None), desc


def slug(desc: str) -> str | None:
    words = [w for w in re.findall(r"[a-z0-9]+", desc.lower()) if w not in STOP][:4]
    return "_".join(words) if words else None


async def propose(me, token, perms, name, desc):
    r = await brain.propose(me, token, perms, {"action": "create", "flag": name, "description": desc})
    say(me, r.get("say") or r.get("error") or "")


async def handle(me: str, token: str, perms: dict, text: str) -> None:
    names = [f["name"] for f in await fs.flags(token, fs.prod())]
    name, desc = parse(text, names)
    if name:
        await propose(me, token, perms, name, desc)
        return
    if desc and (s := slug(desc)):
        PENDING[me] = {"description": desc, "suggested": s}
        say(me, f"I'd call it {s}. It starts off everywhere, so nothing changes for customers until someone turns it on.\n"
                f"⟨options:Create {s}|Use a different name⟩")
        return
    PENDING[me] = {"description": ""}
    say(me, "Sure. What should the new flag do, or what should it be called? For example “a banner for the summer sale” "
            "or “summer_sale_banner”. It starts off everywhere.")


async def answer(me: str, token: str, perms: dict, text: str) -> bool:
    """A reply to a question the create flow asked. False if it isn't one (the message is routed normally)."""
    st = PENDING.get(me)
    if not st:
        return False
    a = text.strip()
    if a.lower().startswith("create ") and st.get("suggested") and a.split()[-1] == st["suggested"]:
        PENDING.pop(me)
        await propose(me, token, perms, st["suggested"], st["description"])
        return True
    if a.lower() == "use a different name":
        st.pop("suggested", None)
        say(me, "What should it be called? Lowercase with underscores, like summer_sale_banner.")
        return True
    if re.fullmatch(r"[A-Za-z][\w\-]{1,59}", a):              # a bare name
        PENDING.pop(me)
        await propose(me, token, perms, re.sub(r"[^a-z0-9_]+", "_", a.lower()), st["description"])
        return True
    if len(a.split()) <= 12 and not re.search(r"\b(turn|show|watch|schedule|roll|who|cancel|never ?mind|stop)\b", a, re.I):
        PENDING.pop(me)                                          # a description: suggest a name from it
        await handle(me, token, perms, f"create a flag for {a}")
        return True
    PENDING.pop(me)
    return False
