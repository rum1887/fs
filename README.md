# Flag & Smith: personal Flagsmith assistants for every person on the team

Each person gets an assistant they chat with, in a WhatsApp Web style app: **My agent** is the main chat, pinned at the top, with the other people's agents listed below it. It acts in Flagsmith **with exactly that person's Flagsmith permissions**. When they can't do something (a developer and Production, say), their assistant finds the right person, usually the on-call SRE, and asks **that person's** assistant. The change then runs with the approver's own access. Behind the one chat, an orchestrator hands each request to a specialist agent: it can schedule changes, run step-by-step rollouts with a health check, and watch flags for as long as you ask. Everything runs locally: self-hosted Flagsmith, Flagsmith's official MCP server, and a local Ollama model.

## Use it from the terminal

```bash
fs login                      # once; the sign-in survives agent restarts
fs ask "is dark mode on in prod?"
fs do "run an experiment on new_checkout in development, judged by purchase_completed"
fs watch "tell me if anyone edits the beta testers segment this week"
fs schedule "every day at 9am, summarise the open change requests"
fs "anything"                 # the whole agent;  fs chat  for a conversation
fs watches · fs stop e3 · fs alerts  # what's running · stop one · live alerts + desktop notifications
fs watch "tell me when a flag goes stale, until I say stop"
fs watch "tell me when an experiment has a winner, until I say stop"
fs approvals · fs approve 23 · fs decline 23 --note "…"   # requests waiting on you (deletes need the name typed)
fs daemon install             # run it all in the background: starts at login, restarts if it stops
fs daemon status · logs · uninstall
```

`fs daemon install` adds two user services (launchd on macOS, systemd --user on Linux): the agent (`fs up`: Flagsmith's
MCP server + fs) and the alert listener (`fs alerts`, desktop notifications through fs's own notifier app). Logs go to
`data/logs/`. Nothing runs as root; `fs daemon uninstall` removes both.

**VS Code:** `vscode/` is a thin client of the same agent: toasts for new alerts, a bell in the status bar, a
**Flagsmith (fs)** sidebar (watches + recent alerts), right-click a flag name → *fs: Watch this flag*, and *fs: Ask / Do /
Watch*. Every action shows the matching terminal command. Install: `code --install-extension data/fs-agent.fs-flagsmith-0.1.0.vsix`
(built from `vscode/`).

One agent loop, one model; the verb decides which tools it gets:

| Verb | Tools | Changes Flagsmith? |
|---|---|---|
| `fs ask` | every read: flags, segments, experiments, health, change requests… (any read-only Flagsmith MCP tool) | never |
| `fs do` | changes, experiments, segments, rollouts, guardrails, cleanup | only as cards you approve |
| `fs watch` | a flag (instant, via webhooks) or any Flagsmith read (every 5 min), with your own condition | never |
| `fs schedule` | a change at a time, or a summary of any Flagsmith reads on repeat | changes as approved plans |

**Follow-ups.** After something is done, it offers to watch it; after a question answered from Flagsmith, it offers the
same reads as a scheduled summary. Your answer is handled exactly (the watch points at what was done), not re-guessed.

**Cards from Flagsmith's own schemas.** Any Flagsmith write (all 23 write/delete tools its MCP server publishes) becomes a
checked card generated from that tool's JSON schema: project and organisation filled in, flag/segment/environment names
turned into ids, server-set fields dropped, types and allowed values checked. Anything required that you didn't say
(a name, an environment, a value outside the allowed list) becomes one question with the allowed options, and your
answer completes the same call. Multi-step actions (experiments, rollouts, stale-flag cleanup) keep their own planners.

**Recipes.** [`recipes/`](recipes/) collects real use cases built from these pieces: deleting stale flags in Flagsmith
*and* in code (code first, flag last), and retiring the losing variant of an experiment. Add yours.

**Watches on derived data.** Besides every Flagsmith event, a watch can follow a *derived read*: a set of items
computed only from Flagsmith reads (`fs:stale_flags`, `fs:experiment_winners`, in `assistant/fs_reads.py`). The
watcher alerts once per new item, with no model; an alert about a flag offers the flag's next steps (clean up in
code, archive, roll out the winner). Adding a derived read is one function.

