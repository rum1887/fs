"""Connectors: the encrypted vault, the company directory (LDAP), and the agent using them (lead, team, escalation).

Run with tests/run_tests.sh test_connectors. Needs the local directory (ldap/docker-compose.yml) and the app on :8899.
"""
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import httpx

URL = os.environ.get("ASSISTANT_URL", "http://localhost:8899")
if URL.rstrip("/").endswith(":8800"):
    raise SystemExit("Refusing to run tests against the real app on :8800 — use tests/run_tests.sh")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from assistant import flagsmith as fs, store, vault  # noqa: E402
from assistant.connectors import directory  # noqa: E402

fails = 0


def check(cond, msg):
    global fails
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    fails += 0 if cond else 1


# 1. the vault
vault.put("tester", "demo", {"token": "s3cret-value"}, label="demo")
row = sqlite3.connect(store.DB).execute("SELECT secret FROM credentials WHERE owner='tester' AND connector='demo'").fetchone()
check(row and b"s3cret-value" not in row[0], "vault: the secret is encrypted at rest")
check(vault.get("tester", "demo") == {"token": "s3cret-value"}, "vault: it decrypts for its owner")
db = sqlite3.connect(store.DB)
db.execute("INSERT OR REPLACE INTO credentials SELECT 'intruder', connector, nonce, secret, label, created, NULL FROM credentials "
           "WHERE owner='tester' AND connector='demo'"); db.commit()
try:
    vault.get("intruder", "demo")
    check(False, "vault: a ciphertext copied to another person must not decrypt")
except Exception:
    check(True, "vault: a ciphertext copied to another person doesn't decrypt")
check(all("token" not in json.dumps(x) and "s3cret" not in json.dumps(x) for x in vault.listing("tester")), "vault: listings carry no secret")
vault.delete("tester", "demo"); vault.delete("intruder", "demo")

# 2. the directory
p = directory.person("flag@shipyard.test")
check(p and p["title"] == "Senior Software Engineer" and p["manager"]["name"] == "Cara Checkout", f"directory: Flag → {p and p['manager']}")
chain = [m["name"] for m in directory.manager_chain("patch@shipyard.test")]
check(chain == ["Smith Rollbackson", "Ada Lovelead"], f"directory: Patch's manager chain {chain}")
sre = directory.team("sre")
check(sre and len(sre["members"]) == 4, "directory: the SRE team has 4 members")

# 3. the app
c = httpx.Client(base_url=URL, timeout=300)
for _ in range(10):
    if c.post("/api/login", json={"email": fs.CFG["FLAG_EMAIL"], "password": fs.CFG["FLAG_PASSWORD"], "tz": "Asia/Kolkata"}).status_code == 200:
        break
    time.sleep(5)
conns = {x["name"]: x for x in c.get("/api/connectors").json()["connectors"]}
check(conns["ldap"]["connected"] and not conns["ldap"]["can_disconnect"], "app: directory shown as connected; a member can't disconnect it")
check(c.post("/api/connectors/ldap/disconnect").status_code == 403, "app: a member is refused when disconnecting a shared connector")
check("password" not in json.dumps(conns) and "readonly" not in json.dumps(conns).replace("read-only", ""), "app: no credential reaches the browser")


def send(text, wait=300):
    m = c.get("/api/state?chat=self").json()["messages"]
    since = m[-1]["id"] if m else 0
    c.post("/api/chats/self/send", json={"text": text})
    t0 = time.time()
    while time.time() - t0 < wait:
        st = c.get(f"/api/state?chat=self&after={since}").json()
        if any(x["role"] in ("assistant", "card") for x in st["messages"]) and not st["typing"]:
            break
        time.sleep(1)
    reply = "\n".join(x["content"] for x in st["messages"] if x["role"] == "assistant")
    print(f"   > {text!r} ({time.time() - t0:.0f}s) {reply[:160]!r}")
    return st, reply, since


st, r, _ = send("who's my lead?")
check("Cara" in r, "agent: “who's my lead?” → Cara (from the directory)")
st, r, _ = send("who's on the SRE team?")
check(sum(n in r for n in ("Smith", "Patch", "Hotfix", "Revert")) >= 3, "agent: “who's on the SRE team?” lists the SREs")

# 4. escalation: a request waiting on Patch → suggest his lead Smith, who can approve in Production
st, r, since = send("turn on dark_mode in Production for beta testers")
card = next((x for x in st["cards"].values() if x["spec"].get("action") == "turn_on"), None)
if card:
    c.post(f"/api/cards/{card['id']}/send", json={"approver": "patch"})
    db = sqlite3.connect(store.DB); db.execute("UPDATE cards SET updated=? WHERE id=?", (time.time() - 3600, card["id"])); db.commit()
    hit = None
    for _ in range(40):   # the check runs once a minute
        hit = next((m["content"] for m in c.get(f"/api/state?chat=self&after={since}").json()["messages"] if "hasn't answered" in m["content"]), None)
        if hit:
            break
        time.sleep(3)
    check(hit and "Smith" in hit and "⟨options:" in hit, f"escalation: suggests the approver's lead who can approve: {hit and hit.split(chr(10))[0]}")
    st, r, _ = send("Ask Smith instead")
    after = store.card(card["id"])
    check(after and after["approver"] == "smith", f"agent: “Ask Smith instead” passes the request to Smith ({after and after['approver']})")
    db.execute("UPDATE cards SET status='cancelled' WHERE id=?", (card["id"],)); db.commit()
else:
    check(False, "a request card to escalate")
print(f"\n{'ALL PASSED' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
