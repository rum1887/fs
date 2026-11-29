# Contributing to fs

Thanks for helping. `fs` is small on purpose: an always-on watcher for Flagsmith with a few CLI verbs around it. The
most useful contributions are **use cases** (recipes), **new things to watch**, and **fixes from running it on your
own Flagsmith and OS**: Linux and Windows reports are especially welcome.

## Ways to contribute

| You want to | Where | Needs code? |
|---|---|---|
| Share how you use watches | `recipes/<short-name>/`: a `README.md` and a `watches.txt` (see [recipes/README.md](recipes/README.md)) | no |
| Watch something new that's computed from Flagsmith data | a derived read in `assistant/fs_reads.py` (`DERIVED`) | one function + a test |
| Understand a new kind of Flagsmith event | `assistant/watch/events.py` (`TEMPLATES`, copied from Flagsmith's own message templates) | a line + a test |
| Watch something by polling Flagsmith (no change-feed event for it) | `assistant/watch/polled.py`: same `watches` table, ids, alerts and pre-approvals as event watches | a function + a test |
| Add a new kind of card (what Apply and an approval do) | one class in `assistant/card_kinds.py`; the routes in `assistant/routes/cards.py` never branch on kinds | a class + a test |
| Teach plain words a new phrasing | `assistant/watch/compiler.py` (rules first, no model) | a rule + a test |
| Add guidance for an area | `assistant/skills/*.md` | no |
| Improve the VS Code extension (commands, toasts, the `@fs` chat participant) | `vscode/extension.js` (plain JavaScript, no build step) | yes |
| Add an API the CLI or VS Code needs | a route in `assistant/routes/` (one file per concern; `assistant/server.py` only wires them together) | yes |

## Where you can help (open problems)

| Problem | Where to start |
|---|---|
| **Catch up after downtime.** Changes made while `fs` is stopped can be missed: the free plan's audit log API has no history to replay. | On startup, compare each watched object with its last snapshot (`object_cache` in `assistant/watch/engine.py`) and report what changed while it was down. |
| **Exact diffs from Flagsmith.** The `AUDIT_LOG_CREATED` payload has no old/new values, so `fs` keeps its own copies; the first alert about an object it has never seen can't show a diff. | Upstream in Flagsmith: add `change_details` (its `AuditLogChangeDetailsSerializer`) to the webhook payload in `api/audit/signals/__init__.py`. Then use it in `_what_changed`. |
| **Linux and Windows.** Only macOS is tested. Windows has no background service or desktop notifications yet. | `assistant/daemon.py` (a Windows service or scheduled task), `_notify` in `assistant/cli.py` (Windows toasts). Run the fast suites on your OS and report. |
| **Faster plain-words requests on small machines.** A local model takes 10–40 s for requests the rules can't compile. | More rules in `assistant/watch/compiler.py`, each with a test case. |
| **Experiment results need the app's events.** Results only appear once the app identifies users and sends events through the Flagsmith SDK. | A recipe or a `fs doctor` check that tells people when an experiment has no exposures yet. |
| **Sign in with Flagsmith's browser login.** `fs login` asks for an email and password; the Flagsmith CLI already signs in through the browser (OAuth with PKCE, per person, with an expiry). | Reuse the CLI's session (`flagsmith auth status --json`, `flagsmith auth token`): check that its credential identifies the person (not an organisation-wide key), then teach the token handling in `assistant/flagsmith.py` and `assistant/obo.py` its auth scheme. That also narrows what a stored token can do. |
| **More things to watch.** | New derived reads in `assistant/fs_reads.py`, and recipes. |

## Development setup

```bash
git clone https://github.com/rum1887/fs && cd fs
uv venv -p 3.12 .venv && uv pip install -p .venv -e '.[all]'
.venv/bin/fs init                 # from a checkout, settings and data live in this folder (git-ignored)
```

You need a Flagsmith to run against. For a local one with sample data:
1. Run Flagsmith's own `docker-compose.yml`, with its task processor and `EXPERIMENTATION_ENABLED=true`.
2. Create an organisation admin and put the login in an env file: `FLAGSMITH_ADMIN_EMAIL=…` and `FLAGSMITH_ADMIN_PASSWORD=…`.
3. Then:
   ```bash
   FLAGSMITH_ADMIN_ENV=path/to/admin.env .venv/bin/python scripts/setup_flagsmith.py   # sample org, people, flags, webhooks
   ./run_assistant.sh                                                                   # or: .venv/bin/fs up
   ```

`./run_harbor.sh` starts Harbor, the sample store the integration tests read from.

## Tests

Run the fast suites before every PR. They need no Flagsmith, no model and no network:

```bash
.venv/bin/python tests/test_watch_engine.py    # the watcher: replay of real audit records, every Flagsmith template,
                                               # permissions, bursts, item-set watches, the compiler, recipes compile
.venv/bin/python tests/test_preapproved.py     # pre-approved actions: the window, expiry, revoke, runs, access re-check
.venv/bin/python tests/test_verbs_unit.py      # verbs and their tools, experiments, follow-ups, skills, metrics
.venv/bin/python tests/test_schema_cards.py    # cards generated from every Flagsmith write tool's schema
.venv/bin/python tests/test_unit.py            # grants, vault, environments, time parsing, honesty guard
```

**Evals** (`evals/`) grade the agent on outcomes with a real model. They run in their **own Flagsmith organisation**,
so they never touch anyone's real watches: create it once with `scripts/setup_eval_org.py`, then
`.venv/bin/python evals/run.py --only <case or category>`. See [evals/README.md](evals/README.md).

**Integration suites** (`tests/run_tests.sh`) need Flagsmith, the MCP server and Harbor running.

## Principles (please keep them)

1. **No model when a watch fires.** Watches are compiled once into a fixed spec; matching, permissions, diffs and
   delivery are plain code. Models are for understanding requests, never on the event path.
2. **Never invent.** Names, durations, metrics, environments: if the person didn't say it, ask, offering real options from
   Flagsmith. Validate what a model proposes against Flagsmith *and* the person's own words.
3. **Every write is a card a person approves.** Executed under a short-lived signed grant for that one card, with the
   approver's own Flagsmith access. Permanent deletes need the name typed and can never be pre-approved; pre-approvals
   always expire.
4. **Least privilege.** Read as the watch's owner; never show someone a change they couldn't see in Flagsmith.
5. **Exactly once, explained.** Idempotent by audit id; every alert says what changed, who, where, and which watch.
6. **Generic over special cases.** A new use case should be a derived read, a compiler rule or a recipe, not an `if`
   in the engine.
7. **Every behaviour has a test.** Use the real Flagsmith payloads in `tests/fixtures/` where you can.

## Pull requests

- Keep each PR to one change, and say what behaviour changes and how you tested it, including your OS.
- All five fast suites pass, and new behaviour comes with a test.
- **No secrets or local data.** `.env` files, `config.toml`, `data/` and `*.vsix` are git-ignored; keep it that way.
  Never commit Flagsmith tokens, environment keys, webhook secrets or passwords, even test ones.
- Plain Python and plain JavaScript; please discuss new dependencies in an issue first.
- Match Flagsmith's wording where it exists (flag, segment, environment, override, change request).

## Reporting a security issue

Please don't open a public issue for security problems: a way around a card, a grant or the permission filter, or a
way to leak tokens. Open a GitHub security advisory on this repository instead.

## License

By contributing, you agree that your contributions are licensed under the [Apache License 2.0](LICENSE).
