# Delete stale flags in Flagsmith and in code

**The problem:** flags nobody reads any more pile up in Flagsmith and in the code. Deleting the flag in Flagsmith
first breaks every app still running the old code; deleting it in code alone leaves clutter (and a flag someone
might flip by mistake).

**The rule this recipe enforces:** code first, flag last, and a person approves every change.

## 1. Watch for stale flags
```bash
fs watch "tell me when a flag goes stale, until I say stop"
```
`fs` checks Flagsmith's own data every few minutes: its lifecycle stage, how many times apps read each flag
(evaluation analytics), overrides, and tags. Flags tagged `permanent` (kill switches, config) are never reported.
Each flag is reported once, when it first looks stale:

> 🔔 legacy_search_v1 looks stale · no app read it in 7 days · off everywhere, no overrides

## 2. Remove it from the code (VS Code)
On the alert, click **Clean up in code** (or right-click the flag name → *fs: Clean up this flag*):
- every use of the flag in the workspace is listed
- `fs` writes a brief from Flagsmith's live state, e.g. *"OFF for everyone in Production, so keep the OFF path,
  delete the check, its default and test mocks"*, and hands it to Copilot (or copy it to Claude Code)
- review the diff, then **fs: Open PR for this clean-up**: it types the `git` + `gh pr create` command for you to run

## 3. Archive the flag once apps stop reading it
After the PR, fs asks *"Archive legacy_search_v1 once apps stop reading it?"*, which is this watch:
```bash
fs watch "tell me when legacy_search_v1 has no reads for 3 days, until I say stop"
```
When it fires, click **Archive in Flagsmith** (or `fs do "archive legacy_search_v1"`) and approve the card.
Archiving can be undone; delete later if you want it gone for good:
```bash
fs do "delete legacy_search_v1"      # asks you to type the name; if you can't delete flags, it goes to someone who can
fs approvals                          # (the approver) see the request
fs approve 23                         # runs with the approver's access, for that card only
```

## What you get
Clean code, a clean Flagsmith project, and an audit trail of who approved what. Nothing was deleted while an app
still depended on it.
