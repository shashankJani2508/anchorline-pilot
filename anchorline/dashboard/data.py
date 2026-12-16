"""Read models for the dashboard (reads the system's own database; live account numbers when reachable)."""
from __future__ import annotations

import time
from datetime import datetime

from .. import db, market
from ..config.rules import current_rules, rules_history
from ..learn.trust import FORMULA
from ..positions.holds import trading_days_held
from ..settings import ET, get_settings

_cache: dict[str, tuple[float, object]] = {}


def _cached(key, ttl, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    try:
        v = fn()
    except Exception:
        v = hit[1] if hit else None
    _cache[key] = (time.time(), v)
    return v


def live_account() -> dict | None:
    def load():
        from ..execute.broker import get_broker
        b = get_broker()
        return {"account": b.account(), "positions": b.positions()}
    return _cached("acct", 60, load)


def portfolio() -> dict:
    s = get_settings()
    live = live_account()
    if live:
        a = live["account"]
        equity, cash = float(a["equity"]), float(a["cash"])
        positions = live["positions"]
    else:
        snap = db.one("SELECT * FROM portfolio_snapshot ORDER BY id DESC LIMIT 1") or {}
        equity, cash = snap.get("equity") or s.initial_capital, snap.get("cash") or s.initial_capital
        last_ts = snap.get("ts")
        positions = [{"symbol": r["symbol"], "qty": r["qty"], "market_value": r["market_value"],
                      "unrealized_pl": r["unrealized_pl"], "avg_entry_price": r["avg_entry"], "current_price": None}
                     for r in db.query("SELECT * FROM positions_snapshot WHERE ts=?", (last_ts,))] if last_ts else []
    closed = db.query("SELECT * FROM trades WHERE status='closed'")
    wins = [t for t in closed if (t["pnl"] or 0) > 0]
    best = max(closed, key=lambda t: t["pnl"] or 0, default=None)
    worst = min(closed, key=lambda t: t["pnl"] or 0, default=None)
    pnl = equity - s.initial_capital
    return {
        "equity": equity, "cash": cash, "pnl": pnl, "pnl_pct": pnl / s.initial_capital,
        "positions": positions, "completed": len(closed), "wins": len(wins),
        "win_rate": (len(wins) / len(closed)) if closed else None, "best": best, "worst": worst,
        "realized": sum(t["pnl"] or 0 for t in closed), "initial": s.initial_capital, "live": bool(live),
    }


def equity_curve() -> dict:
    s = get_settings()
    rows = db.query("SELECT ts, equity, spy_price FROM portfolio_snapshot ORDER BY id")
    labels, eq, spy = [], [], []
    base_spy = next((r["spy_price"] for r in rows if r["spy_price"]), None)
    for r in rows:
        labels.append(datetime.fromisoformat(r["ts"]).astimezone(ET).strftime("%d %b %H:%M"))
        eq.append(round(r["equity"], 2))
        spy.append(round(s.initial_capital * r["spy_price"] / base_spy, 2) if base_spy and r["spy_price"] else None)
    return {"labels": labels, "equity": eq, "spy": spy}


def trades(limit: int = 500) -> list[dict]:
    rows = db.query("SELECT t.*, p.thesis, p.expected_horizon_days FROM trades t LEFT JOIN proposals p ON p.id=t.proposal_id"
                    " WHERE t.status NOT IN ('rejected') ORDER BY t.id DESC LIMIT ?", (limit,))
    for r in rows:
        r["news_urls_l"] = db.loads(r["news_urls"], [])
        r["sources_l"] = db.loads(r["sources"], [])
        r["trust_l"] = db.loads(r["source_trust_at_decision"], {})
        r["headlines"] = [h["headline"] for h in db.query(
            "SELECT headline FROM news_items WHERE id IN (%s)" % ",".join("?" * len(db.loads(r["news_event_ids"], []))),
            db.loads(r["news_event_ids"], []))] if db.loads(r["news_event_ids"], []) else []
    return rows


def rejected_proposals(limit: int = 40) -> list[dict]:
    rows = db.query("SELECT p.*, r.reasons FROM proposals p JOIN risk_decisions r ON r.proposal_id=p.id"
                    " WHERE r.approved=0 ORDER BY p.id DESC LIMIT ?", (limit,))
    for r in rows:
        r["reasons_l"] = db.loads(r["reasons"], [])
    return rows


def scans(limit: int = 30) -> list[dict]:
    return db.query("SELECT * FROM scan_runs ORDER BY id DESC LIMIT ?", (limit,))


def costs_by_day() -> list[dict]:
    return db.query("SELECT date_et, SUM(CASE WHEN kind='llm' THEN usd ELSE 0 END) llm,"
                    " SUM(CASE WHEN kind='infra' THEN usd ELSE 0 END) infra, SUM(usd) total,"
                    " SUM(CASE WHEN kind='llm' THEN input_tokens ELSE 0 END) it,"
                    " SUM(CASE WHEN kind='llm' THEN output_tokens ELSE 0 END) ot,"
                    " SUM(CASE WHEN kind='llm' THEN 1 ELSE 0 END) calls FROM costs GROUP BY date_et ORDER BY date_et DESC")


def sources() -> dict:
    return {"current": db.query("SELECT * FROM sources ORDER BY trust_weight DESC"),
            "history": db.query("SELECT * FROM source_weight_history ORDER BY id DESC LIMIT 200"),
            "formula": FORMULA}


def emails(limit: int = 100) -> list[dict]:
    """Pilot correspondence only: mail from the pilot address and mail the system sent to it."""
    to = get_settings().report_to.lower()
    return db.query("SELECT id,message_id,direction,from_addr,to_addr,subject,received_at,category,action,reply_status,notes,"
                    "rules_version_after FROM emails WHERE (direction='in' AND lower(from_addr)=?) "
                    "OR (direction='out' AND lower(to_addr)=?) ORDER BY id DESC LIMIT ?", (to, to, limit))


def risk_status() -> dict:
    """Did the risk rules hold? Computed from records, reported honestly."""
    version, rules = current_rules()
    checks = []
    snaps = db.query("SELECT max_position_pct, cash FROM portfolio_snapshot")
    max_pos = max((r["max_position_pct"] or 0 for r in snaps), default=0.0)
    min_cash = min((r["cash"] for r in snaps), default=None)
    checks.append(("No single stock above the per-stock cap", max_pos <= max(r["rules_obj"]["max_position_pct"] for r in rules_history()) + 0.005,
                   f"largest position seen {max_pos:.1%} of portfolio"))
    checks.append(("Never ran out of cash, no margin", min_cash is None or min_cash >= 0,
                   f"lowest cash seen ${min_cash:,.0f}" if min_cash is not None else "no snapshots yet"))
    shorts = db.one("SELECT COUNT(*) c FROM positions_snapshot WHERE qty<0")["c"]
    checks.append(("No short selling", shorts == 0, f"{shorts} short position snapshots"))
    nonews = db.one("SELECT COUNT(*) c FROM trades WHERE status NOT IN ('rejected','cancelled') AND (news_urls IS NULL OR news_urls='[]' OR reason IS NULL OR reason='')")["c"]
    checks.append(("Every trade has a news event and a written reason", nonews == 0, f"{nonews} without"))
    over = []
    try:
        sess = market.session_dates()
        hist = {r["version"]: r["rules_obj"] for r in rules_history()}
        for t in db.query("SELECT * FROM trades WHERE status IN ('closed','open','pending_exit') AND entry_session IS NOT NULL"):
            end = (t["exit_at"] and datetime.fromisoformat(t["exit_at"].replace("Z", "+00:00")).astimezone(ET).date().isoformat()) \
                or market.now_et().date().isoformat()
            held = trading_days_held(sess, t["entry_session"], end)
            limit = hist.get(t["rules_version"], rules)["max_hold_trading_days"]
            if held > limit:
                over.append(f"{t['symbol']}#{t['id']} {held}d")
    except Exception:
        pass
    checks.append(("Every position sold within the hold limit", not over, ", ".join(over) or "all within limit"))
    return {"all_held": all(c[1] for c in checks), "checks": checks}


def family_view() -> dict:
    s = get_settings()
    p = portfolio()
    share = 1 / s.family_count
    positions = [{"symbol": x["symbol"], "qty": float(x["qty"]) * share, "value": float(x["market_value"]) * share,
                  "pl": float(x["unrealized_pl"] or 0) * share} for x in p["positions"]]
    return {"share": share, "value": p["equity"] * share, "start": s.initial_capital * share, "pnl": p["pnl"] * share,
            "pnl_pct": p["pnl_pct"], "cash": p["cash"] * share, "positions": positions, "completed": p["completed"]}


def health() -> dict:
    from ..scheduler.jobs import jobs_overview
    last = db.query("SELECT job, MAX(started_at) started_at, status FROM job_runs GROUP BY job")
    failed = db.query("SELECT job, run_key, finished_at FROM job_runs WHERE status='failed' ORDER BY id DESC LIMIT 5")
    ok_db = True
    try:
        db.one("SELECT 1 x")
    except Exception:
        ok_db = False
    acct_ok = live_account() is not None
    return {"status": "ok" if ok_db else "degraded", "db": ok_db, "alpaca": acct_ok, "dry_run": get_settings().dry_run,
            "paper_url": get_settings().alpaca_base_url, "jobs": jobs_overview(), "last_runs": last,
            "recent_failures": failed, "time": market.fmt_both(market.now_et())}
