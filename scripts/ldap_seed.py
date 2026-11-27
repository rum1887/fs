"""Load the demo company tree into the local directory (idempotent).

    .venv/bin/python scripts/ldap_seed.py

Shipyard's org chart. People who use Flagsmith are linked by email; managers don't need a Flagsmith account.
"""
from pathlib import Path

from ldap3 import ALL, MODIFY_REPLACE, Connection, Server

ROOT = Path(__file__).resolve().parent.parent
E = dict(l.split("=", 1) for l in (ROOT / ".ldap.env").read_text().splitlines() if "=" in l)
BASE = E["LDAP_BASE_DN"]
P, T = f"ou=people,{BASE}", f"ou=teams,{BASE}"

# uid, first, last, title, team, manager uid
PEOPLE = [
    ("ada", "Ada", "Lovelead", "Head of Engineering", None, None),
    ("cara", "Cara", "Checkout", "Engineering Manager, Checkout", "checkout", "ada"),
    ("sam", "Sam", "Searchwell", "Engineering Manager, Search", "search", "ada"),
    ("smith", "Smith", "Rollbackson", "SRE Lead", "sre", "ada"),
    ("flag", "Flag", "Shipworth", "Senior Software Engineer", "checkout", "cara"),
    ("commit", "Commit", "Pushington", "Software Engineer", "checkout", "cara"),
    ("merge", "Merge", "Conflicto", "Software Engineer", "search", "sam"),
    ("debug", "Debug", "Malone", "Software Engineer", "search", "sam"),
    ("patch", "Patch", "Hotfixley", "Site Reliability Engineer", "sre", "smith"),
    ("hotfix", "Hotfix", "McPager", "Site Reliability Engineer", "sre", "smith"),
    ("revert", "Revert", "Nightowl", "Site Reliability Engineer", "sre", "smith"),
]
TEAMS = {"checkout": "Checkout: payments and the checkout flow", "search": "Search and catalog",
         "sre": "Site reliability: runs Production"}

c = Connection(Server(E["LDAP_URL"], get_info=ALL), f"cn=admin,{BASE}", E["LDAP_ADMIN_PASSWORD"], auto_bind=True)
for ou in ("people", "teams"):
    c.add(f"ou={ou},{BASE}", "organizationalUnit")
for uid, first, last, title, team, mgr in PEOPLE:
    dn = f"uid={uid},{P}"
    attrs = {"cn": f"{first} {last}", "givenName": first, "sn": last, "mail": f"{uid}@shipyard.test", "title": title,
             "uid": uid, "departmentNumber": team or "leadership"}
    if mgr:
        attrs["manager"] = f"uid={mgr},{P}"
    if not c.add(dn, ["inetOrgPerson"], attrs):
        c.modify(dn, {k: [(MODIFY_REPLACE, [v])] for k, v in attrs.items() if k != "uid"})
for team, desc in TEAMS.items():
    members = [f"uid={uid},{P}" for uid, _f, _l, _t, tm, _m in PEOPLE if tm == team]
    dn = f"cn={team},{T}"
    if not c.add(dn, ["groupOfNames"], {"cn": team, "description": desc, "member": members}):
        c.modify(dn, {"member": [(MODIFY_REPLACE, members)], "description": [(MODIFY_REPLACE, [desc])]})
c.search(P, "(objectClass=inetOrgPerson)", attributes=["cn"])
n = len(c.entries)
c.search(T, "(objectClass=groupOfNames)", attributes=["cn"])
print(f"directory: {n} people, {len(c.entries)} teams under {BASE}")
