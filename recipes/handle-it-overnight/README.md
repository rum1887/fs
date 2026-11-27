# Handle it overnight

**The problem:** the things that need a flag flipped rarely happen at a convenient time. A rollout looks fine at 6pm and
starts failing at 2am; a cleanup is safe to finish on Saturday, once traffic has moved. Usually that means someone
on call gets woken up, or someone stays late "just in case", to make a change everyone already agreed on.

**The idea:** agree on the change *before* you leave, write down exactly when it should happen, and let `fs` watch for
it. The decision stays with people; only the timing is handed over, and only for as long as you say.

## 1. Before you leave: a watch with a pre-approved action
```bash
fs watch "if new_checkout goes unhealthy in production, turn it off, pre-approved until tonight"
```
`fs` creates the watch (Flagsmith's Feature Health, instant) and a card that says exactly what will run:

> pre-approve: turn new_checkout off in Production, when watch #e9 fires · valid until Fri 23:59 · at most 1 time

If you can change Production, you approve it there and then. If you can't, it goes to someone who can: they get a
notification and approve it with `fs approve 31` (or **Approve** in VS Code), and it will run with *their* access.

## 2. Overnight: it happens, or it doesn't
- **The check fails inside the window:** `fs` turns the flag off, once, as the approver, and tells both of you:
  > 🔔 Done automatically: new_checkout: turn off for everyone in Production · pre-approved by Smith Rollbackson, valid until Fri 23:59
- **It fires after the window:** nothing runs. You get the alert and the exact `fs do` to run when you're back.
- **Nothing happens:** nothing runs, and the pre-approval simply expires.

Access is checked again at the moment it runs: if the approver lost access to Production in the meantime, it doesn't
run and you're told why.

## 3. The same pattern for slow, safe cleanups
```bash
fs watch "when legacy_search_v1 has no reads for 3 days, archive it, pre-approved for 2 days"
```
Archive, not delete: deletes can't be pre-approved, because they can't be undone.

## Keeping it under control
```bash
fs watches          # what's armed, by whom, until when
fs revoke 31        # disarm it (the watch still alerts you)
fs stop e9          # stop the watch and disarm its action
```

## What you get
Changes that were agreed in daylight happen at the right moment, with an audit trail of who approved what and when it
ran, and nobody's phone goes off for a decision that was already made.