**Skills.** Guidance per area lives in `assistant/skills/*.md` (flags, experiments, segments, watching, scheduling):
one line each in the prompt, the full text added the first time the agent uses that area's tools. Add your own (team
rules, links to your docs) as `.md` files in `<fs home>/skills/`.

## Architecture

```
message ─► your queue (one person's messages in order; different people in parallel)
        ─► one Flagsmith MCP connection for the turn, with a read cache
        ─► live snapshot, read in parallel: flags in every environment, segments, your access, requests, notes
        ─► agent loop (model-first, at most 6 steps)
              model ─► tool calls ─► results ─► model … ─► reply written from what the tools returned
              reads run in parallel · anything with side effects runs one at a time, in order
              tools: get_flags · get_flag · propose_change · schedule · watch · guard · rollout · check_safety ·
                     find_stale_flags · team · who_can_approve · message_teammate · manage · after_approval ·
                     remember · search_flagsmith_tools · flagsmith (any of the 54 MCP tools)
        ─► a CARD for every change ─► a person approves ─► code (not the model) makes the change
                                                        └─► saved follow-ups run ("…then watch it for 2 days")
background: schedules, watchers (plus Flagsmith webhooks), guardrails, rollouts: plain code on a timer or an event
every Flagsmith call carries the person's own token ─► Flagsmith enforces their permissions
```

- **Model-first, no keyword rules.** The model understands the request and chooses the tools. When a tool needs an
  existing capability (scheduling, watching, rollouts), it is given a clean standard command built from the model's
  structured arguments. The old rules run only if the model is unreachable (`[agent] mode`).
- **Safety stays in code.** No write without an approved card; Flagsmith checks every call against the person's own
  permissions; a turn is capped at `[agent] max_steps`.
- **Live data only.** People and their access come from your Flagsmith organisation, "last seen" from Flagsmith sign-ins,
  webhooks and this app, flag reads from Flagsmith analytics. The only configured data left is the optional on-call rota.
- **Model.** Local by default (Ollama, `qwen3:14b` recommended on a 16 GB Mac); Claude or any OpenAI-compatible API
  with a key (see Self-host).
- **Delegation.** Approvers are ranked by live Flagsmith access, recent activity, whether they own or recently changed
  the flag, the on-call rota, and how many requests they already have waiting.
- **Scheduler.** Times are understood in the person's time zone ("Friday at 6pm", "in 2 hours", "every weekday at 8:30", "tonight at 11"). The plan card shows the exact Flagsmith MCP calls. Jobs run on time with the approver's token and post results in My agent. Tasks: flag changes, stale-flag cleanup, digest, lifecycle report, flag status.

- **Watchers start only when you ask.** "Tell me if anyone changes dark_mode in Production for the next 2 days", "notify me today when someone asks me to approve something". Durations: for the next N minutes/hours/days, today, this week, until a weekday, until I say stop. With no duration given, it asks "For how long?" with options. Each alert says who changed the flag: someone through the assistants (and who asked them), a scheduled job, or someone directly in the Flagsmith UI or API. When the time is up it stops by itself and posts how many times it fired.
- **Workflows (long multi-step tasks).** "Roll out dark_mode in dev: staff, then beta testers, then everyone, 1 minute apart" becomes a plan card with the MCP calls for each step. It runs in the background as the approver, and the last step removes the temporary segment overrides. For `new_checkout`, a health gate compares Harbor's checkout completion on the new variant against the rest. If the new variant is more than 15 points worse (with at least 5 checkouts started), it pauses and asks Continue or Stop. You can also say "pause rollout", "resume" or "cancel".
- **One chat.** Everything you ask goes in My agent. A small grey note shows which agent handled it. The chats with other people's agents carry requests, approvals and replies between people.

## Grounded in Flagsmith

Everything the agents know comes from Flagsmith's API and MCP server, read with the signed-in person's own token:

