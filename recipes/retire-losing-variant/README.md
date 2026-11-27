# Retire the losing variant of an experiment

**The problem:** the experiment ended long ago, the winner is obvious in the results, but both code paths are
still in the app, and the flag still splits traffic.

## 1. Watch for a winner
```bash
fs watch "tell me when an experiment has a winner, until I say stop"
```
`fs` reads Flagsmith's experiment results for every running experiment you can see and tells you once a variation
has at least a 95% chance to be best (Flagsmith's own numbers; change it with "…has a winner at 90%"):

> 🔔 checkout test: one_page is the likely winner (97% chance to be best) · metric purchase_completed, lift +8.1%

Results need your app to identify users and send events (Flagsmith SDK with events enabled), and at least 50 users per
variation. Until then, fs says there's no data yet instead of guessing.

## 2. Roll out the winner
Click **Roll out winner** on the alert (or):
```bash
fs do "set new_checkout to one_page for everyone in Production"
```
It's a card: you see exactly what changes and approve it. If you can't change Production, it goes to someone who can.

## 3. Remove the losing code path
**Clean up in code** on the same alert: the brief says *keep the one_page path*, your coding agent removes the
check and the control branch, and **Open PR** ships it. Then use the stale-flags recipe to archive the flag once
apps stop reading it.

## What you get
The decision is made by the data, the change by a person, and the code catches up the same day.
