"""fs: a personal Flagsmith agent for everyone on your team.

    fs init      connect your Flagsmith and choose a model (writes ~/.fs-agent/config.toml)
    fs up        start Flagsmith's MCP server and the agents, then open http://localhost:8800
    fs doctor    check Flagsmith, the MCP server, the model and the vault, with fixes
    fs chat      chat with your agent in the terminal
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

GREEN, RED, DIM, BOLD, END = "\033[32m", "\033[31m", "\033[2m", "\033[1m", "\033[0m"
ok = lambda m: print(f"  {GREEN}✓{END} {m}")
bad = lambda m, fix="": print(f"  {RED}✗{END} {m}" + (f"\n    {DIM}{fix}{END}" if fix else ""))


def _ask(prompt: str, default: str = "") -> str:
    try:
        v = input(f"{prompt}" + (f" [{default}]" if default else "") + ": ").strip()
    except EOFError:              # no keyboard (piped or scripted): treat as no answer
        print()
        return default
    return v or default


def cmd_init(_args) -> None:
    from .config import HOME
    print(f"{BOLD}fs init{END}: settings go in {HOME}\n")
    url = _ask("Flagsmith URL (Flagsmith Cloud, or your self-hosted address)", "https://api.flagsmith.com")
    print("\nModel: 1) local with Ollama (free, private)  2) Claude (Anthropic API key)  3) any OpenAI-compatible API")
    choice = _ask("Choose", "1")
    llm = {"1": ("ollama", "qwen3:14b", "http://localhost:11434"), "2": ("anthropic", "claude-opus-5-5", ""),
           "3": ("openai", "", "https://api.openai.com/v1")}.get(choice, ("ollama", "qwen3:14b", "http://localhost:11434"))
    provider, model, base = llm
    model = _ask("Model", model)
    if provider == "openai":
        base = _ask("API base URL", base)
    key = getpass.getpass("API key (stored in ~/.fs-agent/.env, readable only by you; leave empty to use the environment): ") \
        if provider != "ollama" else ""
    cfg = HOME / "config.toml"
    cfg.write_text(f'[llm]\nprovider = "{provider}"\nmodel = "{model}"\nbase_url = "{base}"\n\n'
                   f'[flagsmith]\napi_url = "{url.rstrip("/")}"\n')
    if key:
        env = HOME / ".env"
        env.write_text(f"LLM_API_KEY={key}\n")
        env.chmod(0o600)
    print(f"\n{GREEN}Saved.{END} Next: {BOLD}fs doctor{END}, then {BOLD}fs up{END}.")
    if provider == "ollama" and shutil.which("ollama"):
        print(f"{DIM}If you haven't yet: ollama pull {model}{END}")


def _load_env() -> None:
    from .config import HOME
    env = HOME / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k, v)


def cmd_doctor(_args) -> int:
    _load_env()
    import asyncio

    import httpx

    from . import config, flagsmith as fs, llm
    print(f"{BOLD}fs doctor{END}\n")
    problems = 0
    try:
        r = httpx.get(fs.API.removesuffix("/api/v1") + "/health/", timeout=5, follow_redirects=True)
        ok(f"Flagsmith reachable at {fs.API.removesuffix('/api/v1')}") if r.status_code < 500 else bad("Flagsmith answered with an error")
    except httpx.HTTPError:
        problems += 1
        bad(f"Flagsmith not reachable at {fs.API}", "Check [flagsmith] api_url in config.toml (fs init)")
    try:
        r = httpx.get(fs.MCP_URL.removesuffix("/mcp") + "/health", timeout=5)
        ok("Flagsmith MCP server running") if r.status_code < 500 else bad("MCP server unhealthy")
    except httpx.HTTPError:
        problems += 1
        bad("Flagsmith MCP server not running", "Start everything with: fs up")
    if llm.PROVIDER == "ollama":
        try:
            tags = httpx.get(config.LLM["base_url"] + "/api/tags", timeout=5).json()
            have = [m["name"] for m in tags.get("models", [])]
            ok(f"Ollama running ({len(have)} models)")
            if not any(llm.MODEL == m or m.startswith(llm.MODEL + ":") for m in have):
                problems += 1
                bad(f"Model {llm.MODEL} not downloaded", f"ollama pull {llm.MODEL}")
        except httpx.HTTPError:
            problems += 1
            bad("Ollama not running", "Install from ollama.com and start it, or choose another model with fs init")
    out = asyncio.run(llm.json("Reply with JSON {\"ok\": true}.", "ping", {"type": "object", "properties": {"ok": {"type": "boolean"}}}))
    if out and out.get("ok") is not None:
        ok(f"Model answers ({llm.label()})")
    else:
        problems += 1
        bad(f"Model didn't answer ({llm.label()})", "Check the key and model name (fs init)")
    try:
        from . import vault
        vault._master_key()
        ok("Credential vault key available (Keychain or AGENT_VAULT_KEY)")
    except Exception as e:
        problems += 1
        bad(f"Vault key unavailable: {e}", "Set AGENT_VAULT_KEY (base64 32 bytes) on servers without a keychain")
    from . import daemon
    for job in daemon.JOBS:
        st = daemon.state(job)
        if st["running"]:
            ok(f"Background {job} running (fs daemon)")
        elif st["installed"]:
            problems += 1
            bad(f"Background {job} installed but not running", f"fs daemon logs {job}")
        else:
            print(f"  · background {job} not installed (optional: fs daemon install)")
    ok(f"Data in {config.HOME / 'data'}")
    print(f"\n{GREEN + 'All good.' if not problems else RED + f'{problems} thing(s) to fix.'}{END}")
    return 1 if problems else 0


def cmd_up(args) -> None:
    _load_env()
    from . import config, flagsmith as fs
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))   # services stop us with SIGTERM
    import socket
    _port = int(args.port or config.CFG["server"].get("port", 8800))
    with socket.socket() as _s:
        if _s.connect_ex(("127.0.0.1", _port)) == 0:
            sys.exit(f"Something is already running on port {_port} (another fs up, or the fs daemon). See: fs daemon status")
    if not shutil.which("uvx"):
        sys.exit("fs up needs uv (for Flagsmith's MCP server): https://docs.astral.sh/uv/")
    ref = config.CFG["flagsmith"].get("mcp_ref")
    port = int(args.port or config.CFG["server"].get("port", 8800))
    logs = config.HOME / "data"
    logs.mkdir(exist_ok=True)
    env = os.environ | {"TRANSPORT": "http", "FLAGSMITH_API_URL": fs.API.removesuffix("/api/v1"), "MCP_SERVER_URL": "http://127.0.0.1:8030",
                        "FASTMCP_HOST": "127.0.0.1", "FASTMCP_PORT": "8030", "LOG_LEVEL": "WARNING"}
    print(f"{BOLD}fs up{END}: starting Flagsmith's MCP server (no admin key; each person's own token is used)…")
    mcp = subprocess.Popen(["uvx", "--quiet", "--from", f"git+https://github.com/Flagsmith/flagsmith.git@{ref}#subdirectory=mcp",
                            "flagsmith-mcp"], env=env, stdout=open(logs / "flagsmith-mcp.log", "a"), stderr=subprocess.STDOUT)
    import httpx
    for _ in range(90):
        try:
            if httpx.get("http://127.0.0.1:8030/health", timeout=2).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(1)
    print(f"…and the agents on {BOLD}http://localhost:{port}{END}  (Ctrl-C stops both)")
    app = subprocess.Popen([sys.executable, "-m", "uvicorn", "assistant.server:app", "--host", "127.0.0.1", "--port", str(port),
                            "--log-level", "warning"], env=os.environ)
    try:
        app.wait()
    except KeyboardInterrupt:
        pass
    finally:
        for p in (app, mcp):
            p.send_signal(signal.SIGINT)


# ---------------- talking to your agent: one-shot commands and chat ----------------

def _session_file():
    from .config import HOME
    return HOME / "data" / "cli-session.json"


def _client(port: int | None = None):
    """An HTTP client signed in as you (saved by `fs login`)."""
    import json as _j
    import httpx
    f = _session_file()
    if not f.exists():
        sys.exit("Not signed in. Run: fs login")
    d = _j.loads(f.read_text())
    c = httpx.Client(base_url=f"http://localhost:{port or d.get('port', 8800)}", timeout=600, cookies={"sy_sid": d["sid"]})
    try:
        r = c.get("/api/state?chat=self")
    except httpx.TransportError:
        sys.exit("Can't reach your fs agent (it may be starting or restarting). Check: fs daemon status")
    if r.status_code == 401:
        sys.exit("Your session ended (the agent restarted). Run: fs login")
    _follow_repo_binding(c)
    return c


def _follow_repo_binding(c) -> None:
    """Inside a repo bound with `flagsmith init` (flagsmith.json), work in that repo's Flagsmith project."""
    if os.environ.get("FS_IGNORE_FLAGSMITH_JSON"):
        return
    from . import repo_binding
    b = repo_binding.load()
    if not b or b["project"] is None:
        return
    try:
        d = c.get("/api/projects").json()
    except Exception:
        return
    p = repo_binding.match(b, d.get("projects", []))
    if not p:
        print(f"{DIM}{b['path']} names project {b['project']!r}, which your Flagsmith account can't see; staying in your current project.{END}",
              file=sys.stderr)
        return
    if p["project"] != d.get("current"):
        r = c.post("/api/project", json={"project": p["project"]})
        if r.status_code == 200:
            env = (p.get("environment_keys") or {}).get(b.get("environment") or "")
            print(f"{DIM}Using project {p['project_name']} from {b['path']}" + (f" (this code's environment: {env})" if env else "")
                  + f". FS_IGNORE_FLAGSMITH_JSON=1 to turn off.{END}", file=sys.stderr)


