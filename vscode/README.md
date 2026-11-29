# fs for VS Code

Your personal Flagsmith agent in the editor. It talks to the fs agent already running on your machine
(`fs daemon install`), so it sees the same watches and alerts as the terminal.

| In VS Code | Same in a terminal |
|---|---|
| 🔔 toast when something you watch changes (who, what, diff) | `fs alerts` |
| status bar bell → recent alerts · "Open full alert history" | `fs alerts --history` |
| sidebar **Flagsmith (fs)** → Watches (✕ to stop one) | `fs watches` · `fs stop 3` |
| **@fs** in the chat (Copilot Chat): “@fs watch new_checkout in prod today”, `/ask`, `/do`, `/schedule`, `/watches`, `/approvals`. The agent's questions come back as one-click answers, cards as **Apply / Send / Cancel** buttons | the same words after `fs watch` / `fs ask` / `fs do` |
| right-click a flag name → **fs: Watch this flag** | `fs watch "tell me if anyone changes new_checkout today"` |
| **fs: Watch…** | `fs watch "tell me if anyone edits a segment this week"` |
| **fs: Ask…** (read-only) | `fs ask "is dark mode on in prod?"` |
| **fs: Do…** (you approve every change) | `fs do "turn on dark mode in development"` |
| **fs: Clean up this flag** (right-click, or on a stale-flag alert): finds every use, writes a brief from Flagsmith's live state, hands it to Copilot | `fs ask "where is legacy_search_v1 used and what is it set to?"` |
| **fs: Open PR for this clean-up**: types the git + `gh pr create` command for you to run | `gh pr create …` |
| Approval toast: **Approve / Decline** (permanent deletes need the flag name typed) | `fs approvals` · `fs approve 23` · `fs decline 23 --note "…"` |

Every action prints its terminal command in the **fs** output panel, and toasts have a *Terminal command* button.

**Setup:** `fs login` once in a terminal (and `fs daemon install` so it runs in the background). If `fs` isn't on
VS Code's PATH, set **fs.path** (for example `~/.local/bin/fs`).
