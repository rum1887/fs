# fs: an always-on personal agent for Flagsmith

`fs` is a CLI-native agent that watches Flagsmith for you, and can act on what it sees. Tell it in plain words what you
care about. It runs in the background, and the moment it happens it tells you **who** did it and **what changed**, in
your terminal, as a desktop notification and in VS Code. Give it an action that someone approved up front, valid for
a window you choose, and it does that too, so the right thing happens at 2am without anyone being woken.

```bash
fs watch "tell me if anyone edits a segment or a flag today"
fs watch "tell me when an experiment has a winner, until I say stop"
fs watch "if new_checkout goes unhealthy in production, turn it off, pre-approved until tonight"
fs watch "when legacy_search_v1 has no reads for 3 days, archive it, pre-approved for 2 days"
```
```
14:41  🔔 dark_mode updated in Production by Smith Rollbackson
         enabled: false → true
         (watch #2: flags (on/off, values, overrides, splits): updated)
02:13  🔔 Done automatically: new_checkout: turn off for everyone in Production
         pre-approved by Smith Rollbackson, valid until Fri 27 Nov 23:59
```

It works with any Flagsmith (the free open-source build, self-hosted or Flagsmith Cloud), acts only with your own
Flagsmith permissions, and runs on your machine with a local or hosted model.

## Install

```bash
uv tool install git+https://github.com/rum1887/fs       # or: pipx install git+https://github.com/rum1887/fs
fs init && fs daemon install && fs login && fs connect
fs vscode install                                       # optional: the VS Code extension
```
macOS is tested; Linux and Windows are expected to work, with a few gaps (Windows has no background service or desktop
notifications yet). Details, Flagsmith Cloud and tunnels, and models: **[docs/INSTALL.md](docs/INSTALL.md)**.

## Quick start

```bash
fs login                      # once, with your Flagsmith account; the sign-in lasts two weeks and survives restarts
fs daemon install             # always on: starts at login, restarts if it stops (launchd / systemd --user)
fs watch "…"                  # what to watch, in plain words; it asks if something's missing (which one? how long?)
fs watches · fs stop 3        # what's being watched · stop one
fs alerts --history           # what fired: when, who, the diff, which watch
fs doctor                     # is everything running?
```

Clicking a notification opens your alert history at that alert, with a link to the flag in Flagsmith.

## Watchers

### Watch anything you can see in Flagsmith
Flagsmith records every change in its audit log and pushes each one to an organisation webhook
(`AUDIT_LOG_CREATED`), on every plan, including the free open-source build. `fs` turns that feed into a watcher for all
of Flagsmith. Its vocabulary is built from Flagsmith's own 69 message templates, so it understands every kind of change:

