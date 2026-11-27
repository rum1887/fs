# Installing fs

## One line

```bash
uv tool install git+https://github.com/rum1887/fs
```
(or `pipx install git+https://github.com/rum1887/fs`). This gives you the `fs` command. You also need:

- **Python 3.11+** and **[uv](https://docs.astral.sh/uv/)**: `fs` starts Flagsmith's official MCP server with `uvx`.
- **A Flagsmith** you can sign in to: Flagsmith Cloud or self-hosted, any plan. Self-hosted needs its task processor
  for webhooks; set `EXPERIMENTATION_ENABLED=true` if you want experiments.
- **A model, only for plain-words requests the rules can't compile.** Watches never use a model when they fire.
  Ollama (local, free), Claude, or any OpenAI-compatible API.

## Set it up (about two minutes)

```bash
fs init                  # your Flagsmith URL and your model (settings go in ~/.fs-agent)
fs daemon install        # run fs in the background: starts at login, restarts if it stops
fs login                 # your Flagsmith email and password (sent only to your local fs)
fs connect               # connect Flagsmith's change feed (needs Flagsmith admin rights, see below)
fs doctor                # check everything
fs watch "tell me if anyone edits a segment or a flag today"
```

No background service on your OS? Run `fs up` in a terminal instead of `fs daemon install`, and leave it open.

### Connecting the change feed
`fs connect` uses your own Flagsmith sign-in to add one organisation webhook (every change) and one webhook per
environment (each flag's exact before/after), all signed with a secret it keeps in `~/.fs-agent/data`. It needs
organisation and environment admin rights. If you don't have them, ask an admin to run it once.

Flagsmith has to be able to **reach** your `fs`:

| Your Flagsmith | What to run |
|---|---|
| Self-hosted in Docker on the same machine | `fs connect` (uses `http://host.docker.internal:8800`) |
| Self-hosted elsewhere on your network | `fs connect --url http://<this machine>:8800` |
| Flagsmith Cloud | expose `fs` with a tunnel (e.g. `cloudflared tunnel --url http://localhost:8800`) and `fs connect --url https://<tunnel>` |

Without the change feed, watches on derived data (stale flags, experiment winners) and on any Flagsmith read still work,
because they poll. Only instant change alerts need the feed. `fs connect --remove` undoes it.

### One repo, one project
If your repo is bound to a Flagsmith project with the official Flagsmith CLI (`flagsmith init` writes
`flagsmith.json`), `fs` and the VS Code extension use that project whenever you work in that repo, and say so. A
project your account can't see is ignored with a message. Set `FS_IGNORE_FLAGSMITH_JSON=1` to turn this off.

## Operating systems

Tested on macOS. Linux and Windows are expected to work as described below, but haven't been tested yet: reports
and fixes are very welcome.

| | macOS | Linux | Windows |
|---|---|---|---|
| CLI: `fs watch / ask / do / alerts / approvals` | ✅ tested | ✅ expected | ✅ expected |
| Always on: `fs daemon install` | ✅ launchd | ✅ systemd `--user` | not yet: run `fs up` in a terminal |
| Desktop notifications | ✅ the **fs** app (built on first use; needs the Xcode command line tools), else Script Editor's | `notify-send` | not yet: alerts show in `fs alerts` and in VS Code |
| Click a notification → alert history | ✅ | ✗ | ✗ (open `fs alerts --history`) |
| Credentials vault | macOS Keychain | Secret Service (or `AGENT_VAULT_KEY`) | Windows Credential Manager |
| VS Code extension | ✅ | ✅ | ✅ |

## VS Code

```bash
fs vscode install        # builds the extension from your install and adds it to VS Code
```
Then reload VS Code (*Developer: Reload Window*). You get:
- a bell in the status bar and the **Flagsmith (fs)** sidebar, with watches and recent alerts
- toasts for new alerts and for approvals waiting on you
- right-click a flag name → *Watch this flag* / *Clean up this flag*

If VS Code's `code` command isn't found, `fs vscode build` prints the `.vsix` path. Install it with
*Extensions → ⋯ → Install from VSIX…*. The extension talks to the `fs` on your machine, so `fs login` first.

## Models

`fs init` asks for one. You can also set it in `~/.fs-agent/config.toml`, or with environment variables:

| Model | Setting |
|---|---|
| Local (Ollama) | `LLM_PROVIDER=ollama`, `LLM_MODEL=qwen3:14b` (no key; fits a 16 GB Mac) |
| Claude | `LLM_PROVIDER=anthropic`, `LLM_API_KEY=…` (`pip install 'fs-agent[anthropic]'` for the SDK) |
| Any OpenAI-compatible API | `LLM_PROVIDER=openai`, `LLM_BASE_URL=…`, `LLM_MODEL=…`, `LLM_API_KEY=…` |

## Updating and removing

```bash
uv tool upgrade fs-agent                       # or: uv tool install --force git+https://github.com/rum1887/fs
fs daemon restart
```
```bash
fs connect --remove && fs daemon uninstall && uv tool uninstall fs-agent   # your settings stay in ~/.fs-agent
```

## Trying it without your own Flagsmith data

From a checkout, `scripts/setup_flagsmith.py` creates a sample organisation (people with different permissions, flags,
segments, tags, webhooks, Feature Health). It needs an organisation admin login in an env file
(`FLAGSMITH_ADMIN_ENV=path/to/admin.env`, with `FLAGSMITH_ADMIN_EMAIL` / `FLAGSMITH_ADMIN_PASSWORD`). See
[CONTRIBUTING.md](../CONTRIBUTING.md).