def cmd_login(args) -> None:
    import json as _j
    import httpx
    port = args.port or 8800
    c = httpx.Client(base_url=f"http://localhost:{port}", timeout=60)
    email = _ask("Flagsmith email")
    pw = getpass.getpass("Password (sent only to your local agent, never stored): ")
    body = {"email": email, "password": pw}
    def post(extra=None):
        try:
            r = c.post("/api/login", json=body | (extra or {}))
        except httpx.TransportError:
            sys.exit("Can't reach your fs agent (it may be starting or restarting). Check: fs daemon status")
        try:
            return r, r.json()
        except ValueError:
            sys.exit(f"Sign-in failed: the agent answered {r.status_code} {r.reason_phrase}. Its terminal shows why.")
    r, d = post()
    if d.get("choose_project"):
        for n, p in enumerate(d["choose_project"], 1):
            print(f"  {n}) {p['project_name']} ({p['org_name']}): {', '.join(p['environments'])}")
        pick = d["choose_project"][int(_ask("Project", "1")) - 1]["project"]
        r, d = post({"project": pick})
    if r.status_code != 200:
        sys.exit(d.get("detail", "sign-in failed"))
    f = _session_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(_j.dumps({"sid": c.cookies.get("sy_sid"), "port": port, "email": email}))
    f.chmod(0o600)
    print(f"{GREEN}Signed in{END} as {d['name']} · {d.get('project', '')}. Try: {BOLD}fs watch \"tell me if anyone changes dark_mode in production for 2 days\"{END}")


