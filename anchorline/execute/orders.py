"""Order placement, reconciliation and stale-order management.

Idempotency: every trade row is keyed by its proposal (UNIQUE), every order by a
deterministic client_order_id (al-e-<trade> for entries, al-x-<trade>-<n> for
exits). Re-running a job looks these up first, so it never double-orders.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .. import db
from ..settings import get_settings
from ..util import log
from .broker import AlpacaError, get_broker, last_price, quote

FINAL = {"filled", "canceled", "expired", "rejected", "done_for_day", "replaced", "dry_run"}
ENTRY_TTL_MIN = 15
EXIT_REPRICE_MIN = 8


def portfolio_state() -> dict:
    b = get_broker()
    acct = b.account()
    positions = b.positions()
    open_orders = b.list_orders(status="open")
    pending_buy = 0.0
    for o in open_orders:
        if o.get("side") == "buy":
            remaining = float(o.get("qty") or 0) - float(o.get("filled_qty") or 0)
            px = float(o.get("limit_price") or 0) or 0.0
            pending_buy += remaining * px
    equity = float(acct.get("equity") or 0)
    last_equity = float(acct.get("last_equity") or equity or 1)
    return {
        "account": acct,
        "equity": equity,
        "cash": float(acct.get("cash") or 0),
        "buying_power": float(acct.get("buying_power") or 0),
        "long_market_value": float(acct.get("long_market_value") or 0),
        "daily_pl_pct": (equity - last_equity) / last_equity if last_equity else 0.0,
        "positions": positions,
        "position_value": {p["symbol"]: float(p["market_value"]) for p in positions},
        "position_qty": {p["symbol"]: float(p["qty"]) for p in positions},
        "open_orders": open_orders,
        "pending_buy_notional": pending_buy,
        "blocked": bool(acct.get("trading_blocked") or acct.get("account_blocked")),
    }


def _record_order(o: dict, *, trade_id: int, purpose: str, order_type: str, limit_price: float | None) -> None:
    db.execute(
        "INSERT INTO orders(client_order_id,alpaca_id,trade_id,purpose,symbol,side,qty,order_type,limit_price,status,"
        "submitted_at,filled_qty,filled_avg_price,filled_at,updated_at,raw) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(client_order_id) DO UPDATE SET alpaca_id=excluded.alpaca_id, status=excluded.status,"
        " updated_at=excluded.updated_at, raw=excluded.raw",
        (o.get("client_order_id"), o.get("id"), trade_id, purpose, o.get("symbol"), o.get("side"),
         int(float(o.get("qty") or 0)), order_type, limit_price, o.get("status"), o.get("submitted_at") or db.iso(),
         float(o.get("filled_qty") or 0), float(o["filled_avg_price"]) if o.get("filled_avg_price") else None,
         o.get("filled_at"), db.iso(), db.dumps(o)),
    )


def place_entry(trade_id: int, symbol: str, qty: int, limit_price: float) -> dict | None:
    coid = f"al-e-{trade_id}"
    existing = db.one("SELECT * FROM orders WHERE client_order_id=?", (coid,))
    if existing:
        return existing
    if get_settings().dry_run:
        fake = {"client_order_id": coid, "id": None, "symbol": symbol, "side": "buy", "qty": qty, "status": "dry_run"}
        _record_order(fake, trade_id=trade_id, purpose="entry", order_type="limit", limit_price=limit_price)
        db.execute("UPDATE trades SET status='dry_run' WHERE id=?", (trade_id,))
        return fake
    o = get_broker().submit_order(symbol=symbol, qty=qty, side="buy", order_type="limit",
                                  limit_price=limit_price, client_order_id=coid)
    _record_order(o, trade_id=trade_id, purpose="entry", order_type="limit", limit_price=limit_price)
    log.info("ENTRY submitted %s x%d @ %.2f (trade %d)", symbol, qty, limit_price, trade_id)
    return o


def place_exit(trade: dict, reason: str, *, aggressive: bool = False) -> dict | None:
    """Sell the whole position of a trade. Never sells more than is held (no shorting)."""
    tid = trade["id"]
    open_exit = db.one("SELECT * FROM orders WHERE trade_id=? AND purpose='exit' AND status NOT IN"
                       " ('filled','canceled','expired','rejected','replaced','done_for_day')", (tid,))
    if open_exit:
        return open_exit
    b = get_broker()
    held = 0.0
    for p in b.positions():
        if p["symbol"] == trade["symbol"]:
            held = float(p["qty"])
    qty = int(min(float(trade["qty"] or 0), held))
    if qty <= 0:
        log.warning("exit for trade %d: nothing held in %s", tid, trade["symbol"])
        return None
    n = (db.one("SELECT COUNT(*) c FROM orders WHERE trade_id=? AND purpose='exit'", (tid,)) or {"c": 0})["c"] + 1
    coid = f"al-x-{tid}-{n}"
    snap = b.snapshot(trade["symbol"])
    px = last_price(snap)
    bid, _ = quote(snap)
    clock = b.clock()
    order_type, limit = "limit", None
    ref = bid if bid and px and abs(bid - px) / px < 0.05 else px
    if aggressive and clock.get("is_open"):
        # final minutes before a hard deadline: a market order is acceptable (not at the open)
        order_type = "market"
    elif ref:
        limit = round(ref * (0.995 if aggressive else 0.997), 2 if ref >= 1 else 4)
    else:
        order_type = "market" if clock.get("is_open") else "limit"
    if order_type == "limit" and not limit:
        return None
    o = b.submit_order(symbol=trade["symbol"], qty=qty, side="sell", order_type=order_type,
                       limit_price=limit, client_order_id=coid)
    _record_order(o, trade_id=tid, purpose="exit", order_type=order_type, limit_price=limit)
    db.execute("UPDATE trades SET status='pending_exit', exit_reason=? WHERE id=?", (reason, tid))
    log.info("EXIT submitted %s x%d (%s) trade %d: %s", trade["symbol"], qty, order_type, tid, reason)
    return o


def _spy_at(ts: str | None) -> float | None:
    b = get_broker()
    try:
        if ts:
            t = datetime.fromisoformat(ts.replace("Z", "+00:00")).replace(second=0, microsecond=0)
            bars = b.bars("SPY", start=t.strftime("%Y-%m-%dT%H:%M:%SZ"),
                          end=(t + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"), timeframe="1Min")
            if bars:
                return float(bars[0]["c"])
        return last_price(b.snapshot("SPY"))
    except Exception:
        return None


def reconcile() -> dict:
    """Sync every non-final order and the trades they belong to with Alpaca."""
    if get_settings().dry_run:
        return {"updated": 0}
    b = get_broker()
    updated = 0
    for row in db.query("SELECT * FROM orders WHERE status NOT IN ('filled','canceled','expired','rejected','replaced','dry_run')"):
        try:
            o = b.get_order(row["alpaca_id"]) if row["alpaca_id"] else b.get_order_by_client_id(row["client_order_id"])
        except AlpacaError as e:
            log.warning("reconcile order %s failed: %s", row["client_order_id"], e)
            continue
        if not o:
            continue
        _record_order(o, trade_id=row["trade_id"], purpose=row["purpose"], order_type=row["order_type"],
                      limit_price=row["limit_price"])
        db.execute("UPDATE orders SET filled_qty=?, filled_avg_price=?, filled_at=? WHERE client_order_id=?",
                   (float(o.get("filled_qty") or 0), float(o["filled_avg_price"]) if o.get("filled_avg_price") else None,
                    o.get("filled_at"), row["client_order_id"]))
        updated += 1
        status = o.get("status")
        filled = float(o.get("filled_qty") or 0)
        trade = db.one("SELECT * FROM trades WHERE id=?", (row["trade_id"],))
        if not trade:
            continue
        if filled > 0 and status in ("filled", "canceled", "expired", "done_for_day"):
            db.execute("INSERT OR IGNORE INTO fills(order_id,alpaca_order_id,symbol,side,qty,price,ts) VALUES(?,?,?,?,?,?,?)",
                       (row["id"], o.get("id"), o.get("symbol"), o.get("side"), filled,
                        float(o.get("filled_avg_price") or 0), o.get("filled_at")))
        if row["purpose"] == "entry":
            if filled > 0 and status in ("filled", "canceled", "expired", "done_for_day") and trade["status"] == "pending_entry":
                db.execute("UPDATE trades SET status='open', qty=?, entry_price=?, entry_at=?, spy_entry=? WHERE id=?",
                           (int(filled), float(o["filled_avg_price"]), o.get("filled_at"), _spy_at(o.get("filled_at")),
                            trade["id"]))
            elif filled == 0 and status in ("canceled", "expired", "rejected", "done_for_day"):
                db.execute("UPDATE trades SET status='cancelled', exit_reason=? WHERE id=?",
                           (f"entry order {status} without fill", trade["id"]))
            elif filled > 0 and status == "partially_filled":
                db.execute("UPDATE trades SET qty=?, entry_price=? WHERE id=?",
                           (int(filled), float(o["filled_avg_price"]), trade["id"]))
        else:  # exit
            if status == "filled":
                _close_trade(trade, float(o["filled_avg_price"]), o.get("filled_at"))
            elif status in ("canceled", "expired", "rejected", "done_for_day"):
                if filled > 0:
                    db.execute("UPDATE trades SET qty=qty-? WHERE id=?", (int(filled), trade["id"]))
                db.execute("UPDATE trades SET status='open' WHERE id=? AND status='pending_exit'", (trade["id"],))
    return {"updated": updated}


def _close_trade(trade: dict, exit_price: float, exit_at: str | None) -> None:
    if trade["status"] == "closed":
        return
    entry = float(trade["entry_price"] or 0)
    qty = db.one("SELECT COALESCE(SUM(filled_qty),0) q FROM orders WHERE trade_id=? AND purpose='entry'", (trade["id"],))["q"]
    pnl = (exit_price - entry) * float(qty or trade["qty"] or 0)
    pnl_pct = (exit_price / entry - 1) if entry else 0.0
    spy_exit = _spy_at(exit_at)
    spy_ret = (spy_exit / trade["spy_entry"] - 1) if spy_exit and trade["spy_entry"] else 0.0
    excess = pnl_pct - spy_ret
    db.execute(
        "UPDATE trades SET status='closed', exit_price=?, exit_at=?, pnl=?, pnl_pct=?, spy_exit=?, spy_ret=?,"
        " excess_ret=?, score=? WHERE id=?",
        (exit_price, exit_at or db.iso(), pnl, pnl_pct, spy_exit, spy_ret, excess, 1 if excess > 0 else -1, trade["id"]),
    )
    log.info("CLOSED trade %d %s pnl=%.2f (%.2f%%) vs SPY %.2f%%", trade["id"], trade["symbol"], pnl, pnl_pct * 100,
             spy_ret * 100)


def manage_stale_orders() -> None:
    """Cancel entry orders unfilled after ENTRY_TTL_MIN; reprice exit orders after EXIT_REPRICE_MIN."""
    if get_settings().dry_run:
        return
    b = get_broker()
    now = datetime.now(timezone.utc)
    for row in db.query("SELECT * FROM orders WHERE status IN ('new','accepted','pending_new','partially_filled')"):
        try:
            sub = datetime.fromisoformat(str(row["submitted_at"]).replace("Z", "+00:00"))
        except Exception:
            continue
        age = (now - sub).total_seconds() / 60
        if row["purpose"] == "entry" and age > ENTRY_TTL_MIN:
            log.info("cancel stale entry %s", row["client_order_id"])
            b.cancel_order(row["alpaca_id"])
        elif row["purpose"] == "exit" and age > EXIT_REPRICE_MIN:
            log.info("reprice stale exit %s", row["client_order_id"])
            b.cancel_order(row["alpaca_id"])
    reconcile()
    # resubmit exits whose order was cancelled for repricing
    for t in db.query("SELECT * FROM trades WHERE status='open' AND exit_reason IS NOT NULL AND exit_reason!=''"):
        place_exit(t, t["exit_reason"], aggressive=True)


def orphan_positions() -> list[str]:
    """Alpaca positions with no matching open trade (should never happen; alerts if it does)."""
    held = {p["symbol"] for p in get_broker().positions()}
    ours = {r["symbol"] for r in db.query("SELECT symbol FROM trades WHERE status IN ('open','pending_exit','pending_entry')")}
    return sorted(held - ours)
