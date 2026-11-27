"""Harbor: a small store whose behaviour comes from Shipyard's Flagsmith flags.

Run one copy per environment:
    HARBOR_ENV=production  .venv/bin/python -m uvicorn harbor.main:app --port 8700
    HARBOR_ENV=development .venv/bin/python -m uvicorn harbor.main:app --port 8701

Flags (evaluated per visitor, so segments and % splits apply):
    free_shipping_banner   enabled + text  -> the top banner
    dark_mode              enabled         -> dark theme
    new_checkout           value           -> "control" (3-step) or "one_page" checkout
Visitor traits sent to Flagsmith: role (customer | staff), plan (standard | beta).
"""
from __future__ import annotations

import hashlib
import json
import httpx
import threading
import logging
import os
import secrets
import time
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from flagsmith import Flagsmith
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent.parent
STATIC = Path(__file__).parent / "static"
ENV_NAME = os.environ.get("HARBOR_ENV", "production")
CFG = dict(l.split("=", 1) for l in (ROOT / ".flagsmith-users.env").read_text().splitlines()
           if "=" in l and not l.startswith("#"))
ENV_KEY = CFG["PROD_ENV_KEY"] if ENV_NAME == "production" else CFG["DEV_ENV_KEY"]
EVENTS = ROOT / "data" / f"harbor-{ENV_NAME}.jsonl"
log = logging.getLogger("harbor")

# enable_analytics: the SDK reports which flags were read, so Flagsmith (not just our event log) knows what is in use
fs = Flagsmith(environment_key=ENV_KEY, api_url=CFG["FLAGSMITH_API_URL"] + "/api/v1/", request_timeout_seconds=3, enable_analytics=True)
app = FastAPI(title=f"Harbor ({ENV_NAME})")
NO_CACHE = {"Cache-Control": "no-cache"}

PRODUCTS = [
    (1, "Tide Ceramic Mug", "kitchen", 18.0, "mug", "#e6ebe8"),
    (2, "Lighthouse Desk Lamp", "home", 64.0, "lamp", "#efe6d6"),
    (3, "Canvas Weekender Bag", "carry", 120.0, "bag", "#e3e0d8"),
    (4, "Driftwood Phone Stand", "desk", 29.0, "phone", "#e8e2da"),
    (5, "Harbor Wool Throw", "home", 89.0, "throw", "#dfe5ea"),
    (6, "Brass Bottle Opener", "kitchen", 22.0, "opener", "#ece4d4"),
    (7, "Rope Coaster Set", "kitchen", 16.0, "coaster", "#e7e1d6"),
    (8, "Sailcloth Tote", "carry", 39.0, "tote", "#e1e6e2"),
]


# ---------------- health monitor: reports checkout health to Flagsmith Feature Health ----------------
# The store is the monitoring system here: it measures checkout completion and posts healthy / unhealthy events to
# Flagsmith's Feature Health webhook. Agents read health only from Flagsmith (get_feature_health_events).
HEALTH_URL = os.environ.get("HEALTH_WEBHOOK_URL") or CFG.get("HEALTH_WEBHOOK_URL")
HEALTH_SLO = float(os.environ.get("HEALTH_SLO_PERCENT", "70"))       # below this, new_checkout is unhealthy
FS_ENV = "Production" if ENV_NAME == "production" else "Development"
_last_status = {"status": None, "at": 0.0}


def checkout_health(window: float = 3600) -> dict | None:
    """Checkout completion in the last hour, overall and per checkout variant. None if fewer than 5 checkouts."""
    if not EVENTS.exists():
        return None
    since, started, done = time.time() - window, {}, {}
    for line in EVENTS.read_text().splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if e.get("ts", 0) < since or e.get("type") not in ("checkout_started", "checkout_completed"):
            continue
        v = e.get("variant", "control")
        (started if e["type"] == "checkout_started" else done)[v] = (started if e["type"] == "checkout_started" else done).get(v, 0) + 1
    total = sum(started.values())
    if total < 5:
        return None
    rate = round(100 * sum(done.values()) / total)
    per = {v: f"{round(100 * done.get(v, 0) / n)}% of {n}" for v, n in started.items()}
    return {"rate": rate, "done": sum(done.values()), "started": total, "per_variant": per}


def report_health(force: bool = False) -> dict | None:
    h = checkout_health()
    if not h or not HEALTH_URL:
        return h
    status = "unhealthy" if h["rate"] < HEALTH_SLO else "healthy"
    if force or status != _last_status["status"] or time.time() - _last_status["at"] > 300:
        text = (f"Checkout completion {h['rate']}% ({h['done']} of {h['started']} checkouts, last hour); "
                + ", ".join(f"{v}: {x}" for v, x in h["per_variant"].items()) + f". Target: {HEALTH_SLO:g}%.")
        try:
            httpx.post(HEALTH_URL, timeout=5, json={"feature": "new_checkout", "environment": FS_ENV, "status": status,
                                                    "reason": {"text_blocks": [{"title": "Harbor checkout monitor", "text": text}],
                                                               "url_blocks": []}})
            _last_status.update(status=status, at=time.time())
        except httpx.HTTPError as e:
            log.warning("health report failed: %s", e)
    return h | {"status": status}