def _send(c, text: str, mode: str = "") -> str:
    """Send one message to your agent, show its live steps and answer, and turn cards into y/N prompts."""
    last = (c.get("/api/state?chat=self").json()["messages"] or [{"id": 0}])[-1]["id"]
    c.post("/api/chats/self/send", json={"text": text, "mode": mode})
    shown, t0 = "", time.time()
    while True:
        st = c.get(f"/api/state?chat=self&after={last}").json()
        doing = st.get("doing") or ""
        if st["typing"] and doing and doing != shown:
            print(f"  {DIM}{doing}…{END}")
            shown = doing
        if not st["typing"] and any(m["role"] in ("assistant", "card") for m in st["messages"]):
            break
        time.sleep(0.7)
    cards = {str(k): v for k, v in st["cards"].items()}
    final, pending = "", []
    for m in st["messages"]:
        if m["role"] == "assistant" and m["content"]:
            final = m["content"].split("\n⟨options:")[0]
            print(f"{BOLD}fs ›{END} " + final)
            if "⟨options:" in m["content"]:
                print(f"     {DIM}options: {m['content'].split('⟨options:')[1].rstrip('⟩').replace('|', ' · ')}{END}")
        if m.get("card") and str(m["card"]) in cards and m["card"] not in pending:   # on their own or attached to a reply
            pending.append(m["card"])
    for cid in pending:                      # every line the agent said first, then the decisions
        _card(c, cards[str(cid)])
    print(f"{DIM}({time.time() - t0:.0f}s){END}")
    return final


