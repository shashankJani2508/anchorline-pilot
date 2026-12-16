"""Daily email report, sent ~08:00 ET (~6:30 pm IST) before the US open."""
from __future__ import annotations

import html as htmllib
import json
from datetime import datetime, timedelta, timezone

from .. import db, market
from ..config.rules import current_rules
from ..settings import ET, IST, get_settings
from ..util import log

DISCLAIMER = "Paper trading only (no real money). This is a learning exercise; nothing here is investment advice."


def _since() -> str:
    row = db.one("SELECT sent_at FROM reports WHERE status='sent' AND report_date NOT LIKE 'test%' ORDER BY id DESC LIMIT 1")
    if row:
        return row["sent_at"]
    return datetime(2026, 12, 13, 0, 0, tzinfo=timezone.utc).isoformat()


def _money(x: float | None) -> str:
    return "-" if x is None else f"${x:,.2f}"


def _t(ts: str | None) -> str:
    if not ts:
        return "-"
    try:
        return market.fmt_both(datetime.fromisoformat(ts.replace("Z", "+00:00")))
    except Exception:
        return ts


def portfolio_numbers() -> dict:
    s = get_settings()
    try:
        from ..execute.orders import portfolio_state
        st = portfolio_state()
        equity, cash = st["equity"], st["cash"]
    except Exception:
        snap = db.one("SELECT * FROM portfolio_snapshot ORDER BY id DESC LIMIT 1") or {}
        equity, cash = snap.get("equity") or s.initial_capital, snap.get("cash") or s.initial_capital
    pnl = equity - s.initial_capital
    completed = (db.one("SELECT COUNT(*) c FROM trades WHERE status='closed'") or {"c": 0})["c"]
    wins = (db.one("SELECT COUNT(*) c FROM trades WHERE status='closed' AND pnl>0") or {"c": 0})["c"]
    return {"equity": equity, "cash": cash, "pnl": pnl, "pnl_pct": pnl / s.initial_capital, "completed": completed,
            "wins": wins}


def cost_for(date_et: str) -> dict:
    rows = db.query("SELECT model, SUM(input_tokens) it, SUM(output_tokens) ot, SUM(usd) usd, COUNT(*) n FROM costs"
                    " WHERE kind='llm' AND date_et=? GROUP BY model", (date_et,))
    llm = sum(r["usd"] or 0 for r in rows)
    infra = get_settings().infra_cost_usd_per_day
    return {"by_model": rows, "llm": llm, "infra": infra, "total": llm + infra}


