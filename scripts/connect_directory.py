"""Connect the company directory (an admin action): stores the read-only account in the encrypted vault.

    .venv/bin/python scripts/connect_directory.py            # uses .ldap.env (the local demo directory)
    .venv/bin/python scripts/connect_directory.py --disconnect
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from assistant import vault  # noqa: E402
from assistant.connectors import directory  # noqa: E402

if "--disconnect" in sys.argv:
    print("disconnected" if vault.delete(vault.ORG, directory.CONNECTOR) else "wasn't connected")
    sys.exit()
E = dict(l.split("=", 1) for l in (ROOT / ".ldap.env").read_text().splitlines() if "=" in l)
base = E["LDAP_BASE_DN"]
vault.put(vault.ORG, directory.CONNECTOR, {"url": E["LDAP_URL"], "bind_dn": f"cn=readonly,{base}", "password": E["LDAP_READONLY_PASSWORD"],
                                           "people_dn": f"ou=people,{base}", "teams_dn": f"ou=teams,{base}"},
          label=f"read-only account on {E['LDAP_URL']}")
p = directory.person("flag@shipyard.test")
print("directory connected (read-only account, encrypted in the vault).", f"Check: {p['name']}, {p['title']}, reports to {p['manager']['name']}")
