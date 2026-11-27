"""Connector credentials, encrypted at rest.

- Each secret is encrypted with AES-256-GCM. The owner, connector and name are bound in as associated data, so a
  ciphertext copied onto someone else's row won't decrypt.
- The master key never sits next to the data: it lives in the macOS Keychain (keyring) or, on a server, in the
  AGENT_VAULT_KEY environment variable (base64, 32 bytes). A copied database is useless without it.
- Owners: a person's key for personal credentials, "_org" for shared ones (e.g. the directory's read-only account).
- Secrets never go to the model, the browser or the logs; callers get them only to make a connector call in code.
"""
from __future__ import annotations

import base64
import json
import os
import time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import store

SERVICE, ACCOUNT = "flagsmith-agents", "vault-master-key"
ORG = "_org"
_KEY: bytes | None = None


class VaultLocked(RuntimeError):
    """The macOS Keychain (or other OS keyring) refused to hand over the vault key."""


def _master_key() -> bytes:
    global _KEY
    if _KEY:
        return _KEY
    env = os.environ.get("AGENT_VAULT_KEY")
    if env:
        _KEY = base64.b64decode(env)
    else:
        import keyring
        import keyring.errors
        try:
            k = keyring.get_password(SERVICE, ACCOUNT)
            if not k:
                k = base64.b64encode(AESGCM.generate_key(bit_length=256)).decode()
                keyring.set_password(SERVICE, ACCOUNT, k)
        except keyring.errors.KeyringError as e:
            raise VaultLocked("Your Keychain didn't let the agent read its vault key. Sign in again and, when macOS "
                              "asks about the 'fs-agent' Keychain item, enter your Mac password and click Always Allow. "
                              f"({e})") from e
        _KEY = base64.b64decode(k)
    if len(_KEY) != 32:
        raise RuntimeError("the vault key must be 32 bytes")
    return _KEY


def _table(c):
    c.execute("""CREATE TABLE IF NOT EXISTS credentials (owner TEXT, connector TEXT, nonce BLOB, secret BLOB, label TEXT,
                 created REAL, last_used REAL, PRIMARY KEY (owner, connector))""")


def _aad(owner: str, connector: str) -> bytes:
    return f"{owner}|{connector}".encode()


def put(owner: str, connector: str, data: dict, label: str = "") -> None:
    nonce = os.urandom(12)
    ct = AESGCM(_master_key()).encrypt(nonce, json.dumps(data).encode(), _aad(owner, connector))
    with store.conn() as c:
        _table(c)
        c.execute("""INSERT INTO credentials VALUES (?,?,?,?,?,?,NULL) ON CONFLICT(owner, connector)
                     DO UPDATE SET nonce=excluded.nonce, secret=excluded.secret, label=excluded.label, created=excluded.created""",
                  (owner, connector, nonce, ct, label, time.time()))


def get(owner: str, connector: str) -> dict | None:
    with store.conn() as c:
        _table(c)
        r = c.execute("SELECT nonce, secret FROM credentials WHERE owner=? AND connector=?", (owner, connector)).fetchone()
        if not r:
            return None
        c.execute("UPDATE credentials SET last_used=? WHERE owner=? AND connector=?", (time.time(), owner, connector))
    return json.loads(AESGCM(_master_key()).decrypt(r["nonce"], r["secret"], _aad(owner, connector)))


def delete(owner: str, connector: str) -> bool:
    with store.conn() as c:
        _table(c)
        return c.execute("DELETE FROM credentials WHERE owner=? AND connector=?", (owner, connector)).rowcount > 0


def listing(owner: str) -> list[dict]:
    """What's connected for this person (and shared ones), without any secret."""
    with store.conn() as c:
        _table(c)
        rows = c.execute("SELECT owner, connector, label, created, last_used FROM credentials WHERE owner IN (?, ?)",
                         (owner, ORG)).fetchall()
    return [{"connector": r["connector"], "shared": r["owner"] == ORG, "label": r["label"], "connected": r["created"],
             "last_used": r["last_used"]} for r in rows]