def _health_loop():
    while True:
        try:
            report_health()
        except Exception as e:   # keep monitoring
            log.warning("health check: %s", e)
        time.sleep(20)


threading.Thread(target=_health_loop, daemon=True).start()


def emit(kind: str, **fields):
    EVENTS.parent.mkdir(exist_ok=True)
    with open(EVENTS, "a") as f:
        f.write(json.dumps({"ts": round(time.time(), 3), "type": kind, "env": ENV_NAME, **fields}) + "\n")


@app.middleware("http")
async def visitor(request: Request, call_next):
    sid = request.cookies.get("harbor_sid")
    fresh = not sid
    sid = sid or secrets.token_urlsafe(16)
    request.state.identity = "v_" + hashlib.sha256(sid.encode()).hexdigest()[:12]
    request.state.role = request.cookies.get("harbor_role", "customer")
    request.state.plan = request.cookies.get("harbor_plan", "standard")
    resp = await call_next(request)
    if fresh:
        resp.set_cookie("harbor_sid", sid, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 30)
    return resp


def flags_for(request: Request) -> dict:
    traits = {"role": request.state.role, "plan": request.state.plan}
    try:
        f = fs.get_identity_flags(request.state.identity, traits=traits)
        banner_on = f.is_feature_enabled("free_shipping_banner")
        checkout = f.get_feature_value("new_checkout") if f.is_feature_enabled("new_checkout") else "control"
        return {
            "banner": f.get_feature_value("free_shipping_banner") if banner_on else None,
            "dark_mode": f.is_feature_enabled("dark_mode"),
            "checkout": checkout if checkout in ("control", "one_page") else "control",
            "source": "flagsmith",
        }
    except Exception as e:  # Flagsmith unreachable: safe defaults, the store keeps working
        log.warning("flag evaluation failed: %s", e)
        return {"banner": None, "dark_mode": False, "checkout": "control", "source": "defaults"}


# ---------------- pages ----------------

def page():
    return FileResponse(STATIC / "index.html", headers=NO_CACHE)


for path in ("/", "/checkout", "/order/{oid}"):
    app.get(path)(lambda oid=None: page())


# ---------------- API ----------------

@app.get("/api/context")
def context(request: Request):
    """Everything the page needs: who you are, which environment, and your flags."""
    f = flags_for(request)
    emit("flags_evaluated", identity=request.state.identity, role=request.state.role, plan=request.state.plan,
         flags_read=["free_shipping_banner", "dark_mode", "new_checkout"],
         **{k: v for k, v in f.items() if k != "source"})
    return {"env": ENV_NAME, "identity": request.state.identity, "role": request.state.role,
            "plan": request.state.plan, "flags": f}


@app.post("/api/health/check")
def health_check():
    """Measure now and report to Flagsmith Feature Health (the monitor also does this every 20 s)."""
    return report_health(force=True) or {"status": "not enough checkouts yet"}


@app.get("/api/products")
def products():
    return {"products": [{"id": i, "name": n, "category": c, "price": p, "icon": ic, "tint": t}
                         for i, n, c, p, ic, t in PRODUCTS]}


class Viewing(BaseModel):
    role: str = "customer"
    plan: str = "standard"


@app.post("/api/viewing-as")
def viewing_as(v: Viewing):
    """Demo switch: be a customer, a beta tester or a staff member (sent to Flagsmith as traits)."""
    role = v.role if v.role in ("customer", "staff") else "customer"
    plan = v.plan if v.plan in ("standard", "beta") else "standard"
    r = JSONResponse({"role": role, "plan": plan})
    r.set_cookie("harbor_role", role, samesite="lax")
    r.set_cookie("harbor_plan", plan, samesite="lax")
    return r


class Order(BaseModel):
    items: dict[int, int]
    checkout: str
    steps_seen: int = 1


@app.post("/api/checkout/start")
def checkout_start(request: Request):
    f = flags_for(request)
    emit("checkout_started", identity=request.state.identity, variant=f["checkout"])
    return {"variant": f["checkout"]}


@app.post("/api/orders")
def place_order(o: Order, request: Request):
    by_id = {p[0]: p for p in PRODUCTS}
    total = round(sum(by_id[i][3] * n for i, n in o.items.items() if i in by_id), 2)
    oid = "HB-" + secrets.token_hex(3).upper()
    emit("checkout_completed", identity=request.state.identity, variant=o.checkout, total=total,
         steps_seen=o.steps_seen, order=oid)
    return {"order": oid, "total": total}