| What | Flagsmith source |
|---|---|
| Your projects and their environments (any names: Staging, QA, prod-eu…) | organisations, projects, environments API, at sign-in |
| Flags, values, variations, segments, overrides, tags, owners, lifecycle | MCP: `list_project_features`, `list_feature_segments`, `get_feature_flag`… |
| Who's in the team, what each person can change, organisation admins | organisation users + environment user-permissions |
| Last seen | Flagsmith sign-ins, flag-change webhooks, and use of this app |
| How often a flag is read (stale flags, reach) | Flagsmith analytics (`get_feature_evaluation_data`) + identity counts |
| Health (guardrails, rollout pauses, "is it safe?") | **Flagsmith Feature Health** (`get_feature_health_events`); the app's monitor reports to it |
| Every change | MCP writes (`update_feature_state`, `create_segment_override`…), only after an approved card |

Outside Flagsmith, on purpose: the company directory (LDAP connector) and the on-call rota (`team.toml`, labelled as such
until an on-call tool is connected).

## Security: on-behalf-of

Agents never hold anyone's Flagsmith token. Every call runs under a **delegation grant** the app signs: whose identity,
which agent, on behalf of whom, what it may do (`read`, `write:<environment>`, `project:create|write|delete`), which card,
and when it expires. A chat turn is **read-only**; write grants exist only when a card is applied or approved, for that
card, for two minutes. When an SRE approves a developer's request, the change runs as the SRE, for the developer, and
the audit log records both. Tokens are stored encrypted (key in the macOS Keychain or `AGENT_VAULT_KEY`); signing out
revokes open grants.

## Connectors

The **company directory (LDAP)** adds titles, teams and managers: "who's my lead?", "who's on the SRE team?", and
escalation: a request nobody answers is offered to the approver's lead, if that person can approve in Flagsmith.
Credentials live in an encrypted vault; the model never sees them. Slack is next.

```bash
docker compose -f ldap/docker-compose.yml --env-file .ldap.env -p shipyard-ldap up -d    # local OpenLDAP
.venv/bin/python scripts/ldap_seed.py && .venv/bin/python scripts/connect_directory.py
```

## Run it

Needs Docker, `uv`, Ollama with `qwen3:14b` (`ollama pull qwen3:14b`; runs on a 16 GB Mac) and a Flagsmith with its task
processor (for example Flagsmith's own `docker-compose.yml`, on port 8010, with `EXPERIMENTATION_ENABLED=true` for
experiments). The setup scripts read an organisation admin login from `$FLAGSMITH_ADMIN_ENV` (an env file with
`FLAGSMITH_ADMIN_EMAIL` / `FLAGSMITH_ADMIN_PASSWORD`); it's only needed to create the sample organisation.

```bash
uv venv -p 3.12 .venv && uv pip install -p .venv -r requirements.txt
FLAGSMITH_ADMIN_ENV=path/to/admin.env .venv/bin/python scripts/setup_flagsmith.py   # sample org: people, flags, segments, tags, webhooks, health
./run_harbor.sh       # Harbor, the sample store the guardrails and integration tests use (:8700 Production, :8701 Development)
./run_assistant.sh    # Flagsmith's MCP server (HTTP, no admin key) on :8030 + the agents on :8800
```

Open http://localhost:8800, sign in with a Flagsmith account, pick a project if you have several. For two people at
once, use a normal and a private window. `scripts/reset_demo.py` clears chats and resets the sample flags.

## Use cases

See [`recipes/`](recipes/): deleting stale flags in Flagsmith *and* in code (code first, flag last, every change
approved), and retiring the losing variant of an experiment. Add yours.

## Self-host it with your own model

The agents work with any Flagsmith (self-hosted or Flagsmith Cloud) and the model of your choice: a local model through
Ollama (no key), Claude (Anthropic API key), or any OpenAI-compatible API (OpenAI, Azure OpenAI, Groq, OpenRouter, vLLM...).

```bash
cp .env.example .env          # your Flagsmith URL, project and environment ids, and LLM_PROVIDER / LLM_MODEL / LLM_API_KEY
cp config.example.toml config.toml   # optional: memory, context, timings, thresholds
docker compose up -d          # the agents + Flagsmith's own MCP server
docker compose --profile ollama up -d   # ...or with a local Ollama, no API key
```