def _card(c, card: dict) -> None:
    if card.get("status") not in (None, "proposed"):
        return
    print(f"  {BOLD}▸ card #{card['id']}{END}: {card['summary'][:110]}")
    if card.get("kind") == "schedule":
        print(f"    when:   {card['when']['label']}")
        print(f"    runs:   {', '.join(card.get('calls') or [])}  {DIM}(read-only, as you){END}")
        if _ask("    Schedule it? [y/N]").lower().startswith("y"):
            r = c.post(f"/api/cards/{card['id']}/apply")
            print(f"    {GREEN}scheduled{END}; see it with fs watches" if r.status_code == 200 else f"    {RED}{r.json().get('detail', 'failed')}{END}")
        else:
            c.post(f"/api/cards/{card['id']}/cancel")
            print(f"    {DIM}cancelled: nothing scheduled{END}")
        return
    imp = card.get("impact") or {}
    if card.get("kind") == "preapproval":
        for st in card.get("steps") or []:
            print(f"    · {st}")
        if card.get("can_apply"):
            if _ask("    Pre-approve it now? [y/N]").lower().startswith("y"):
                r = c.post(f"/api/cards/{card['id']}/apply")
                print(f"    {GREEN}armed{END}: it runs on its own when the watch fires, until it expires. Revoke: fs revoke {card['id']}"
                      if r.status_code == 200 else f"    {RED}{r.json().get('detail', 'failed')}{END}")
            else:
                c.post(f"/api/cards/{card['id']}/cancel")
                print(f"    {DIM}not armed: the watch will only alert you{END}")
            return
    if card.get("kind") == "experiment":
        for n, step in enumerate(card.get("steps") or [], 1):
            print(f"    {n}. {step}")
        for note in (imp.get("notes") or [])[len(card.get("steps") or []):]:
            print(f"    {DIM}{note}{END}")
    if card.get("kind") == "tool":                 # any other Flagsmith write: what it will do, checked against its schema
        print(f"    calls:  {card.get('tool')}")
        for ln in card.get("lines") or [f"{k} = {json.dumps(v, default=str)[:100]}" for k, v in (card.get("args") or {}).items()]:
            print(f"            {ln}")
    for label, k in (("now", "now"), ("after", "after"), ("reaches", "reach")):
        if imp.get(k) and imp[k] != "-":
            print(f"    {label + ':':<9}{imp[k]}")
    if card.get("can_apply"):
        permanent = (card.get("spec") or {}).get("action") == "delete"
        if _ask(f"    Apply it now? [y/N]").lower().startswith("y") and \
                (not permanent or _confirm_permanent(card["summary"], card["spec"].get("flag"))):
            before = _last_id(c)
            r = c.post(f"/api/cards/{card['id']}/apply")
            print(f"    {GREEN}applied{END}" if r.status_code == 200 else f"    {RED}{r.json().get('detail', 'failed')}{END}")
            follow = _show_new(c, before)
            if follow.rstrip().endswith("?") and sys.stdin.isatty():      # e.g. "want me to watch it or send a summary?"
                answer = input(f"{BOLD}you ›{END} ").strip()
                if answer:
                    _send(c, answer)
        else:
            c.post(f"/api/cards/{card['id']}/cancel")
            print(f"    {DIM}cancelled: nothing changed in Flagsmith{END}")
    elif card.get("can_send"):
        cands = card.get("candidates") or []
        if not cands:
            print(f"    {DIM}nobody on the team can approve this yet{END}")
            return
        top = cands[0]
        print(f"    You can't make this change yourself. Suggested approver: {top['name']} ({', '.join(top['why'][:2])})")
        if _ask(f"    Send it to {top['name'].split()[0]}? [y/N]").lower().startswith("y"):
            r = c.post(f"/api/cards/{card['id']}/send", json={"approver": top["key"], "reason": ""})
            print(f"    {GREEN}sent{END}; you'll hear when they decide" if r.status_code == 200 else f"    {RED}{r.json().get('detail')}{END}")
        else:
            c.post(f"/api/cards/{card['id']}/cancel")
            print(f"    {DIM}cancelled: nothing sent, nothing changed{END}")


def _last_id(c) -> int:
    m = c.get("/api/state?chat=self").json()["messages"]
    return m[-1]["id"] if m else 0


def _show_new(c, after: int = 0) -> str:
    time.sleep(1)
    m = c.get(f"/api/state?chat=self&after={after}").json()["messages"] if after else c.get("/api/state?chat=self").json()["messages"][-1:]
    shown = ""
    for x in m:
        if x["role"] == "assistant":
            text, _, opts = x["content"].partition("\n⟨options:")
            print(f"{BOLD}fs ›{END} {text}")
            if opts:
                print(f"     {DIM}options: {opts.rstrip('⟩').replace('|', ' · ')}{END}")
            shown = text
    return shown


