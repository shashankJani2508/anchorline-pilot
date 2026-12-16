from anchorline import db
from anchorline.learn import trust
from anchorline.report import daily


def _closed_trade(symbol, pnl_pct, spy_ret, sources=("alpaca_news",)):
    db.execute(
        "INSERT INTO trades(symbol,status,qty,entry_price,exit_price,entry_at,exit_at,pnl,pnl_pct,spy_ret,excess_ret,score,"
        "sources,news_urls,reason,rules_version,created_at,entry_session,deadline_session) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (symbol, "closed", 10, 100, 100 * (1 + pnl_pct), "2026-12-14T15:00:00+00:00", "2026-12-15T15:00:00+00:00",
         1000 * pnl_pct, pnl_pct, spy_ret, pnl_pct - spy_ret, 1 if pnl_pct > spy_ret else -1, db.dumps(list(sources)),
         db.dumps(["https://example.com/n"]), "test reason", 1, db.iso(), "2026-12-14", "2026-12-16"),
    )


def test_update_weight_formula():
    assert trust.update_weight(1.0, 1, 0.15, 0.2, 2.0) == 1.15
    assert trust.update_weight(1.0, -1, 0.15, 0.2, 2.0) == 0.85
    assert trust.update_weight(0.21, -1, 0.15, 0.2, 2.0) == 0.2  # clamped


def test_losing_source_loses_trust_and_change_is_logged():
    _closed_trade("AAA", -0.02, 0.01)
    _closed_trade("BBB", -0.01, 0.00)
    changes = trust.run()
    assert len(changes) == 2
    w = db.one("SELECT trust_weight FROM sources WHERE name='alpaca_news'")["trust_weight"]
    assert abs(w - 1.0 * 0.85 * 0.85) < 1e-3
    hist = db.query("SELECT * FROM source_weight_history")
    assert len(hist) == 2 and "vs SPY" in hist[0]["reason"]
    assert trust.run() == []  # idempotent: each trade learned once


def test_report_quiet_day_says_why(monkeypatch):
    monkeypatch.setattr(daily, "portfolio_numbers", lambda: {"equity": 100000, "cash": 100000, "pnl": 0, "pnl_pct": 0,
                                                             "completed": 0, "wins": 0})
    monkeypatch.setattr(daily.market, "pilot_day_number", lambda d: (3, 5))
    monkeypatch.setattr(daily.market, "pilot_sessions", lambda: ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"])
    monkeypatch.setattr(daily.market, "previous_session", lambda d: "2026-12-15")
    db.execute("INSERT INTO scan_runs(ts,date_et,kind,candidates,proposals,approved,rejected,summary,rules_version) VALUES(?,?,?,?,?,?,?,?,?)",
               (db.iso(), "2026-12-15", "intraday", 3, 0, 0, 0, "3 candidates, none above the confidence threshold: ...", 1))
    subject, text, html = daily.build()
    assert "No trades were made" in text and "none above the confidence threshold" in text
    assert "Rules version in force: v1" in text and "IST" in text and "ET" in text
    assert "nothing here is investment advice" in text
    assert "COST" in text


def test_report_lists_trades_with_news_link(monkeypatch):
    monkeypatch.setattr(daily, "portfolio_numbers", lambda: {"equity": 100500, "cash": 90000, "pnl": 500, "pnl_pct": 0.005,
                                                             "completed": 1, "wins": 1})
    monkeypatch.setattr(daily.market, "previous_session", lambda d: "2026-12-15")
    monkeypatch.setattr(daily.market, "pilot_sessions", lambda: [])
    monkeypatch.setattr(daily.market, "pilot_day_number", lambda d: (2, 5))
    _closed_trade("WIN", 0.03, 0.01)
    subject, text, _ = daily.build()
    assert "SELL WIN" in text and "https://example.com/n" in text and "Original reason" in text
    assert "Completed trades 1 of target 20" in text
