"""The alert history page: where a notification click lands.

    /alerts?u=<person>&t=<token>[&focus=<alert id>]

The token is an HMAC of the person's key with the vault's master key, so a notification link opens that person's
alert history without a sign-in, and only theirs, only on this machine's agent. Nothing on this page can change Flagsmith.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import time

from . import team, vault


def token(owner: str) -> str:
    return hmac.new(vault._master_key(), b"alert-history:" + owner.encode(), hashlib.sha256).hexdigest()[:32]


def valid(owner: str, t: str) -> bool:
    return bool(owner and t) and hmac.compare_digest(token(owner), t)


def link(base: str, owner: str, focus: int | None = None) -> str:
    return f"{base}/alerts?u={owner}&t={token(owner)}" + (f"&focus={focus}#a{focus}" if focus else "")


CSS = """
:root { --bg:#f7f7f5; --card:#fff; --ink:#1d1d1b; --dim:#6b6b66; --line:#e4e3de; --warn:#b45309; --crit:#b91c1c; --info:#2563eb;
        --hl:#fef3c7; --mono:ui-monospace,SFMono-Regular,Menlo,monospace; }
@media (prefers-color-scheme: dark) { :root { --bg:#151514; --card:#1f1f1d; --ink:#ecebe6; --dim:#9a9993; --line:#33332f;
        --warn:#f59e0b; --crit:#f87171; --info:#60a5fa; --hl:#3a3218; } }
* { box-sizing:border-box } body { margin:0; background:var(--bg); color:var(--ink);
  font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif }
main { max-width:760px; margin:0 auto; padding:24px 16px 64px }
h1 { font-size:20px; margin:0 0 4px } .sub { color:var(--dim); margin:0 0 20px; font-size:13px }
.a { background:var(--card); border:1px solid var(--line); border-left:4px solid var(--info); border-radius:8px;
     padding:12px 14px; margin:0 0 10px; scroll-margin-top:16px }
.a.warn { border-left-color:var(--warn) } .a.critical { border-left-color:var(--crit) }
.a.focus { background:var(--hl) }
.t { font-weight:600 } .when { color:var(--dim); font-size:12px; float:right; margin-left:12px }
.diff { font-family:var(--mono); font-size:13px; margin:6px 0 0; padding:6px 8px; background:var(--bg); border-radius:6px;
        white-space:pre-wrap; overflow-wrap:anywhere }
.ev { margin:4px 0 0; padding-left:18px; color:var(--dim); font-size:13px }
.meta { color:var(--dim); font-size:12px; margin-top:6px } .meta a { color:var(--info) }
.empty { color:var(--dim); padding:24px 0 }
"""


def render(owner: str, rows: list[dict], focus: int | None, feed_ago: int | None) -> str:
    name = html.escape(team.name(owner) if owner in team.PEOPLE else owner)
    out = []
    for r in rows:
        b = json.loads(r["body"]) if isinstance(r["body"], str) else r["body"]
        when = time.strftime("%a %d %b · %H:%M:%S", time.localtime(r["created"]))
        cls = f"a {html.escape(r['severity'] or 'info')}" + (" focus" if focus == r["id"] else "")
        events = "".join(f"<li>{html.escape(e)}</li>" for e in (b.get("events") or [])[1:8])
        diff = "\n".join(html.escape(x) for x in (b.get("what") or [])[:12])
        tags = ", ".join(f"#e{w}" for w in b.get("watches") or [b.get("watch")])
        why = b.get("why")
        why = "; ".join(dict.fromkeys(why)) if isinstance(why, list) else (why or "")   # same words from two watches: once
        fl = (b.get("links") or {}).get("flagsmith")
        out.append(
            f'<section class="{cls}" id="a{r["id"]}"><span class="when">{when}</span>'
            f'<div class="t">{"🚨" if r["severity"] == "critical" else "🔔"} {html.escape(r["title"])}</div>'
            + (f'<ul class="ev">{events}</ul>' if events else "")
            + (f'<div class="diff">{diff}</div>' if diff else "")
            + f'<div class="meta">watch {html.escape(tags)}' + (f" · you asked: “{html.escape(why[:160])}”" if why else "")
            + (f' · <a href="{html.escape(fl)}" target="_blank">open in Flagsmith</a>' if fl else "") + "</div></section>")
    feed = f"Flagsmith's change feed: last event {feed_ago}s ago" if feed_ago is not None else "No events since the agent started"
    body = "".join(out) or '<p class="empty">No alerts yet. Create one with <code>fs watch "…"</code>.</p>'
    scroll = f"<script>document.getElementById('a{focus}')?.scrollIntoView({{block:'start'}})</script>" if focus else ""
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="30"><title>fs alerts</title><style>{CSS}</style></head>
<body><main><h1>Alerts</h1><p class="sub">{name} · newest first · {html.escape(feed)} · refreshes every 30 s</p>{body}</main>{scroll}</body></html>"""
