"""What each person's agent is doing right now, shown live in the chat instead of typing dots."""
STATUS: dict[str, str] = {}

LABELS = {
    "snapshot": "Reading your flags in Flagsmith", "get_flags": "Reading flags", "get_flag": "Looking at {flag}",
    "propose_change": "Preparing a card for {flag}", "schedule": "Planning when to run it", "watch": "Setting up a watch",
    "guard": "Setting up a guardrail", "rollout": "Planning the rollout", "check_safety": "Checking whether {flag} is safe",
    "find_stale_flags": "Checking every flag for staleness", "team": "Looking at the team",
    "who_can_approve": "Finding who can approve", "message_teammate": "Messaging {person}", "manage": "Looking at your {kind}",
    "after_approval": "Saving a follow-up", "remember": "Remembering that", "directory": "Checking the company directory",
    "reassign_request": "Passing the request to {person}", "search_flagsmith_tools": "Searching Flagsmith's tools",
    "flagsmith": "Calling Flagsmith ({tool})", "thinking": "Thinking",
}


def label(name: str, args: dict | None = None) -> str:
    text = LABELS.get(name, name.replace("_", " ").capitalize())
    try:
        return text.format(**{k: v for k, v in (args or {}).items() if isinstance(v, (str, int))} | {"flag": (args or {}).get("flag", "the flag"),
                           "person": (args or {}).get("person", "them"), "kind": (args or {}).get("kind", "items"),
                           "tool": (args or {}).get("tool", "a tool")})
    except (KeyError, IndexError):
        return text


def set(person: str, text: str | None) -> None:   # noqa: A001
    if text:
        STATUS[person] = text
    else:
        STATUS.pop(person, None)
