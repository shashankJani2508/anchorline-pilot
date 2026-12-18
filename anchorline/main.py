"""FastAPI app: dashboard views + health check; starts the scheduler in-process (single always-on service)."""
from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from . import db, market
from .config.rules import current_rules, ensure_default_rules, rules_history
from .dashboard import data
from .ingest.base import ensure_sources
from .settings import get_settings
from .util import log

TEMPLATES = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "dashboard", "templates"))


def _fmt(ts):
    if not ts:
        return "-"
    try:
        return market.fmt_both(datetime.fromisoformat(str(ts).replace("Z", "+00:00")))
    except Exception:
        return str(ts)


TEMPLATES.env.globals["fmt"] = _fmt


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()  # paper-only guard runs here: refuses to start on a non-paper URL
    db.connect()
    ensure_default_rules()
    ensure_sources()
    if s.enable_scheduler:
        from .scheduler.jobs import snapshot, start
        start()
        try:
            snapshot("startup")
        except Exception as e:
            log.warning("startup snapshot failed: %s", e)
        import threading
        from .scheduler.jobs import startup_catchup
        threading.Thread(target=startup_catchup, daemon=True).start()
    yield


app = FastAPI(title="Anchorline Pilot", lifespan=lifespan)


def _ctx(view: str, **kw):
    version, rules = current_rules()
    return {"view": view, "now": market.fmt_both(market.now_et()), "dry_run": get_settings().dry_run,
            "version": version, "rules": rules, "model": get_settings().model_decide, **kw}


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return TEMPLATES.TemplateResponse(request, "index.html", _ctx("home", p=data.portfolio()))


@app.get("/karthik", response_class=HTMLResponse)
def karthik(request: Request):
    version, rules = current_rules()
    return TEMPLATES.TemplateResponse(request, "karthik.html", _ctx(
        "karthik", p=data.portfolio(), curve=data.equity_curve(), trades=data.trades(), scans=data.scans(),
        rejected=data.rejected_proposals(), costs=data.costs_by_day(), src=data.sources(), history=rules_history(),
        emails=data.emails(), risk=data.risk_status(), rules_json=json.dumps(rules, indent=2)))


@app.get("/family", response_class=HTMLResponse)
def family(request: Request):
    return TEMPLATES.TemplateResponse(request, "family.html", _ctx("family", f=data.family_view()))


@app.get("/anand", response_class=HTMLResponse)
def anand(request: Request):
    return TEMPLATES.TemplateResponse(request, "anand.html", _ctx("anand", p=data.portfolio(), risk=data.risk_status()))


@app.get("/health")
def health():
    h = data.health()
    return JSONResponse(h, status_code=200 if h["db"] else 503)


@app.get("/api/relay/outbox")
def relay_outbox(request: Request):
    from .mail import relay
    if not relay.token_ok(request.headers.get("x-relay-token")):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return {"messages": relay.pending()}


@app.post("/api/relay/ack/{outbox_id}")
async def relay_ack(outbox_id: int, request: Request):
    from .mail import relay
    if not relay.token_ok(request.headers.get("x-relay-token")):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    body = await request.json()
    return relay.ack(outbox_id, bool(body.get("ok")), str(body.get("error", "")))


@app.get("/api/summary")
def summary():
    p = data.portfolio()
    version, rules = current_rules()
    return JSONResponse(json.loads(json.dumps({
        "equity": p["equity"], "cash": p["cash"], "pnl": p["pnl"], "pnl_pct": p["pnl_pct"],
        "completed_trades": p["completed"], "win_rate": p["win_rate"], "rules_version": version, "rules": rules,
        "risk": data.risk_status(), "positions": p["positions"],
    }, default=str)))