Open http://localhost:8800 and sign in with your Flagsmith account. Each person's agent acts with that person's
Flagsmith permissions: the MCP server runs without an admin key and forwards each person's own token.

| Model | `.env` |
|---|---|
| Local (Ollama) | `LLM_PROVIDER=ollama`, `LLM_MODEL=qwen3:4b` |
| Claude | `LLM_PROVIDER=anthropic`, `LLM_API_KEY=...` (model defaults to `claude-opus-5-5`; effort `low` for these short calls) |
| OpenAI-compatible | `LLM_PROVIDER=openai`, `LLM_BASE_URL=...`, `LLM_MODEL=...`, `LLM_API_KEY=...` |

The key stays on the server: it's read from the environment, never sent to the browser and never logged.
Put HTTPS (a reverse proxy) in front before exposing the app beyond your machine. The team, roles and on-call rota still
come from `team.toml` (mounted into the container); reading them from your Flagsmith organisation is the next step.

## Configuration

Everything tunable is in `config.toml` (see `config.example.toml`); any setting can be overridden with
`AGENT_<SECTION>_<KEY>`, e.g. `AGENT_CONTEXT_CHAT_TURNS=10`.

| Section | Settings |
|---|---|
| `[llm]` | provider, model, base_url, effort (Claude), refusal fallback (Claude), timeout |
| `[memory]` | how many "remember …" notes the change agent (30) and chat replies (10) see |
| `[context]` | chat turns a reply sees (6), messages the change agent's loop sees (24), how long follow-ups like "what about prod?" refer back (30 min), a teammate's messages their agent may quote (4) |
| `[background]` | seconds between checks: watchers 10 (webhooks make it instant), guardrails 30, rollouts 5, schedules 15 |
| `[thresholds]` | rollout pause (15 points worse, at least 5 checkouts), guardrail minimum (5 checkouts in the last hour) |

## Tests and evals

Three layers, each for a different question:

| | What it answers | Needs | Run |
|---|---|---|---|
| **Unit tests** (`tests/test_unit.py`) | Is the safety logic right? Grants, vault, environment matching, time parsing, the honesty guard | nothing (≈1 s) | `.venv/bin/python tests/test_unit.py` |
| **Evals** (`evals/`) | Does the agent do the right thing? 34 cases graded on outcomes (cards, watches, schedules, Flagsmith calls) + safety invariants on every case | Flagsmith, MCP, the model | `.venv/bin/python evals/run.py` (see [evals/README.md](evals/README.md)) |
| **Integration suites** (`tests/run_tests.sh`) | Do the moving parts work together? Approvals executing as the approver, schedules firing on time, webhooks, Feature Health, the directory | everything running | `tests/run_tests.sh` |

The integration suites still contain some wording checks written for the old rule-based replies; behaviour is measured by
the evals.

## Limits (honest)

- **A laptop model is slower and less capable than a hosted one.** `qwen3:14b` handles the tested requests well but takes
  10–40 s a reply on a 16 GB Mac; Claude or any OpenAI-compatible API is faster (`LLM_PROVIDER`). If the model is
  unreachable, the old keyword rules take over.
- **Flagsmith's change requests, audit log, roles and scheduled changes are paid features.** Approvals, the audit log of
  agent calls and the scheduler live in this app.
- **Some calls use Flagsmith's REST API** because the MCP server has no tool for them: listing projects and environments
  at sign-in, per-environment split ids, tag names, identity counts, and deleting a flag. All use the person's own token
  and pass the same grant checks.
- **Flagsmith tokens have the person's full rights and don't expire on their own**; the app narrows what agents may do
  with them (grants), but can't narrow the token itself.
- **One organisation's team at a time** per running app; projects can be switched.
- **The on-call rota is configured** (`team.toml`) until an on-call tool is connected; the demo store, company directory
  and checkout monitor are demo stand-ins for your real app, directory and monitoring.