def build(now: datetime | None = None) -> tuple[str, str, str]:
    s = get_settings()
    now = now or datetime.now(timezone.utc)
    now_et = now.astimezone(ET)
    today = now_et.date().isoformat()
    since = _since()
    version, rules = current_rules()
    day_n, total = market.pilot_day_number(today)
    is_pilot_day = today in market.pilot_sessions()

    opened = db.query("SELECT * FROM trades WHERE entry_at IS NOT NULL AND entry_at>? ORDER BY entry_at", (since,))
    closed = db.query("SELECT * FROM trades WHERE status='closed' AND exit_at>? ORDER BY exit_at", (since,))
    still_open = db.query("SELECT * FROM trades WHERE status IN ('open','pending_exit') ORDER BY entry_at")
    pending = db.query("SELECT * FROM trades WHERE status='pending_entry'")
    scans = db.query("SELECT * FROM scan_runs WHERE ts>? ORDER BY id", (since,))
    rule_changes = db.query("SELECT * FROM rules_versions WHERE created_at>? ORDER BY version", (since,))
    emails = db.query("SELECT * FROM emails WHERE direction='in' AND processed_at>? AND lower(from_addr)=? ORDER BY id",
                      (since, get_settings().report_to.lower()))
    p = portfolio_numbers()
    yday = market.previous_session(today) or (now_et.date() - timedelta(days=1)).isoformat()
    cost = cost_for(yday)

    L: list[str] = []
    title = (f"Anchorline pilot - day {day_n} of {total}" if is_pilot_day else
             f"Anchorline pilot - {'final' if today > s.pilot_end else 'pre-pilot'} report")
    L.append(title)
    L.append(f"{now_et.strftime('%a %d %b %Y %H:%M')} ET  |  {now.astimezone(IST).strftime('%a %d %b %Y %H:%M')} IST")
    L.append(f"Rules version in force: v{version}")
    L.append("")
    L.append("1) TRADES SINCE THE LAST REPORT")
    if not opened and not closed:
        L.append("   No trades were made since the last report.")
        reasons = [sc["summary"] for sc in scans if sc["summary"]]
        if reasons:
            L.append(f"   Why: {len(scans)} decision cycle(s) ran. Latest: {reasons[-1][:400]}")
        else:
            try:
                nxt = market.fmt_both(datetime.fromisoformat(market.clock()["next_open"]))
            except Exception:
                nxt = "09:30 ET / 20:00 IST"
            first = not db.one("SELECT id FROM reports WHERE status='sent' AND report_date<?", (today,))
            if first:
                L.append(f"   Why: this is the system's first report. No US trading session has run since it went live, "
                         f"so no trade decisions were due yet. It starts trading on its own at the next open "
                         f"({nxt}).")
            else:
                L.append(f"   Why: no US trading session ran since the last report (the market was closed), so no "
                         f"trade decisions were due. Next open: {nxt}.")
    for t in opened:
        L.append(f"   BUY  {t['symbol']}  {t['qty']} @ {_money(t['entry_price'])}  ({_t(t['entry_at'])})")
        L.append(f"        Why: {t['reason'][:300]}")
        for u in db.loads(t["news_urls"], [])[:2]:
            L.append(f"        News: {u}")
    for t in closed:
        L.append(f"   SELL {t['symbol']}  {t['qty']} @ {_money(t['exit_price'])}  ({_t(t['exit_at'])})  "
                 f"P&L {_money(t['pnl'])} ({(t['pnl_pct'] or 0):+.2%}, SPY {(t['spy_ret'] or 0):+.2%})")
        L.append(f"        Why sold: {t['exit_reason'] or '-'}")
        L.append(f"        Original reason: {t['reason'][:200]}")
        for u in db.loads(t["news_urls"], [])[:1]:
            L.append(f"        News: {u}")
    L.append("")
    L.append("2) EARLIER TRADES")
    if still_open:
        try:
            from ..execute.broker import get_broker
            pos = {x["symbol"]: x for x in get_broker().positions()}
        except Exception:
            pos = {}
        for t in still_open:
            x = pos.get(t["symbol"], {})
            upl = float(x.get("unrealized_pl") or 0)
            L.append(f"   OPEN {t['symbol']} {t['qty']} sh, bought {_money(t['entry_price'])}, now "
                     f"{_money(float(x['current_price'])) if x.get('current_price') else '-'}, unrealized {_money(upl)}; "
                     f"must sell by close of {t['deadline_session']}")
    else:
        L.append("   No open positions.")
    if pending:
        L.append(f"   {len(pending)} buy order(s) waiting to fill: " + ", ".join(t["symbol"] for t in pending))
    L.append("")
    L.append("3) PORTFOLIO")
    L.append(f"   Equity {_money(p['equity'])}   Cash {_money(p['cash'])}")
    L.append(f"   P&L since start {_money(p['pnl'])} ({p['pnl_pct']:+.2%})")
    L.append(f"   Completed trades {p['completed']} of target {rules['min_completed_trades']}"
             f" (wins {p['wins']}); quality is never sacrificed to hit the target.")
    L.append("")
    L.append("4) RULE CHANGES AND EMAILS")
    if not rule_changes and not emails:
        L.append("   None since the last report.")
    for r in rule_changes:
        L.append(f"   Rules v{r['version']} ({r['origin']}, effective {_t(r['effective_at'])}): {r['change_summary']}")
    for e in emails:
        L.append(f"   Email from {e['from_addr']} \"{e['subject'][:80]}\": {e['category']} -> {e['action']}")
        if "clarification" in (e["action"] or "") or "rejected" in (e["action"] or ""):
            L.append(f"        Pending your reply: {(e['notes'] or '')[:200]}")
    L.append("")
    L.append(f"5) COST OF RUNNING THE SYSTEM ({yday})")
    for r in cost["by_model"]:
        L.append(f"   {r['model']}: {r['n']} calls, {int(r['it'] or 0):,} in / {int(r['ot'] or 0):,} out tokens = {_money(r['usd'])}")
    L.append(f"   LLM {_money(cost['llm'])} + infrastructure {_money(cost['infra'])} = {_money(cost['total'])}")
    L.append("")
    L.append(f"Dashboard: {s.public_base_url}/karthik")
    L.append(DISCLAIMER)
    text = "\n".join(L)
    subject = f"{title} | {now_et.strftime('%d %b')} | equity {_money(p['equity'])} ({p['pnl_pct']:+.2%})"
    html = ("<html><body style='font-family:Arial,sans-serif;font-size:14px'><pre style='font-family:Consolas,monospace;"
            "white-space:pre-wrap'>" + htmllib.escape(text) + "</pre></body></html>")
    return subject, text, html


def send_daily(test: bool = False) -> dict:
    from ..mail.sender import send
    s = get_settings()
    today = market.now_et().date().isoformat()
    key = f"test-{db.iso()}" if test else today
    if not test:
        existing = db.one("SELECT * FROM reports WHERE report_date=? AND status='sent'", (key,))
        if existing:
            return {"skipped": "already sent", "report_date": key}
    subject, text, html = build()
    to = s.alert_to if test else s.report_to
    db.execute("INSERT OR IGNORE INTO reports(report_date, subject, body, status) VALUES(?,?,?,?)", (key, subject, text, "building"))
    try:
        send(to, ("[TEST] " if test else "") + subject, text, html, kind="report")
        db.execute("UPDATE reports SET status='sent', sent_at=?, subject=?, body=? WHERE report_date=?",
                   (db.iso(), subject, text, key))
        log.info("daily report sent to %s", to)
        return {"sent": True, "to": to, "subject": subject}
    except Exception as e:
        db.execute("UPDATE reports SET status=? WHERE report_date=?", (f"failed: {e}"[:200], key))
        raise
