"""Company directory (LDAP): titles, teams, managers. Read with a read-only account kept in the vault.

Connect it once (an admin action):  .venv/bin/python scripts/connect_directory.py
People are matched to Flagsmith members by email.
"""
from __future__ import annotations

import time

from ldap3 import Connection, Server

from .. import vault

CONNECTOR = "ldap"
_CACHE: dict = {"at": 0.0, "people": {}, "teams": {}}


def connected() -> bool:
    return vault.get(vault.ORG, CONNECTOR) is not None


def _load(max_age: float = 60) -> dict:
    if time.time() - _CACHE["at"] < max_age:
        return _CACHE
    cfg = vault.get(vault.ORG, CONNECTOR)
    if not cfg:
        return _CACHE
    c = Connection(Server(cfg["url"], connect_timeout=3), cfg["bind_dn"], cfg["password"], auto_bind=True, receive_timeout=5)
    try:
        c.search(cfg["people_dn"], "(objectClass=inetOrgPerson)", attributes=["uid", "cn", "mail", "title", "manager", "departmentNumber"])
        people = {}
        for e in c.entries:
            people[e.entry_dn] = {"dn": e.entry_dn, "name": str(e.cn), "email": str(e.mail).lower() if e.mail else "",
                                  "title": str(e.title) if e.title else "", "team": str(e.departmentNumber) if e.departmentNumber else "",
                                  "manager_dn": str(e.manager) if e.manager else None}
        c.search(cfg["teams_dn"], "(objectClass=groupOfNames)", attributes=["cn", "description", "member"])
        teams = {str(e.cn): {"name": str(e.cn), "description": str(e.description) if e.description else "",
                             "members": [str(m) for m in e.member]} for e in c.entries}
    finally:
        c.unbind()
    _CACHE.update(at=time.time(), people=people, teams=teams)
    return _CACHE


def _by_email(email: str) -> dict | None:
    return next((p for p in _load()["people"].values() if p["email"] == (email or "").lower()), None)


def person(email: str) -> dict | None:
    p = _by_email(email)
    if not p:
        return None
    m = _load()["people"].get(p["manager_dn"]) if p["manager_dn"] else None
    return {"name": p["name"], "email": p["email"], "title": p["title"], "team": p["team"],
            "manager": {"name": m["name"], "email": m["email"], "title": m["title"]} if m else None}


def manager_chain(email: str) -> list[dict]:
    chain, p, seen = [], _by_email(email), set()
    while p and p["manager_dn"] and p["manager_dn"] not in seen:
        seen.add(p["manager_dn"])
        p = _load()["people"].get(p["manager_dn"])
        if p:
            chain.append({"name": p["name"], "email": p["email"], "title": p["title"]})
    return chain


def team(name: str) -> dict | None:
    t = _load()["teams"].get((name or "").lower())
    if not t:
        return None
    ppl = _load()["people"]
    return {"team": t["name"], "description": t["description"],
            "members": [{"name": ppl[d]["name"], "email": ppl[d]["email"], "title": ppl[d]["title"]} for d in t["members"] if d in ppl]}


def reports(email: str) -> list[dict]:
    p = _by_email(email)
    return [{"name": x["name"], "email": x["email"], "title": x["title"]} for x in _load()["people"].values()
            if p and x["manager_dn"] == p["dn"]]


def teams() -> list[str]:
    return sorted(_load()["teams"])
