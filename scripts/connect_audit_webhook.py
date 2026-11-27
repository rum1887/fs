"""Connect Flagsmith's change feed to fs, once per organisation (needs an organisation admin).

Flagsmith sends every audit record (every change of every kind) to organisation webhooks as AUDIT_LOG_CREATED,
on every plan including the free open-source build. This adds one such webhook pointing at the fs agent,
signed with the same secret as the environment webhooks. Safe to run again: it won't add a second one.

    .venv/bin/python scripts/connect_audit_webhook.py            # add it
    .venv/bin/python scripts/connect_audit_webhook.py --remove   # take it out again
"""
from __future__ import annotations

import sys

from flagsmith_extras import API, CFG, HOOK_URL, admin, ok

ORG = CFG["ORGANISATION_ID"]


def main() -> None:
    c = admin()
    hooks = ok(c.get(f"/organisations/{ORG}/webhooks/"), "list organisation webhooks")
    hooks = hooks.get("results", hooks) if isinstance(hooks, dict) else hooks
    mine = [h for h in hooks if h.get("url") == HOOK_URL]
    if "--remove" in sys.argv:
        for h in mine:
            ok(c.delete(f"/organisations/{ORG}/webhooks/{h['id']}/"), "remove webhook")
        print(f"Removed {len(mine)} fs change-feed webhook(s).")
        return
    if mine:
        print(f"Already connected: organisation {ORG} sends its change feed to {HOOK_URL}.")
        return
    ok(c.post(f"/organisations/{ORG}/webhooks/", json={"name": "fs change feed", "url": HOOK_URL, "enabled": True,
                                                         "secret": CFG.get("WEBHOOK_SECRET", "")}), "add webhook")
    print(f"Connected: every change in organisation {ORG} now goes to {HOOK_URL} (signed). API: {API}")


if __name__ == "__main__":
    main()