| Kind | For example |
|---|---|
| Flags and flag states | created, edited, deleted · switched on/off · value changed · scheduled · went live |
| Overrides | per segment or per user: added, changed, removed |
| Variations | added · % split changed |
| Segments, environments | created · rules edited · deleted |
| Change requests, versions | created · approved · committed · new version published |
| Release pipelines, phased rollouts | published · stage changed · rollout % changed |
| Experiments, metrics, warehouse | created · started · paused · completed · rolled out |
| Feature Health | a flag goes unhealthy (with the provider's reason) · providers added or removed |
| Dependencies, sign-ins | a flag now depends on another · failed logins, lockouts, 2FA and password changes |

Some things change without an event: how often apps read a flag, experiment results. For those, a watch follows a
**derived read**, a set of items computed only from Flagsmith reads and re-checked every few minutes:

| Derived read | Fires once for each… |
|---|---|
| `fs:stale_flags` | flag that looks stale: Flagsmith's lifecycle, no app reads for N days, no overrides, not tagged `permanent` |
| `fs:experiment_winners` | running experiment where a variation reaches Flagsmith's chance-to-win threshold (95% by default) with at least 50 users per variation |

Adding a derived read is one function in [`assistant/fs_reads.py`](assistant/fs_reads.py).

### How a watch works
```
you: fs watch "…"
   └─ compile once ─► a fixed spec: kinds · actions · flag / segment / environment · author · until when
      (rules first, no model; a model only if the words are unclear; names must exist in Flagsmith and be your words)

Flagsmith ─► change feed (signed webhook, answered at once)
   ─► classify (Flagsmith's templates) ─► store once (audit id = idempotency key)
   ─► match each watch (plain comparisons, no model) ─► permission filter (you never hear about what you can't see)
   ─► merge bursts (5 edits in a few seconds = 1 alert) ─► what changed (the flag webhook's before/after, or a diff
      against the last copy) ─► one alert ─► terminal · desktop notification · VS Code · history page
```

- **Deterministic when it fires.** The model never runs on an event, which keeps it fast, cheap and predictable.
- **Exactly once.** Retries from Flagsmith are recognised by audit id; overlapping watches give one alert naming all of them.
- **Least privilege.** Each watch reads as its owner, under a short-lived read-only grant.
- **Explains itself.** Every alert says what changed, who did it, where, and which watch (and words) it matched.
- **Asks instead of guessing.** "Watch for an experiment" asks *which one* (listing the real ones) and *what about it*
  (its lifecycle, its results, or both). A watch never starts without a duration you gave.

### Connect the change feed (once per organisation, by an admin)
```bash
fs connect                    # with your own Flagsmith sign-in; --url for Flagsmith elsewhere; --remove to undo
```
This adds one signed organisation webhook (every change) and one per environment (each flag's exact before/after).
Flagsmith has to be able to reach your `fs`: see [docs/INSTALL.md](docs/INSTALL.md#connecting-the-change-feed).

## Watch, then act

Add an action to a watch, and a validity window, and `fs` does it when the watch fires:

```bash
fs watch "if new_checkout goes unhealthy in production, turn it off, pre-approved until tonight"
fs watch "when legacy_search_v1 has no reads for 3 days, archive it, pre-approved for 2 days"
fs watch "tell me when an experiment has a winner, then roll out the winner, pre-approved for a week"
```

- **Approved up front, by someone who may make the change.** The action becomes a card that says exactly what will run,
  on which watch, how many times and until when. You approve it yourself, or, if you can't make that change, it goes to
  someone who can (`fs approvals`, a notification, or **Approve** in VS Code).
- **Valid for a window, then it expires.** Inside the window, when the watch fires, the action runs (once by default;
  "at most 3 times" to allow more) with the approver's own Flagsmith access, under a signed grant for that card, and
  you and the approver are told. After the window it never runs: you get the alert and the exact `fs do` to run by hand.
  If you don't say how long it's valid, `fs` asks.
- **Re-checked when it runs.** If the approver's Flagsmith access changed, it doesn't run, and you're told why.
- **Easy to stop.** `fs revoke <card>` (owner or approver) or stopping the watch disarms it at once. `fs watches` lists
  what's armed and until when.
- **Nothing permanent.** Deletes can't be pre-approved; archive (which can be undone) can.
- "It" and "the winner" mean what the watch fired about: the flag that went stale, the variation that won.

## Approvals and changes

```bash
fs ask "is dark mode on in prod?"                           # reads only; never changes anything
fs do "archive legacy_search_v1"                            # prepares a card; nothing changes until a person approves
fs approvals · fs approve 23 · fs decline 23 --note "…"     # requests waiting on you
fs revoke 31                                                # disarm a pre-approved action
```

- **Every change is a card.** It shows exactly what will change. You apply it, or, if you're not allowed, `fs` suggests
  who can approve (live Flagsmith access, recent activity, on-call). The approver gets a notification at once.
- **On behalf of, for one card.** An approved change runs with the approver's own Flagsmith access, for that card only,
  for two minutes, under a signed grant, and the audit log records both people. Tokens are stored encrypted.
- **Permanent deletes need the flag's name typed**, and archiving (which can be undone) is offered first.
- **Cards for any Flagsmith write** are generated from that tool's own MCP schema: ids filled in, types and allowed
  values checked, and anything required that you didn't say becomes one question.
- **Experiments and metrics:** `fs do "run an experiment on new_checkout in development, judged by purchase_completed"`
  checks everything in Flagsmith and makes one card; it asks for a metric rather than picking one.

## Works with Flagsmith's MCP server and your code

- **Flagsmith's MCP server.** Every read and write goes through Flagsmith's official MCP server, with your own token.
  Watches can follow any of its read-only tools. Cards for any of its write tools are generated from that tool's own
  schema, so new Flagsmith capabilities show up in `fs` without new code.
- **The Flagsmith CLI's project binding.** A repo bound with `flagsmith init` (its `flagsmith.json`) makes `fs` and
  the VS Code extension work in that repo's project automatically, found and read the same way the Flagsmith CLI does.
- **Your code.** A flag alert can open the clean-up in your editor: `fs` finds every use of the flag in your workspace,
  writes a brief from Flagsmith's live state for your coding agent (Copilot or Claude Code), and prepares the PR. A
  second watch then archives the flag once apps stop reading it: code first, flag last.
- **Your app's events.** Experiment results come from the events your app sends through the Flagsmith SDK; `fs`
  watches them and tells you, or acts, when a variation wins.
- **Your tooling.** Everything is a CLI command with a local HTTP API behind it, so scripts and editors can use the
  same watches, alerts and approvals.

## In your editor

The VS Code extension ([`vscode/`](vscode/)) is a client of the same agent:
- **@fs in VS Code's chat** (Copilot Chat): type “@fs watch new_checkout in Production today”, `/ask`, `/do`,
  `/watches` or `/approvals`; questions come back as one-click answers and cards as Apply / Send / Cancel buttons
- alerts as toasts, a bell in the status bar, and a **Flagsmith (fs)** sidebar with your watches and recent alerts
- **Approve / Decline** for requests waiting on you
- right-click a flag name → **Watch this flag** or **Clean up this flag**: it finds every use in the workspace, writes a
  brief from Flagsmith's live state ("OFF for everyone in Production → keep the OFF path…") for Copilot or Claude Code,
  then **Open PR** types the `git` + `gh` command for you to run
- every action shows the matching terminal command

## Recipes

[`recipes/`](recipes/) collects real use cases built from these pieces. Add yours (see [CONTRIBUTING.md](CONTRIBUTING.md)).
- [Delete stale flags in Flagsmith and in code](recipes/delete-stale-flags/): code first, flag last, every change approved
- [Retire the losing variant of an experiment](recipes/retire-losing-variant/)
- [Handle it overnight](recipes/handle-it-overnight/): pre-approved actions with a validity window, so nobody gets paged

## Contributing

Recipes, new things to watch, and reports from running `fs` on Linux and Windows are especially welcome; see
[CONTRIBUTING.md](CONTRIBUTING.md). Open problems where help would make the biggest difference:

- **Catch up after downtime.** Changes made while `fs` is stopped can be missed (the free plan's audit log API has no
  history to replay). Comparing watched objects with their last snapshot on startup would close the gap.
- **Old and new values in Flagsmith's audit webhook.** The payload says what changed but not from what to what, so
  `fs` keeps its own copies to compute diffs. Adding them upstream in Flagsmith would make every diff exact.
- **Linux and Windows.** Only macOS is tested. Windows still needs a background service and desktop notifications.
- **Faster plain-words requests on small machines.** More compiler rules mean fewer requests that need a model.
- **More derived reads and recipes**: what else do you want to be told about?

Licensed under [Apache 2.0](LICENSE).
