# fs: an always-on personal agent for Flagsmith

`fs` is a CLI-native agent that watches Flagsmith for you. Tell it in plain words what you care about. It runs in the
background, and the moment it happens it tells you **who** did it and **what changed**, in your terminal, as a
desktop notification and in VS Code. When you want something changed, it prepares the change and waits for a person to
approve it.

```bash
fs watch "tell me if anyone edits a segment or a flag today"
fs watch "tell me when new_checkout goes unhealthy in production this week"
fs watch "tell me when a flag goes stale, until I say stop"
fs watch "tell me when an experiment has a winner, until I say stop"
```
```
14:41  🔔 dark_mode updated in Production by Smith Rollbackson
         enabled: false → true
         (watch #e2: flags (on/off, values, overrides, splits): updated)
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
fs watches · fs stop e3       # what's being watched · stop one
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

## Acting on what you see

```bash
fs ask "is dark mode on in prod?"                           # reads only; never changes anything
fs do "archive legacy_search_v1"                            # prepares a card; nothing changes until a person approves
fs approvals · fs approve 23 · fs decline 23 --note "…"     # requests waiting on you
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

## In your editor

The VS Code extension ([`vscode/`](vscode/)) is a client of the same agent:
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

## Setup and models

Install and platform details are in [docs/INSTALL.md](docs/INSTALL.md); working on fs itself is in
[CONTRIBUTING.md](CONTRIBUTING.md).

**Models.** Watches don't need a model when they fire; plain-words requests that the rules can't compile do.

| Model | Setting |
|---|---|
| Local (Ollama) | `LLM_PROVIDER=ollama`, `LLM_MODEL=qwen3:14b` (no key; runs on a 16 GB Mac) |
| Claude | `LLM_PROVIDER=anthropic`, `LLM_API_KEY=…` |
| Any OpenAI-compatible API | `LLM_PROVIDER=openai`, `LLM_BASE_URL=…`, `LLM_MODEL=…`, `LLM_API_KEY=…` |

`fs` runs a small local service (127.0.0.1:8800) that the CLI, the notifier and VS Code talk to, next to Flagsmith's
official MCP server, which forwards each person's own token. Settings live in `config.toml` (see
`config.example.toml`); any setting can be overridden with `AGENT_<SECTION>_<KEY>`.

**Sample organisation.** `scripts/setup_flagsmith.py` creates a sample org (people, flags, segments, tags, webhooks,
health) for trying it out; `harbor/` is the sample store that the guardrails and integration tests use.

## Tests and evals

| | What it answers | Run |
|---|---|---|
| Unit and replay tests | Is the logic right? The watcher replayed on real Flagsmith audit records, every Flagsmith template, permission filtering, bursts, item-set watches, the compiler, grants, schema cards | `.venv/bin/python tests/test_watch_engine.py` (and the other `tests/test_*_unit.py`, `tests/test_schema_cards.py`, `tests/test_unit.py`) |
| Evals ([`evals/`](evals/)) | Does the agent do the right thing with a real model? Cases graded on outcomes plus safety invariants, in their own Flagsmith organisation | `.venv/bin/python evals/run.py` |
| Integration suites | Do the parts work together with Flagsmith? Approvals, webhooks, Feature Health | `tests/run_tests.sh` |

## Limits (honest)

- **Changes made while `fs` is stopped can be missed.** The free plan's audit log API shows no history, so there's
  nothing to replay; `fs daemon` keeps the gap small.
- **Flagsmith's webhook payload has no old/new values**, so `fs` computes diffs from the flag webhook's before/after or
  its last copy of the object; the first alert about an object it has never seen can't show a diff.
- **Experiment results** need your app to identify users and send events through the Flagsmith SDK.
- **A local model is slow** for plain-words requests the rules can't compile (10–40 s on a 16 GB Mac); watches
  themselves are instant.
- **Flagsmith tokens carry the person's full rights**; `fs` narrows what it does with them (grants) but can't narrow the
  token itself.

## Contributing

Recipes, new things to watch, and reports from running fs on Linux and Windows are especially welcome. See
[CONTRIBUTING.md](CONTRIBUTING.md). Licensed under [Apache 2.0](LICENSE).
