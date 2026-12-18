"""Scheduled jobs (all times America/New_York) with idempotent run keys, retries and failure alerts."""
from __future__ import annotations

import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import Callable

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from .. import db, market
from ..settings import ET, get_settings
from ..util import check_url, log


def run_job(name: str, fn: Callable[[], object], *, run_key: str | None = None, attempts: int = 3,
            once: bool = False) -> object:
    """Run a job with retries/backoff. With once=True a completed run_key is never repeated (idempotent)."""
    key = run_key or db.iso()
    if once:
        prev = db.one("SELECT status FROM job_runs WHERE job=? AND run_key=?", (name, key))
        if prev and prev["status"] == "ok":
            log.info("job %s/%s already done; skipping", name, key)
            return None
    db.execute("INSERT INTO job_runs(job,run_key,started_at,status,attempts) VALUES(?,?,?,?,0)"
               " ON CONFLICT(job,run_key) DO UPDATE SET started_at=excluded.started_at, status='running'",
               (name, key, db.iso(), "running"))
    err = None
    for i in range(attempts):
        try:
            result = fn()
            db.execute("UPDATE job_runs SET finished_at=?, status='ok', attempts=?, detail=? WHERE job=? AND run_key=?",
                       (db.iso(), i + 1, str(result)[:2000], name, key))
            return result
        except Exception as e:
            err = e
            log.error("job %s attempt %d failed: %s", name, i + 1, e)
            time.sleep(min(60, 5 * 2 ** i))
    tb = "".join(traceback.format_exception(err))[-3000:] if err else ""
    db.execute("UPDATE job_runs SET finished_at=?, status='failed', attempts=?, detail=? WHERE job=? AND run_key=?",
               (db.iso(), attempts, tb, name, key))
    from ..mail.sender import alert
    alert(f"job {name} failed", f"Job {name} ({key}) failed after {attempts} attempts.\n\n{tb}")
    return None


def _today() -> str:
    return market.now_et().date().isoformat()


def _trading_today() -> bool:
    try:
        return market.is_trading_day(_today())
    except Exception as e:
        log.warning("calendar unavailable: %s", e)
        return datetime.now(ET).weekday() < 5


# ---------------- job bodies ----------------

def self_check_text(now: datetime | None = None) -> tuple[str, str, bool]:
    """Plain-language health check of today's run so far. Returns (subject, body, all_ok)."""
    now = now or datetime.now(timezone.utc)
    now_et = now.astimezone(ET)
    today = now_et.date().isoformat()
    start_utc = datetime(now_et.year, now_et.month, now_et.day, tzinfo=ET).astimezone(timezone.utc).isoformat()
    checks: list[tuple[str, bool, str]] = []

    def last(job: str):
        return db.one("SELECT status, started_at, detail FROM job_runs WHERE job=? AND started_at>=? ORDER BY id DESC LIMIT 1",
                      (job, start_utc))

    for job, label in (("premarket_scan", "Pre-market news scan (17:00 IST)"),
                       ("rules_and_inbox", "Inbox and rules check (18:00 IST)"),
                       ("daily_report", "Daily report job (18:30 IST)")):
        r = last(job)
        checks.append((label, bool(r and r["status"] == "ok"), r["status"] if r else "did not run"))

    news = (db.one("SELECT COUNT(*) c FROM news_items WHERE fetched_at>=?", (start_utc,)) or {"c": 0})["c"]
    checks.append(("News items fetched today", news > 0, str(news)))
    sig = (db.one("SELECT COUNT(*) c FROM signals s JOIN news_items n ON n.id=s.news_id WHERE n.fetched_at>=?",
                  (start_utc,)) or {"c": 0})["c"]
    ai = db.one("SELECT COUNT(*) c, COALESCE(SUM(input_tokens+output_tokens),0) t FROM costs WHERE kind='llm' AND date_et=?",
                (today,)) or {"c": 0, "t": 0}
    checks.append(("AI (Gemini) calls today", ai["c"] > 0, f"{ai['c']} calls, {ai['t']:,} tokens, {sig} trade signals"))
    rep = db.one("SELECT status, sent_at FROM reports WHERE report_date=?", (today,))
    checks.append(("Report sent to " + get_settings().report_to, bool(rep and rep["status"] == "sent"),
                   f"{rep['status']} at {rep['sent_at']}" if rep else "not sent"))
    fails = db.query("SELECT job, run_key FROM job_runs WHERE status='failed' AND started_at>=?", (start_utc,))
    checks.append(("Failed jobs today", not fails, ", ".join(f"{f['job']}" for f in fails) or "none"))
    try:
        from ..execute.broker import get_broker
        acct = get_broker().account()
        checks.append(("Alpaca paper account", acct.get("status") == "ACTIVE",
                       f"{acct.get('status')}, equity ${float(acct.get('equity', 0)):,.2f}"))
    except Exception as e:
        checks.append(("Alpaca paper account", False, f"unreachable: {str(e)[:80]}"))

    all_ok = all(ok for _, ok, _ in checks)
    lines = [f"Anchorline self-check, {market.fmt_both(now)}", "",
             "Everything is working." if all_ok else "ATTENTION: something needs a look (see FAIL lines).", ""]
    lines += [f"[{'OK  ' if ok else 'FAIL'}] {label}: {info}" for label, ok, info in checks]
    lines += ["", "Next: the US market opens at 20:00 IST; trading runs on its own until 02:30 IST.",
              f"Dashboard: {get_settings().public_base_url}/karthik", "",
              "Paper trading only (no real money). This is a learning exercise; nothing here is investment advice."]
    subject = f"Anchorline self-check {today}: {'all OK' if all_ok else 'ATTENTION needed'}"
    return subject, "\n".join(lines), all_ok


