"""SQLite storage: chat history, memory, change cards and requests between assistants, presence, directory."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

# tests run their own app on another port with their own database, so they never touch real chats
from .config import CFG as _CFG  # noqa: E402
DB = Path(_CFG["server"]["db"])   # ASSISTANT_DB overrides it (the tests use their own database)
SCHEMA = """
-- One conversation per (owner, peer). peer "self" = the owner's own assistant; otherwise another
-- person's key = the chat with that person's assistant. role: user | assistant | peer | system
CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY, owner TEXT, peer TEXT, role TEXT, content TEXT, card INTEGER, ts REAL);
CREATE TABLE IF NOT EXISTS pins (owner TEXT, peer TEXT, PRIMARY KEY (owner, peer));
CREATE TABLE IF NOT EXISTS reads (owner TEXT, peer TEXT, last INTEGER, PRIMARY KEY (owner, peer));
CREATE TABLE IF NOT EXISTS memory (id INTEGER PRIMARY KEY, owner TEXT, scope TEXT, text TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS cards (
  id INTEGER PRIMARY KEY, owner TEXT, spec TEXT, summary TEXT, impact TEXT, reason TEXT,
  status TEXT,            -- proposed | sent | approved | executed | declined | failed | cancelled | expired
  needs TEXT,             -- self | approval
  approver TEXT, candidates TEXT, decided_by TEXT, decision_note TEXT, result TEXT,
  original_spec TEXT, created REAL, updated REAL);
CREATE TABLE IF NOT EXISTS presence (who TEXT PRIMARY KEY, seen REAL);
CREATE TABLE IF NOT EXISTS directory (who TEXT PRIMARY KEY, perms TEXT, verified REAL);
"""


class _Conn:
    """A database connection that closes itself. sqlite3's own `with connection:` only commits and leaves the file
    open, so long-running loops leaked one handle per use until the process hit its open-file limit."""
    __slots__ = ("_c",)

    def __init__(self, c: sqlite3.Connection):
        self._c = c

    def __enter__(self) -> sqlite3.Connection:
        return self._c

    def __exit__(self, exc_type, exc, tb) -> bool:
        try:
            self._c.rollback() if exc_type else self._c.commit()
        finally:
            self._c.close()
        return False

    def __getattr__(self, name):
        return getattr(self._c, name)

    def __del__(self):
        try:
            self._c.close()
        except Exception:
            pass


def conn() -> _Conn:
    DB.parent.mkdir(exist_ok=True)
    c = sqlite3.connect(DB, timeout=10)
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    return _Conn(c)


def now():
    return round(time.time(), 3)


# ---- messages ----
def add_message(owner, peer, role, content, card=None):
    with conn() as c:
        cur = c.execute("INSERT INTO messages(owner, peer, role, content, card, ts) VALUES (?,?,?,?,?,?)",
                        (owner, peer, role, content, card, now()))
        return cur.lastrowid


def set_reaction(msg_id, emoji):
    with conn() as c:
        try:
            c.execute("ALTER TABLE messages ADD COLUMN reaction TEXT")
        except Exception:
            pass
        c.execute("UPDATE messages SET reaction=? WHERE id=?", (emoji, msg_id))


def reactions(owner, peer, limit=40):
    with conn() as c:
        try:
            rows = c.execute("SELECT id, reaction FROM messages WHERE owner=? AND peer=? AND role='user' AND reaction IS NOT NULL "
                             "ORDER BY id DESC LIMIT ?", (owner, peer, limit)).fetchall()
        except Exception:
            return {}
    return {r["id"]: r["reaction"] for r in rows}


def messages(owner, peer, after=0, limit=400):
    with conn() as c:
        rows = c.execute("SELECT * FROM messages WHERE owner=? AND peer=? AND id>? ORDER BY id DESC LIMIT ?",
                         (owner, peer, after, limit)).fetchall()
    return [dict(r) for r in reversed(rows)]


def chats(owner):
    """Conversations with their last message and unread count."""
    with conn() as c:
        rows = c.execute("""SELECT m.peer, m.id, m.role, m.content, m.ts,
                              (SELECT COUNT(*) FROM messages x WHERE x.owner=m.owner AND x.peer=m.peer AND x.role!='user'
                                 AND x.id > COALESCE((SELECT last FROM reads r WHERE r.owner=m.owner AND r.peer=m.peer), 0)) AS unread
                            FROM messages m WHERE m.owner=? AND m.id = (SELECT MAX(id) FROM messages y WHERE y.owner=m.owner AND y.peer=m.peer)""",
                         (owner,)).fetchall()
        pins = {r["peer"] for r in c.execute("SELECT peer FROM pins WHERE owner=?", (owner,))}
    return [dict(r) | {"pinned": r["peer"] in pins} for r in rows], pins


def mark_read(owner, peer):
    with conn() as c:
        last = c.execute("SELECT MAX(id) FROM messages WHERE owner=? AND peer=?", (owner, peer)).fetchone()[0] or 0
        c.execute("INSERT INTO reads(owner, peer, last) VALUES (?,?,?) ON CONFLICT(owner, peer) DO UPDATE SET last=excluded.last",
                  (owner, peer, last))


def set_pin(owner, peer, pinned: bool):
    with conn() as c:
        if pinned:
            c.execute("INSERT OR IGNORE INTO pins(owner, peer) VALUES (?,?)", (owner, peer))
        else:
            c.execute("DELETE FROM pins WHERE owner=? AND peer=?", (owner, peer))


def ensure_default_pin(owner):
    """Your own assistant starts pinned (once); after that it's your choice."""
    with conn() as c:
        seen = c.execute("SELECT 1 FROM memory WHERE owner=? AND scope='_pin_init'", (owner,)).fetchone()
        if not seen:
            c.execute("INSERT OR IGNORE INTO pins(owner, peer) VALUES (?, 'self')", (owner,))
            c.execute("INSERT INTO memory(owner, scope, text, ts) VALUES (?, '_pin_init', '', ?)", (owner, now()))


# ---- memory ----
def remember(owner, text, scope="personal"):
    with conn() as c:
        c.execute("INSERT INTO memory(owner, scope, text, ts) VALUES (?,?,?,?)", (owner, scope, text, now()))


def memories(owner):
    with conn() as c:
        rows = c.execute("SELECT * FROM memory WHERE ((owner=? AND scope='personal') OR scope='team') ORDER BY id", (owner,)).fetchall()
    return [dict(r) for r in rows]


# ---- cards ----
def create_card(owner, spec, summary, impact, needs, candidates=None, reason=""):
    with conn() as c:
        cur = c.execute("""INSERT INTO cards(owner, spec, summary, impact, reason, status, needs, candidates, original_spec, created, updated)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                        (owner, json.dumps(spec), summary, json.dumps(impact), reason, "proposed", needs,
                         json.dumps(candidates or []), json.dumps(spec), now(), now()))
        return cur.lastrowid


def card(cid):
    with conn() as c:
        r = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
    return _card(r) if r else None


def _card(r):
    d = dict(r)
    for k in ("spec", "impact", "candidates", "original_spec"):
        d[k] = json.loads(d[k]) if d[k] else None
    return d


def update_card(cid, **fields):
    fields["updated"] = now()
    for k in ("spec", "impact", "candidates"):
        if k in fields and not isinstance(fields[k], str):
            fields[k] = json.dumps(fields[k])
    with conn() as c:
        c.execute(f"UPDATE cards SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?", (*fields.values(), cid))


def cards_for(who):
    with conn() as c:
        mine = c.execute("SELECT * FROM cards WHERE owner=? ORDER BY id DESC LIMIT 50", (who,)).fetchall()
        inbox = c.execute("SELECT * FROM cards WHERE approver=? AND status IN ('sent','approved','executed','declined','failed') "
                          "ORDER BY id DESC LIMIT 50", (who,)).fetchall()
    return [_card(r) for r in mine], [_card(r) for r in inbox]


def pending_counts():
    with conn() as c:
        rows = c.execute("SELECT approver, COUNT(*) n FROM cards WHERE status='sent' GROUP BY approver").fetchall()
    return {r["approver"]: r["n"] for r in rows}


# ---- presence / directory ----
def touch(who):
    with conn() as c:
        c.execute("INSERT INTO presence(who, seen) VALUES (?,?) ON CONFLICT(who) DO UPDATE SET seen=excluded.seen", (who, now()))


def presence():
    t = time.time()
    with conn() as c:
        return {r["who"]: t - r["seen"] for r in c.execute("SELECT * FROM presence")}


def publish_permissions(who, perms):
    with conn() as c:
        c.execute("INSERT INTO directory(who, perms, verified) VALUES (?,?,?) ON CONFLICT(who) DO UPDATE SET perms=excluded.perms, verified=excluded.verified",
                  (who, json.dumps(perms), now()))


def directory():
    with conn() as c:
        return {r["who"]: json.loads(r["perms"]) for r in c.execute("SELECT * FROM directory")}
