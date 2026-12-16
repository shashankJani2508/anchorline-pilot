"""Operational checks and manual runs.

Usage (from the project root, with .env filled in):
  python -m scripts.ops check          # M1: paper guard, account, clock, calendar
  python -m scripts.ops ingest         # M2: fetch + dedupe + store news from all sources
  python -m scripts.ops classify       # M3: classify pending news with the bulk model
  python -m scripts.ops replay 2026-12-11   # dry-run one historical day through the pipeline (no orders)
  python -m scripts.ops smoke          # place and cancel one tiny paper order, confirm it in Alpaca
  python -m scripts.ops report-test    # send one report to the TEAM address only
  python -m scripts.ops report-preview # print today's report without sending
  python -m scripts.ops mail           # poll the inbox once and process mail
  python -m scripts.ops cycle          # run one live decision cycle now (respects DRY_RUN)
  python -m scripts.ops linkcheck      # dashboard + news URLs must return HTTP 200
  python -m scripts.ops snapshot       # record a portfolio snapshot
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timedelta, timezone

from anchorline import db

try:
    sys.stdout.reconfigure(encoding="utf-8")  # Windows consoles
except Exception:
    pass
from anchorline.config.rules import current_rules, ensure_default_rules
from anchorline.ingest.base import ensure_sources
from anchorline.settings import ET, get_settings


def init():
    s = get_settings()
    db.connect()
    ensure_default_rules()
    ensure_sources()
    return s


def check():
    s = init()
    from anchorline.execute.broker import get_broker
    from anchorline import market
    b = get_broker()
    print("paper URL guard OK:", b.base_url)
    a = b.account()
    print(f"account {a.get('account_number')} status={a.get('status')} equity={a.get('equity')} cash={a.get('cash')}"
          f" multiplier={a.get('multiplier')} shorting_enabled={a.get('shorting_enabled')}")
    print("clock:", b.clock())
    print("pilot sessions:", market.pilot_sessions())
    print("rules version:", current_rules()[0])


def ingest():
    init()
    from anchorline.ingest.run import scan
    print(json.dumps(scan(), indent=2))
    for r in db.query("SELECT source, COUNT(*) n FROM news_items GROUP BY source"):
        print(r)
    for r in db.query("SELECT source, headline, url, tickers FROM news_items ORDER BY published_at DESC LIMIT 8"):
        print("-", r["source"], r["tickers"], r["headline"][:90], r["url"])


def classify():
    init()
    from anchorline.analyze.classify import classify_pending
    print("classified:", classify_pending())
    for r in db.query("SELECT s.ticker, s.direction, s.sentiment, s.materiality, n.headline FROM signals s JOIN news_items n"
                      " ON n.id=s.news_id ORDER BY s.score DESC LIMIT 15"):
        print(f"{r['ticker']:6} {r['direction']:8} s={r['sentiment']:+.2f} m={r['materiality']:.2f} {r['headline'][:90]}")


def replay(day: str):
    """Dry-run: pull one historical day of Alpaca news, classify, propose, run the risk gate; never orders."""
    import os
    os.environ["DRY_RUN"] = "1"
    os.environ["DB_PATH"] = "./data/replay.db"  # never touches the live database
    if os.path.exists("./data/replay.db"):
        os.remove("./data/replay.db")
    from anchorline import settings as st
    st.reset_settings_for_tests()
    s = init()
    assert s.dry_run
    from anchorline.analyze import propose
    from anchorline.analyze.classify import classify_pending
    from anchorline.ingest import alpaca_news
    from anchorline.ingest.base import store
    from anchorline.execute.broker import get_broker
    start = datetime.fromisoformat(day).replace(tzinfo=ET) - timedelta(hours=8)
    end = start + timedelta(hours=18)
    items = []
    token = None
    for _ in range(4):
        d = get_broker().news(start=start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                              end=end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), limit=50, page_token=token)
        for n in d.get("news", []):
            items.append(alpaca_news.NewsItem(source="alpaca_news", url=n["url"], headline=n["headline"],
                                              summary=n.get("summary", ""), tickers=n.get("symbols", [])[:8],
                                              published_at=datetime.fromisoformat(n["created_at"].replace("Z", "+00:00"))))
        token = d.get("next_page_token")
        if not token:
            break
    print("stored", store(items), "historical items for", day)
    # widen freshness so the historical day is in-window; simulate 11:00 ET that day
    from anchorline.config import rules as R
    _, rules = current_rules()
    hours = (datetime.now(timezone.utc) - start).total_seconds() / 3600 + 24
    R.apply_changes({"freshness_window_hours": min(168, hours)}, origin="replay", email_message_id=None,
                    quoted_instruction=None, summary="replay: widen freshness window")
    print("classified", classify_pending(max_items=200))
    fake_now = datetime.fromisoformat(day).replace(hour=11, tzinfo=ET)
    propose.market.now_et = lambda: fake_now  # type: ignore
    res = propose.decision_cycle("replay")
    print(json.dumps(res, indent=2))
    for p in db.query("SELECT p.ticker, p.weighted_confidence, p.status, p.thesis, r.reasons FROM proposals p"
                      " LEFT JOIN risk_decisions r ON r.proposal_id=p.id"):
        print(f"- {p['ticker']} conf={p['weighted_confidence']} {p['status']}: {p['thesis'][:120]} | {p['reasons']}")
    from anchorline.report.daily import build
    print("\n" + build()[1])


def smoke():
    init()
    from anchorline.execute.broker import get_broker, last_price
    b = get_broker()
    sym = "F"
    px = last_price(b.snapshot(sym)) or 10.0
    limit = round(px * 0.80, 2)  # far below market: will not fill
    coid = f"al-smoke-{int(time.time())}"
    o = b.submit_order(symbol=sym, qty=1, side="buy", order_type="limit", limit_price=limit, client_order_id=coid,
                       time_in_force="day")
    print("submitted:", o["id"], o["status"], o["client_order_id"])
    time.sleep(2)
    b.cancel_order(o["id"])
    time.sleep(2)
    got = b.get_order_by_client_id(coid)
    print("confirmed in Alpaca:", got["id"], "status:", got["status"])
    assert got["status"] in ("canceled", "pending_cancel")


def report_test():
    init()
    from anchorline.report.daily import send_daily
    print(send_daily(test=True))


def report_preview():
    init()
    from anchorline.report.daily import build
    print(build()[1])


def mail():
    init()
    from anchorline.mail.handler import poll_and_process
    print(json.dumps(poll_and_process(), indent=2, default=str))


def cycle():
    init()
    from anchorline.analyze.classify import classify_pending
    from anchorline.analyze.propose import decision_cycle
    from anchorline.ingest.run import scan
    scan()
    classify_pending()
    print(json.dumps(decision_cycle("manual"), indent=2))


def linkcheck():
    init()
    from anchorline.scheduler.jobs import link_check
    print(json.dumps(link_check(), indent=2))


def snapshot():
    init()
    from anchorline.scheduler.jobs import snapshot as snap
    print(snap("manual"))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    fn = {"check": check, "ingest": ingest, "classify": classify, "smoke": smoke, "report-test": report_test,
          "report-preview": report_preview, "mail": mail, "cycle": cycle, "linkcheck": linkcheck,
          "snapshot": snapshot}.get(cmd)
    if cmd == "replay":
        replay(sys.argv[2] if len(sys.argv) > 2 else "2026-12-11")
    elif fn:
        fn()
    else:
        print(__doc__)