def startup_catchup():
    """After a restart: resend replies that failed while SMTP was blocked, and send today's report if it is due
    (08:00-09:30 ET on a pilot day) but has not gone out yet."""
    try:
        from ..mail.relay import resend_failed_replies
        if get_settings().mail_transport == "relay":
            log.info("resent failed replies: %s", resend_failed_replies())
    except Exception as e:
        log.error("resend failed replies: %s", e)
    try:
        now = market.now_et()
        if _today() in market.pilot_sessions() and (8, 0) <= (now.hour, now.minute) < (9, 30):
            if not db.one("SELECT id FROM reports WHERE report_date=? AND status='sent'", (_today(),)):
                run_job("daily_report", job_report, run_key=_today(), once=True, attempts=2)
            if not db.one("SELECT id FROM job_runs WHERE job='self_check' AND run_key=? AND status='ok'", (_today(),)) \
                    and (now.hour, now.minute) >= (8, 10):
                run_job("self_check", job_self_check, run_key=_today(), once=True, attempts=2)
    except Exception as e:
        log.error("startup catch-up: %s", e)


def job_self_check():
    if _today() not in market.pilot_sessions():
        return "not a pilot day"
    from ..mail.sender import send
    s = get_settings()
    subject, body, ok = self_check_text()
    send(s.alert_to, subject, body, kind="alert")
    return subject


def job_premarket_scan():
    from ..analyze.classify import classify_pending
    from ..ingest.run import scan
    r = scan()
    n = classify_pending()
    return {"scan": r, "classified": n}


def job_mail():
    from ..mail.handler import poll_and_process
    return poll_and_process()


def job_report():
    from ..report.daily import send_daily
    today = _today()
    s = get_settings()
    final_day = (datetime.fromisoformat(s.pilot_end) + timedelta(days=1)).date().isoformat()
    if not (_trading_today() and s.pilot_start <= today <= s.pilot_end) and today != final_day:
        return "no report today"
    return send_daily()


def job_morning_exits():
    if not _trading_today() or not market.is_open_now():
        return "market closed"
    from ..execute.orders import reconcile
    from ..positions.exits import morning_exits
    reconcile()
    return morning_exits()


def job_intraday():
    """News re-scan + decide + execute (every 30 min in the entry window)."""
    if not _trading_today() or not market.is_open_now():
        return "market closed"
    from ..analyze.classify import classify_pending
    from ..analyze.propose import decision_cycle
    from ..execute.orders import reconcile
    from ..ingest.run import scan
    reconcile()
    scan()
    classify_pending()
    return decision_cycle("intraday")


def job_monitor():
    """Every 5 min while open: reconcile fills, stale orders, stop/take-profit, pre-close safety net."""
    if not _trading_today() or not market.is_open_now():
        return "market closed"
    from ..execute.orders import manage_stale_orders, reconcile
    from ..positions.exits import intraday_exit_checks, preclose_exits
    reconcile()
    manage_stale_orders()
    out = {"exits": intraday_exit_checks()}
    mtc = market.minutes_to_close()
    if mtc is not None and mtc <= 15:
        out["preclose"] = run_job("preclose", preclose_exits, run_key=f"{_today()}-{int(mtc) // 5}", attempts=2)
    snapshot("intraday")
    return out


def job_after_close():
    if not _trading_today():
        return "not a trading day"
    from ..execute.orders import orphan_positions, reconcile
    from ..learn.trust import run as learn
    reconcile()
    changes = learn()
    snapshot("close")
    record_infra_cost()
    orphans = orphan_positions()
    if orphans:
        from ..mail.sender import alert
        alert("untracked positions", f"Positions without a trade record: {orphans}")
    return {"trust_changes": changes, "orphans": orphans}