def cmd_say(args, text: str, mode: str = "") -> None:
    """One request. If the agent asks something back, answer right here (Enter to leave it)."""
    c = _client(args.port)
    reply = _send(c, text, mode)
    while reply.rstrip().endswith("?") and sys.stdin.isatty():
        try:
            answer = input(f"{BOLD}you ›{END} ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not answer:
            return
        reply = _send(c, answer, mode)


def _notify(title: str, text: str, url: str = "") -> None:
    """A desktop notification (macOS / Linux). Text goes as an argument, never into a script."""
    import shutil
    import subprocess
    if sys.platform == "darwin":
        from .config import HOME
        from . import bundled
        app = Path(HOME) / "data" / "fs.app"
        src = bundled.path("notifier")
        if not app.exists() and src and shutil.which("swiftc"):       # needs the Xcode command line tools
            subprocess.run(["bash", str(src / "build.sh"), str(app)], capture_output=True)
        first, _, rest = text.partition("\n")
        if app.exists():          # fs's own notifier: listed as "fs" in Notification settings
            subprocess.run(["open", "-n", "-g", str(app), "--args", title, first[:200], rest.strip()[:200], url], capture_output=True)
        else:                     # fallback: shows as Script Editor, and only if Script Editor may notify
            subprocess.run(["osascript", "-e", "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run",
                            title, text[:240]], capture_output=True)
    elif shutil.which("notify-send"):
        subprocess.run(["notify-send", title, text[:240]], capture_output=True)


def _alert_history(c, n: int) -> None:
    """Your past alerts from the event watcher: when, how serious, what changed, who, and which watch."""
    data = c.get(f"/api/alerts?limit={n}").json()
    rows = data.get("alerts", [])
    if not rows:
        print("No alerts yet. Make one with: fs watch \"tell me if anyone edits a segment today\"")
    icon = {"critical": "🚨", "warn": "🔔", "info": "🔔"}
    for a in rows:
        b = a["body"]
        when = time.strftime("%a %d %b %H:%M", time.localtime(a["created"]))
        print(f"{DIM}{when}{END} {icon.get(a['severity'], '🔔')} {a['title']}")
        for ev in (b.get("events") or [])[1:6]:
            print(f"    • {ev}")
        for ln in (b.get("what") or [])[:6]:
            print(f"    {ln}")
        tags = ", ".join(f"#{w}" for w in b.get("watches") or [b.get("watch")] if w)
        link = (b.get("links") or {}).get("flagsmith")
        print(f"    {DIM}watch {tags}" + (f" · {link}" if link else "") + f"{END}")
    feed = (data.get("feed") or {}).get("last_event_seconds_ago")
    print(f"\n{DIM}Flagsmith's change feed: " + (f"last event {feed}s ago" if feed is not None else "no events since the agent started") + END)


def _alert_link(c, text: str) -> str:
    """Where a click on this notification goes: the matching alert in your history (or the history itself)."""
    try:
        focus = None
        if text.startswith(("🔔", "🚨")):
            latest = c.get("/api/alerts?limit=1").json().get("alerts") or []
            if latest and latest[-1]["title"] in text:
                focus = latest[-1]["id"]
        return c.get("/api/alerts/link" + (f"?focus={focus}" if focus else "")).json()["url"]
    except Exception:
        return ""


def cmd_alerts(args) -> None:
    """Stay open and show what your agent tells you on its own: watches firing, schedules, approvals."""
    if getattr(args, "history", None):
        _alert_history(_client(args.port), args.history)
        return
    if os.environ.get("FS_DAEMON"):          # as a background service: wait for the agent and a sign-in, don't exit
        said = False
        while True:
            try:
                c = _client(args.port)
                break
            except SystemExit as e:
                if not said:
                    print(f"waiting: {e}", flush=True)
                    said = True
                time.sleep(30)
    else:
        c = _client(args.port)
    msgs = c.get("/api/state?chat=self").json()["messages"]
    last, prev = (msgs[-1]["id"], msgs[-1]["role"]) if msgs else (0, "")
    print(f"Listening for alerts from your agent{' (with desktop notifications)' if not args.quiet else ''}. {DIM}Ctrl-C to stop{END}")
    while True:
        try:
            time.sleep(3)
            r = c.get(f"/api/state?chat=self&after={last}")
            if r.status_code == 401:
                if os.environ.get("FS_DAEMON"):
                    _notify("fs", "Your fs sign-in ended. Run: fs login")
                    time.sleep(600)
                    continue
                sys.exit("Your session ended (the agent restarted). Run: fs login, then fs alerts")
            for m in r.json()["messages"]:
                text = (m.get("content") or "").split("\n⟨options:")[0]
                own = m["role"] == "assistant" and (text[:1] in "🔔🛡🧭🚨🧪🙋" or prev != "user")
                if own and text:
                    print(f"\a{DIM}{time.strftime('%H:%M')}{END} {text}", flush=True)      # \a: the terminal beeps/bounces
                    if not args.quiet:
                        _notify("fs", text, _alert_link(c, text))
                last, prev = m["id"], m["role"]
        except KeyboardInterrupt:
            print()
            return
        except Exception as e:          # the agent restarting shouldn't kill the listener
            print(f"{DIM}(can't reach the agent: {type(e).__name__}; retrying){END}")
            time.sleep(5)


def _confirm_permanent(what: str, flag: str | None, given: str | None = None) -> bool:
    """Deleting can't be undone: the person types the flag's name (archive is the undoable option)."""
    if not flag:
        return True
    print(f"    {RED}This can't be undone:{END} {what}. (Archiving instead can be undone: fs do \"archive {flag}\")")
    typed = given if given is not None else (input(f"    Type the flag name to confirm ({flag}): ").strip() if sys.stdin.isatty() else "")
    if typed != flag:
        print(f"    {DIM}not confirmed: nothing changed{END}")
        return False
    return True


def cmd_approvals(args) -> int:
    """Requests waiting on you."""
    c = _client(args.port)
    rows = c.get("/api/approvals").json()["approvals"]
    if not rows:
        print("Nothing is waiting for your approval.")
        return 0
    for r in rows:
        ago = int((time.time() - r["asked"]) // 60)
        print(f"{BOLD}#{r['id']}{END}  {r['from']} wants: {r['summary']}" + (f"  {RED}(permanent){END}" if r["permanent"] else ""))
        for st in r.get("steps") or []:
            print(f"      · {st}")
        if r["reason"]:
            print(f"      reason: {r['reason']}")
        if r["why_you"]:
            print(f"      {DIM}why you: {', '.join(r['why_you'][:3])}{END}")
        print(f"      {DIM}asked {ago} min ago · fs approve {r['id']} · fs decline {r['id']}{END}")
    return 0


def cmd_decide(args, approve: bool) -> int:
    c = _client(args.port)
    rows = {r["id"]: r for r in c.get("/api/approvals").json()["approvals"]}
    r = rows.get(args.id)
    if not r:
        sys.exit(f"Nothing waiting on you with #{args.id}. See: fs approvals")
    if approve and r["permanent"] and not _confirm_permanent(r["summary"], r["flag"], args.confirm):
        return 1
    res = c.post(f"/api/cards/{args.id}/decide", json={"approve": approve, "note": args.note or ""})
    if res.status_code != 200:
        print(f"{RED}{res.json().get('detail', 'failed')}{END}")
        return 1
    if not approve:
        print(f"Declined #{args.id}. {r['from'].split()[0]} has been told." + (f" Note: {args.note}" if args.note else ""))
    elif res.json().get("ok", True):
        print(f"{GREEN}Approved #{args.id}{END}: {r['summary']}. It ran with your Flagsmith access, for this card only; "
              f"{r['from'].split()[0]} has been told.")
    else:
        print(f"{RED}Approved, but Flagsmith refused it{END}: {r['from'].split()[0]} has been told. See fs alerts --history")
    return 0


def cmd_vscode(args) -> int:
    """Build the VS Code extension from this install and add it to VS Code."""
    from . import bundled
    from .config import HOME
    vsix = bundled.build_vsix(Path(HOME) / "data")
    print(f"Built {vsix}")
    if args.action == "build":
        return 0
    code = bundled.code_cli()
    if not code:
        print(f"{RED}VS Code's `code` command wasn't found.{END} In VS Code: Extensions → ⋯ → Install from VSIX… → {vsix}")
        return 1
    r = subprocess.run([code, "--install-extension", str(vsix), "--force"], capture_output=True, text=True)
    print(f"{GREEN}Installed in VS Code.{END} Reload the window (Developer: Reload Window); look for the bell."
          if r.returncode == 0 else f"{RED}VS Code refused:{END} {(r.stderr or r.stdout).strip()[:300]}")
    return r.returncode


def cmd_connect(args) -> int:
    """Connect Flagsmith's change feed to this fs, with your own Flagsmith sign-in (no admin password file)."""
    c = _client(args.port)
    url = args.url or "http://host.docker.internal:8800"
    r = c.post("/api/connect-feed", json={"url": url.rstrip("/") + "/api/hooks/flagsmith", "remove": args.remove})
    d = r.json()
    for line in d.get("done", []):
        print(f"  {GREEN}✓{END} {line}")
    for line in d.get("skipped", []):
        print(f"  {DIM}· {line}{END}")
    for line in d.get("failed", []):
        print(f"  {RED}✗{END} {line}")
    if not args.remove and d.get("done"):
        print(f"\nFlagsmith will send changes to {url}. Check it arrives: change any flag, then {BOLD}fs alerts --history{END}.")
    return 0 if not d.get("failed") else 1


def cmd_revoke(args) -> int:
    c = _client(args.port)
    r = c.post(f"/api/preapprovals/{args.id}/revoke")
    print(f"{GREEN}Revoked #{args.id}{END}: it won't run on its own any more (the watch still alerts you)."
          if r.status_code == 200 else f"{RED}{r.json().get('detail', 'not found')}{END}")
    return 0 if r.status_code == 200 else 1


def cmd_whoami(args) -> int:
    """Your sign-in, for the VS Code extension (and scripts): where the agent is and how to reach your alerts."""
    import json as _j
    f = _session_file()
    if not f.exists():
        print(_j.dumps({"signed_in": False, "error": "Not signed in. Run: fs login"}) if args.json else "Not signed in. Run: fs login")
        return 1
    d = _j.loads(f.read_text())
    url = f"http://localhost:{args.port or d.get('port', 8800)}"
    out = {"signed_in": True, "email": d.get("email"), "url": url, "sid": d["sid"]}
    from . import repo_binding
    b = repo_binding.load()
    if b:
        out["flagsmith_json"] = {k: b[k] for k in ("path", "project", "environment")}
    try:
        c = _client(args.port)
        out["history"] = c.get("/api/alerts/link").json()["url"]
    except SystemExit as e:
        out.update(signed_in=False, error=str(e))
    print(_j.dumps(out) if args.json else (f"{out['email']} · {url}" + (f" · repo bound to project {b['project']!r} ({b['path']})" if b else "")
                                           if out["signed_in"] else out["error"]))
    return 0 if out["signed_in"] else 1


def cmd_daemon(args) -> int:
    from . import daemon
    jobs = [args.job] if args.job else list(daemon.JOBS)
    if args.action == "install":
        print(f"{BOLD}fs daemon{END}: running fs in the background")
        daemon.install(jobs)
        if "agent" in jobs and daemon.wait_running("agent"):
            import httpx
            for _ in range(60):
                try:
                    if httpx.get("http://localhost:8800/", timeout=2).status_code == 200:
                        print(f"  {GREEN}agent answering on http://localhost:8800{END}")
                        break
                except httpx.HTTPError:
                    time.sleep(1)
            else:
                print(f"  {RED}agent didn't answer yet{END}: fs daemon logs agent")
        if not _session_file().exists():
            print(f"  alerts will start once you sign in: {BOLD}fs login{END}")
        print(f"Stop it any time: {BOLD}fs daemon uninstall{END}")
    elif args.action == "uninstall":
        daemon.uninstall(jobs)
    elif args.action == "restart":
        daemon.install(jobs)                 # install replaces the running copy (and picks up any change)
    elif args.action == "logs":
        for j in jobs:
            print(f"{BOLD}── {j} ──{END}")
            daemon.logs(j)
    else:
        return 1 if daemon.status() else 0
    return 0


def cmd_watches(args) -> None:
    """Everything your agent is watching or will do later."""
    c = _client(args.port)
    ws = c.get("/api/watches").json()["watches"]
    ss = c.get("/api/schedules").json()["schedules"]
    print(f"{BOLD}Watching{END}" + ("" if ws else f"  {DIM}nothing{END}"))
    for w in ws:
        print(f"  #{str(w['id']):<4} {w['describe']}  {DIM}{'ends ' + w['until'] if w['until'] else 'until you stop it'}{END}")
    print(f"{BOLD}Scheduled{END}" + ("" if ss else f"  {DIM}nothing{END}"))
    for x in ss:
        when = f"next in {x['next_in']}" if x["next_in"] else ("paused" if not x["enabled"] else "done")
        print(f"  s{x['id']:<3} {x['describe']}  {DIM}{when}{END}")
    pas = c.get("/api/preapprovals").json().get("preapprovals", [])
    if pas:
        print(f"{BOLD}Pre-approved actions{END}")
        for p in pas:
            until = time.strftime("%a %d %b %H:%M", time.localtime(p["valid_until"]))
            state = {"armed": f"armed until {until}", "pending": "waiting for approval", "expired": f"expired {until}"}.get(p["status"], p["status"])
            who = f" · by {p['approver']}" if p.get("approver") else ""
            print(f"  #{p['card']:<4} {p['what']}  {DIM}{state}{who} · {p['runs_left']} run(s) left · fs revoke {p['card']}{END}")
    if ws or ss:
        print(f"{DIM}Stop one: fs stop <number>  (a schedule: fs stop s<number>){END}")


def cmd_stop(args) -> None:
    c = _client(args.port)
    i = args.id.lstrip("#")
    if i.lower().startswith("s"):
        r = c.post(f"/api/schedules/{int(i[1:])}/delete")
    else:
        r = c.post(f"/api/watches/{i}/stop")          # 3 (or the older e3)
    print(f"{GREEN}Stopped {args.id if i.lower().startswith('s') else '#' + i.lstrip('eE')}{END}" if r.status_code == 200 else f"{RED}{r.json().get('detail', 'not found')}{END}")


def cmd_chat(args) -> None:
    """A conversation with your agent (fs login first)."""
    c = _client(args.port)
    print(f"Chatting with your Flagsmith agent. {DIM}/quit to leave{END}\n")
    while True:
        try:
            text = input(f"{BOLD}you ›{END} ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if text in ("/quit", "/exit", "quit", "exit"):
            break
        if text:
            _send(c, text)
            print()


def _main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="fs", description="A personal Flagsmith agent for everyone on your team.")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("init", help="connect your Flagsmith and choose a model")
    up = sub.add_parser("up", help="start Flagsmith's MCP server and the agents")
    up.add_argument("--port", type=int)
    sub.add_parser("doctor", help="check that everything is ready")
    ch = sub.add_parser("chat", help="chat with your agent in the terminal")
    ch.add_argument("--port", type=int)
    sub.add_parser("version", help="print the version")
    dm = sub.add_parser("daemon", help="run fs in the background: install | uninstall | status | logs | restart")
    dm.add_argument("action", choices=["install", "uninstall", "status", "logs", "restart"])
    dm.add_argument("job", nargs="?", choices=["agent", "alerts"], help="just one of the two jobs")
    sub.add_parser("approvals", help="requests waiting for your approval").add_argument("--port", type=int)
    for verb, helptext in (("approve", "approve a request (runs with your access, for that card only)"), ("decline", "decline a request")):
        d = sub.add_parser(verb, help=helptext)
        d.add_argument("id", type=lambda x: int(x.lstrip("#")))
        d.add_argument("--note", default="")
        d.add_argument("--confirm", help="for permanent deletes: the flag's name (otherwise you're asked)")
        d.add_argument("--port", type=int)
    rv = sub.add_parser("revoke", help="revoke a pre-approval (it stops running on its own)")
    rv.add_argument("id", type=lambda x: int(x.lstrip("#")))
    rv.add_argument("--port", type=int)
    vs = sub.add_parser("vscode", help="install the VS Code extension (or just build it)")
    vs.add_argument("action", choices=["install", "build"], nargs="?", default="install")
    cn = sub.add_parser("connect", help="connect Flagsmith's change feed to this fs (needs Flagsmith admin rights)")
    cn.add_argument("--url", help="where Flagsmith can reach this fs (default: http://host.docker.internal:8800, "
                                  "for Flagsmith in Docker on this machine; Flagsmith Cloud needs a public URL or tunnel)")
    cn.add_argument("--remove", action="store_true", help="disconnect it again")
    cn.add_argument("--port", type=int)
    wh = sub.add_parser("whoami", help="who you're signed in as (--json for editors and scripts)")
    wh.add_argument("--json", action="store_true")
    wh.add_argument("--port", type=int)
    wl = sub.add_parser("watches", help="list everything being watched or scheduled")
    wl.add_argument("--port", type=int)
    sp = sub.add_parser("stop", help="stop a watch (fs stop 3) or a schedule (fs stop s2)")
    sp.add_argument("id")
    sp.add_argument("--port", type=int)
    al = sub.add_parser("alerts", help="stay open and show alerts from your watches and schedules")
    al.add_argument("--quiet", action="store_true", help="terminal only, no desktop notifications")
    al.add_argument("--history", nargs="?", const=20, type=int, metavar="N", help="show your last N alerts (default 20) and exit")
    al.add_argument("--port", type=int)
    lg = sub.add_parser("login", help="sign in to your agent once (saved for later commands)")
    lg.add_argument("--port", type=int)
    for verb, helptext in (("watch", "watch anything in Flagsmith, in plain words"), ("schedule", "do something later or on repeat"),
                           ("do", "do something now (you confirm first)"), ("ask", "ask a question")):
        v = sub.add_parser(verb, help=helptext)
        v.add_argument("text", nargs="+")
        v.add_argument("--port", type=int)
    argv = list(sys.argv[1:] if argv is None else argv)
    known = {"init", "up", "doctor", "chat", "version", "login", "alerts", "watches", "stop", "daemon", "whoami", "approvals", "approve", "decline", "vscode", "connect", "revoke", "watch", "schedule", "do", "ask", "-h", "--help"}
    if argv and argv[0] in ("mcp", "jobs", "log"):
        sys.exit(f"fs {argv[0]} isn't built yet. For now: keep `fs up` (the agent) and `fs alerts` (notifications) running.")
    bare = bool(argv) and argv[0] not in known
    if bare:                                   # fs "anything in plain words": the whole agent, like fs chat
        argv = ["ask", *argv]
    args = p.parse_args(argv)
    if bare:
        args.cmd = "chat-once"
    if args.cmd == "chat-once":
        cmd_say(args, " ".join(args.text), "")
        return 0
    if args.cmd in ("watch", "schedule", "do", "ask"):
        cmd_say(args, " ".join(args.text), args.cmd)     # the verb picks the agent's tools: ask reads, do changes (as cards)
        return 0
    if args.cmd == "daemon":
        return cmd_daemon(args)
    if args.cmd == "whoami":
        return cmd_whoami(args)
    if args.cmd == "revoke":
        return cmd_revoke(args)
    if args.cmd == "vscode":
        return cmd_vscode(args)
    if args.cmd == "connect":
        return cmd_connect(args)
    if args.cmd == "approvals":
        return cmd_approvals(args)
    if args.cmd in ("approve", "decline"):
        return cmd_decide(args, args.cmd == "approve")
    if args.cmd == "watches":
        cmd_watches(args)
        return 0
    if args.cmd == "stop":
        cmd_stop(args)
        return 0
    if args.cmd == "alerts":
        cmd_alerts(args)
        return 0
    if args.cmd == "login":
        cmd_login(args)
        return 0
    if args.cmd == "init":
        cmd_init(args)
    elif args.cmd == "up":
        cmd_up(args)
    elif args.cmd == "doctor":
        return cmd_doctor(args)
    elif args.cmd == "chat":
        cmd_chat(args)
    elif args.cmd == "version":
        from importlib.metadata import version
        try:
            print(version("fs-agent"))
        except Exception:
            print("0.1.0 (from source)")
    else:
        p.print_help()
    return 0



def main(argv=None):
    """fs: errors you can act on, never a traceback for a network hiccup."""
    import httpx
    try:
        return _main(argv)
    except httpx.TransportError:
        sys.exit("Lost the connection to your fs agent (it may be restarting). Try again in a moment, or check: fs daemon status")
    except KeyboardInterrupt:
        print()
        return 130


if __name__ == "__main__":
    sys.exit(main())
