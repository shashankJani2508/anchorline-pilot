"""Exit engine: hold-limit exits first thing, rule-driven exits intraday, pre-close safety net."""
from __future__ import annotations

from .. import db, market
from ..config.rules import current_rules
from ..execute import orders
from ..execute.broker import get_broker
from ..util import log


def _open_trades() -> list[dict]:
    return db.query("SELECT * FROM trades WHERE status='open'")


def effective_deadline(t: dict, rules: dict) -> str | None:
    """Hold deadline under the rules in force NOW (an emailed change applies to open positions too):
    the earlier of the deadline fixed at entry and the one implied by the current rules."""
    from ..positions.holds import apply_late_week_policy, deadline_session
    stored = t.get("deadline_session")
    if not t.get("entry_session"):
        return stored
    try:
        now_dl = deadline_session(market.session_dates(), t["entry_session"], rules["max_hold_trading_days"])
        now_dl = apply_late_week_policy(now_dl, rules["pilot_end_date"], rules["late_week_policy"])
    except Exception:
        return stored
    return min(x for x in (stored, now_dl) if x)


def over_cap_exits(rules: dict, tolerance: float = 0.0025) -> list[str]:
    """A per-stock cap lowered by email applies to positions already held: any position now above the cap
    (plus a small tolerance for price moves) is sold."""
    b = get_broker()
    try:
        equity = float(b.account().get("equity") or 0)
    except Exception:
        return []
    if equity <= 0:
        return []
    pos = {p["symbol"]: p for p in b.positions()}
    cap = float(rules["max_position_pct"])
    done = []
    for t in _open_trades():
        p = pos.get(t["symbol"])
        if not p:
            continue
        share = abs(float(p.get("market_value") or 0)) / equity
        if share > cap + tolerance:
            reason = (f"per-stock cap is now {cap:.0%} (rules changed by email); position is {share:.1%} of the "
                      f"portfolio, so it is sold to comply")
            orders.place_exit(t, reason)
            done.append(f"{t['symbol']}: {reason}")
    return done


def morning_exits() -> list[str]:
    """09:30-10:00 ET: sell positions whose planned exit or hold deadline is today (or overdue)."""
    today = market.now_et().date().isoformat()
    _, rules = current_rules()
    done = []
    for t in _open_trades():
        reason = None
        dl = effective_deadline(t, rules)
        if dl and dl != t["deadline_session"]:
            db.execute("UPDATE trades SET deadline_session=? WHERE id=?", (dl, t["id"]))
        if dl and today >= dl:
            reason = f"hold limit: {rules['max_hold_trading_days']} trading days reached (deadline {dl})"
        elif t["planned_exit_session"] and today >= t["planned_exit_session"]:
            reason = f"planned horizon reached (exit session {t['planned_exit_session']})"
        if reason:
            orders.place_exit(t, reason)
            done.append(f"{t['symbol']}: {reason}")
    done += over_cap_exits(rules)
    return done


def intraday_exit_checks() -> list[str]:
    """Stop-loss, take-profit and bearish-news invalidation, every few minutes during the session."""
    _, rules = current_rules()
    if not _open_trades():
        return []
    pos = {p["symbol"]: p for p in get_broker().positions()}
    done = []
    for t in _open_trades():
        p = pos.get(t["symbol"])
        if not p or not t["entry_price"]:
            continue
        px = float(p.get("current_price") or 0)
        ret = px / float(t["entry_price"]) - 1 if px else 0
        reason = None
        if ret <= -rules["stop_loss_pct"]:
            reason = f"stop-loss: {ret:.2%} vs -{rules['stop_loss_pct']:.0%}"
        elif ret >= rules["take_profit_pct"]:
            reason = f"take-profit: {ret:.2%} vs +{rules['take_profit_pct']:.0%}"
        else:
            bad = db.one(
                "SELECT n.headline FROM signals s JOIN news_items n ON n.id=s.news_id WHERE s.ticker=? AND s.direction='bearish'"
                " AND s.materiality>=0.6 AND n.published_at>? ORDER BY n.published_at DESC LIMIT 1",
                (t["symbol"], t["entry_at"] or t["created_at"]),
            )
            if bad:
                reason = f"thesis invalidated by new bearish news: {bad['headline'][:120]}"
        if rules["blocked_tickers"] and t["symbol"] in rules["blocked_tickers"]:
            reason = reason or "ticker blocked by a rule change"
        if reason:
            orders.place_exit(t, reason)
            done.append(f"{t['symbol']}: {reason}")
    done += over_cap_exits(rules)
    return done


def preclose_exits() -> list[str]:
    """~15 min before the close: anything whose hold limit would be breached by the next session goes now.
    On the pilot's last day (late-week policy a) everything is closed."""
    today = market.now_et().date().isoformat()
    _, rules = current_rules()
    done = []
    last_day = rules["late_week_policy"] == "a" and today >= rules["pilot_end_date"]
    for t in db.query("SELECT * FROM trades WHERE status IN ('open','pending_exit')"):
        dl = effective_deadline(t, rules)
        if dl and dl != t["deadline_session"]:
            db.execute("UPDATE trades SET deadline_session=? WHERE id=?", (dl, t["id"]))
        must = (dl and today >= dl) or last_day
        if not must:
            continue
        reason = "pilot end: closing all positions (late-week policy a)" if last_day else \
            f"pre-close: hold limit would be breached next session (deadline {dl})"
        if t["status"] == "pending_exit":
            # cancel the resting limit and go aggressive
            for o in db.query("SELECT * FROM orders WHERE trade_id=? AND purpose='exit' AND status IN ('new','accepted','partially_filled','pending_new')", (t["id"],)):
                get_broker().cancel_order(o["alpaca_id"])
            orders.reconcile()
            t = db.one("SELECT * FROM trades WHERE id=?", (t["id"],))
            if t["status"] != "open":
                continue
        orders.place_exit(t, reason, aggressive=True)
        done.append(f"{t['symbol']}: {reason}")
    # also cancel any unfilled entry orders on the final day
    if last_day:
        for o in db.query("SELECT * FROM orders WHERE purpose='entry' AND status IN ('new','accepted','pending_new','partially_filled')"):
            get_broker().cancel_order(o["alpaca_id"])
    if done:
        log.info("pre-close exits: %s", done)
    return done