def snapshot(kind: str = "intraday") -> dict:
    from ..execute.broker import get_broker, last_price
    b = get_broker()
    acct = b.account()
    positions = b.positions()
    equity = float(acct["equity"])
    spy = None
    try:
        spy = last_price(b.snapshot("SPY"))
    except Exception:
        pass
    max_pos = max([abs(float(p["market_value"])) / equity for p in positions], default=0.0) if equity else 0.0
    ts = db.iso()
    db.execute("INSERT INTO portfolio_snapshot(ts,date_et,equity,cash,buying_power,long_market_value,spy_price,max_position_pct,kind)"
               " VALUES(?,?,?,?,?,?,?,?,?)",
               (ts, _today(), equity, float(acct["cash"]), float(acct["buying_power"]),
                float(acct.get("long_market_value") or 0), spy, max_pos, kind))
    for p in positions:
        db.execute("INSERT INTO positions_snapshot(ts,symbol,qty,avg_entry,market_value,unrealized_pl) VALUES(?,?,?,?,?,?)",
                   (ts, p["symbol"], float(p["qty"]), float(p["avg_entry_price"]), float(p["market_value"]),
                    float(p["unrealized_pl"])))
    return {"equity": equity, "positions": len(positions)}


def record_infra_cost() -> None:
    d = _today()
    if not db.one("SELECT id FROM costs WHERE kind='infra' AND date_et=?", (d,)):
        db.execute("INSERT INTO costs(ts,date_et,kind,model,purpose,input_tokens,output_tokens,usd) VALUES(?,?,?,?,?,?,?,?)",
                   (db.iso(), d, "infra", "hosting", "always-on container + volume", 0, 0,
                    get_settings().infra_cost_usd_per_day))


def link_check() -> dict:
    """Dashboard URLs and every news URL behind a trade must return HTTP 200."""
    s = get_settings()
    bad = []
    urls = [f"{s.public_base_url}/{p}" for p in ("karthik", "family", "anand", "health")]
    for t in db.query("SELECT news_urls FROM trades WHERE status NOT IN ('rejected')"):
        urls.extend(db.loads(t["news_urls"], []))
    from ..ingest.edgar import _ua
    for u in dict.fromkeys(urls):
        st = check_url(u, user_agent=_ua() if "sec.gov" in u else None, cache_minutes=0)
        if st != 200:
            bad.append(f"{u} -> {st}")
    if bad:
        from ..mail.sender import alert
        alert("link check failures", "\n".join(bad))
    return {"checked": len(urls), "bad": bad}


# ---------------- scheduler ----------------

_sched: BackgroundScheduler | None = None


def start() -> BackgroundScheduler:
    global _sched
    if _sched:
        return _sched
    sch = BackgroundScheduler(timezone=ET, job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 600})
    wk = "mon-fri"

    def add(name, fn, trigger, once_key: Callable[[], str] | None = None):
        sch.add_job(lambda: run_job(name, fn, run_key=once_key() if once_key else None, once=bool(once_key)),
                    trigger, id=name, name=name, replace_existing=True)

    add("premarket_scan", job_premarket_scan, CronTrigger(day_of_week=wk, hour=6, minute=30, timezone=ET), _today)
    add("rules_and_inbox", job_mail, CronTrigger(day_of_week=wk, hour=7, minute=30, timezone=ET))
    add("mail_poll", job_mail, CronTrigger(minute="*/10", timezone=ET))
    # 08:00 ET, with catch-ups at 08:20 and 08:40 in case of a restart; the report is sent once per date.
    add("daily_report", job_report, CronTrigger(hour=8, minute="0,20,40", timezone=ET), _today)
    add("morning_exits", job_morning_exits, CronTrigger(day_of_week=wk, hour=9, minute="31,45", timezone=ET))
    add("intraday_cycle", job_intraday, CronTrigger(day_of_week=wk, hour="9-15", minute="5,35", timezone=ET))
    add("monitor", job_monitor, CronTrigger(day_of_week=wk, hour="9-16", minute="*/5", timezone=ET))
    add("after_close", job_after_close, CronTrigger(day_of_week=wk, hour=16, minute=15, timezone=ET), _today)
    add("link_check", link_check, CronTrigger(hour="*/3", minute=20, timezone=ET))
    # 08:10 ET / 18:40 IST: the system checks its own day so far and emails the team (not Karthik).
    add("self_check", job_self_check, CronTrigger(day_of_week=wk, hour=8, minute=10, timezone=ET), _today)
    sch.start()
    _sched = sch
    log.info("scheduler started with %d jobs", len(sch.get_jobs()))
    return sch


def jobs_overview() -> list[dict]:
    if not _sched:
        return []
    return [{"id": j.id, "next_run": j.next_run_time.isoformat() if j.next_run_time else None} for j in _sched.get_jobs()]
