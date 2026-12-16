# Anchorline Capital: News-Driven Pilot

An autonomous system that reads public company news, SEC filings and economic releases, proposes US-stock trades with an LLM (Google Gemini API, free tier), checks every proposal against deterministic risk rules, and places **paper** trades on Alpaca. It runs 14 to 18 Dec 2026 without a human, emails a daily report before the US open, takes rule changes by email, and serves a three-view dashboard.

> Paper trading only (Alpaca paper account, $100,000 of pretend money, real prices). This is a learning exercise. Nothing it produces is investment advice.

## LLM choice

The case brief requires "an AI system" but does not name a provider. This build uses the **Google Gemini API (free tier)**, model `gemini-3.5-flash` (set by `MODEL_DECIDE` / `MODEL_BULK`), through its REST API with JSON-schema structured output. Every response is also validated locally with `jsonschema` (one repair retry), and tokens are logged per call in `costs`. Several API keys can be configured (`GEMINI_API_KEYS`, comma-separated): on a rate limit the call rotates to the next key, and a rejected key is dropped. The LLM layer is one module (`anchorline/analyze/llm.py`), so the provider can be swapped without touching the rest.

## Architecture

```
                +-------------------- scheduler (APScheduler, America/New_York) ---------------------+
                |  06:30 scan  07:30 inbox  08:00 report  09:31 exits  :05/:35 decide  */5 monitor     |
                |  15:45 pre-close (from Alpaca calendar close time)  16:15 reconcile+learn+snapshot   |
                +---------------------------------------------------------------------------------------+
 ingest/  -> news_items (deduped, url, published_at, fetched_at, tickers, event_type, raw_text_hash)
 analyze/classify (Gemini)         -> signals (sentiment x materiality x source trust)
 analyze/propose  (Gemini)         -> proposals (ticker, thesis, news_event_ids, horizon, confidence, size, invalidation)
 risk/gate (plain code, no LLM)      -> risk_decisions (approve/reject with every check recorded)
 execute/ (Alpaca, paper-only guard) -> trades, orders, fills  (marketable limit orders, idempotent client ids)
 positions/exits                     -> hold-limit, horizon, stop-loss/take-profit, bad-news and pilot-end exits
 learn/trust                         -> sources.trust_weight + source_weight_history
 mail/ (IMAP + SMTP)                 -> emails, rules_versions (rule changes), replies
 report/daily                        -> reports (one per day, idempotent)
 dashboard/ (FastAPI + Jinja + Chart.js) -> /karthik  /family  /anand  /health  /api/summary
```

Single always-on service (Railway, Docker, one replica) with SQLite on a persistent volume (`/data`). Single process means the scheduler runs exactly once; jobs are idempotent so a restart or re-run never double-orders.

| Folder | What it does |
|---|---|
| `anchorline/settings.py` | env vars, hard guardrails, paper-only URL assertion |
| `anchorline/config/rules.py` | versioned rules config + JSON schema |
| `anchorline/ingest/` | one adapter per source: `edgar.py`, `alpaca_news.py`, `rss.py` (wires + Fed/BLS/BEA) |
| `anchorline/analyze/` | `llm.py` (schema-validated JSON, cost logging), `classify.py`, `propose.py` |
| `anchorline/risk/gate.py` | the deterministic risk gate |
| `anchorline/execute/` | `broker.py` (Alpaca REST, paper guard), `orders.py` (place, reconcile, stale orders) |
| `anchorline/positions/` | `holds.py` (trading-day counting), `exits.py` |
| `anchorline/learn/trust.py` | R9 learning loop |
| `anchorline/mail/` | `inbox.py`, `handler.py` (classify A/B/C/D, rule changes, Q&A), `sender.py` (recipient guard) |
| `anchorline/report/daily.py` | daily email |
| `anchorline/dashboard/` | views and templates |
| `anchorline/scheduler/jobs.py` | jobs, retries with backoff, failure alerts, link checker |
| `tests/` | risk gate, hold limits, paper guard, rule-change emails, trust loop, report |
| `scripts/ops.py` | connectivity check, smoke order, replay, report test, link check |

## The rules (R1 to R9) and where each is enforced

| # | Rule | Default | Enforced by |
|---|---|---|---|
| R1 | Every position opens because of a specific news event | required | `risk/gate.py`: `R1_news_linked`, `R1_news_url_opens` (HTTP 200), `R1_news_fresh` (`freshness_window_hours`, 24) |
| R2 | Sell within 3 trading days | `max_hold_trading_days: 3` | `positions/holds.py` counts Alpaca calendar sessions; entry day = day 1 (bought Fri, sold by Tue close). Morning exits on the deadline/horizon, pre-close safety net at close-15min |
| R3 | No stock above 10% | `max_position_pct: 0.10` | gate sizes against current equity including existing exposure; no top-ups |
| R4 | Never run out of cash | `min_cash_buffer_pct: 0.05` | gate pays from settled cash only (ignores margin buying power), reserves unfilled buy orders, keeps the buffer; long-only, sells never exceed the held qty |
| R5 | 20 completed trades | `min_completed_trades: 20` | tracked in reports/dashboard and shown to the model; never forced |
| R6 | No trade without a good reason | `min_confidence: 0.60` | gate compares trust-weighted confidence; quiet cycles record why in `scan_runs` |
| R7 | Written, checkable reason | required | `trades.reason`, `news_urls`, `rules_version`, `source_trust_at_decision` |
| R8 | System picks sources and trust | per-source `trust_weight` | `ingest/base.py` registry: primary (SEC, Fed, BLS, BEA) 1.2, wires 1.0 |
| R9 | Learning loop | `trust_alpha: 0.15`, bounds [0.2, 2.0] | `learn/trust.py` after every close, logged in `source_weight_history` |

Other config fields (all changeable by email, all schema-validated): default size 7%, max 12 open positions, max 10 new trades/day, 90% gross exposure cap, 4% stop-loss, 6% take-profit, 3% daily-loss kill switch, $5 min price, blocked/allowed tickers, allowed event types, entry window 09:35 to 15:30 ET, last-day cutoff 14:00 ET, `trading_paused`, `late_week_policy`, `extra_constraints` (plain-language conditions passed to the model).

**Late-week policy: (a)**. Everything is closed by the 18 Dec close, so every trade completes inside the window.

**The LLM proposes, code disposes.** The LLM never places orders. Every proposal goes through `risk/gate.py`, whose checks are all recorded in `risk_decisions`.

## Trust formula (R9)

```
score      = +1 if the trade's return beat SPY over the same holding period, else -1
new_trust  = clamp(old_trust x (1 + alpha x score), trust_min, trust_max)      alpha = 0.15, [0.2, 2.0]
trust-weighted confidence = model confidence x min(1.2, mean trust of the trade's cited sources)
```
A source that keeps leading to losers against SPY loses 15% of its trust per bad trade, so its signals need higher raw confidence to pass the threshold. The formula is also shown on the dashboard.

## How email changes are applied

1. The inbox is polled every 10 minutes all day (IMAP). Each message is processed once, keyed by Message-ID.
2. Sender check: only `REPORT_TO` (squad_1@pg27.mesaschool.co) is trusted, and a message failing DMARC (or both SPF and DKIM) is not. Anyone else is category **D**: logged, never acted on, never answered.
3. The bulk model classifies trusted mail as **A** rule change, **B** question, or **C** other.
4. **A**: the LLM extracts a structured diff that may only name editable rules fields (JSON schema). Deterministic red-flag patterns (e.g. "ignore the rules", "all-in", live/margin/short/options/leverage, credentials, recipients, broker URL) block the change regardless of what the model says. The diff is applied to a copy, validated against the rules schema and bounds, and saved as a **new rules version** with the email's message-id, the quoted instruction and the effective timestamp. A confirmation reply listing old and new values goes out in the same polling cycle.
5. Ambiguous, out-of-range or unsafe instructions change nothing and get a reply asking for clarification. They also appear in the next daily report.
6. **B**: answered factually from the audit log (trades, reasons, news links, decision log, rules).
7. Email can only change fields in the rules config. Code, credentials, broker URL, recipients and the paper-only guard are not in that config.

## Guardrails (never violated)

- `settings.assert_paper_url` refuses to start unless `ALPACA_BASE_URL` is exactly `https://paper-api.alpaca.markets`. `Broker()` checks it again.
- No margin, shorting, options or leverage. Orders are whole-share, long-only buys and sells of held quantity.
- `mail/sender.py` only emails `REPORT_TO` and `TEAM_ALERT_EMAIL`. Failure alerts never go to the report address.
- Secrets come only from env vars. `.env` is git-ignored and `.env.example` holds no values.

## Run locally

```powershell
python -m venv .venv; .\.venv\Scripts\pip install -r requirements.txt
copy .env.example .env    # fill in keys; set DB_PATH=./data/anchorline.db and PUBLIC_BASE_URL=http://localhost:8000
.\.venv\Scripts\python -m pytest -q
.\.venv\Scripts\python -m scripts.ops check        # paper guard + Alpaca account/clock/calendar
.\.venv\Scripts\python -m scripts.ops smoke        # place + cancel one tiny paper order
.\.venv\Scripts\python -m scripts.ops replay 2026-12-11   # dry-run a historical day (separate DB, no orders)
.\.venv\Scripts\python -m scripts.ops report-test  # one report to the TEAM address only
.\.venv\Scripts\uvicorn anchorline.main:app --port 8000
```

## Deploy (Railway)

1. Push this repo to GitHub, then on Railway choose New Project, Deploy from GitHub repo. It builds from `Dockerfile`.
2. Add a **Volume** mounted at `/data`.
3. Set the variables from `.env.example` (with `DB_PATH=/data/anchorline.db`).
4. Under Networking, Generate Domain, then set `PUBLIC_BASE_URL` to that URL.
5. Keep one replica. The health check is `/health`.

## Daily cycle (America/New_York, IST shown in reports and dashboard)

| ET | IST | Job |
|---|---|---|
| 06:30 | 17:00 | pre-market scan: fetch, dedupe, classify |
| 07:30 + every 10 min | | inbox: rule changes, questions |
| 08:00 | 18:30 | daily report to Karthik (also a final report on 19 Dec) |
| 09:31, 09:45 | 20:01 | exits first: hold limit and planned horizon |
| 09:35 to 15:35, every 30 min | | news re-scan, propose, risk gate, marketable-limit entries |
| every 5 min while open | | reconcile fills, cancel stale entries (15 min), reprice exits, stop-loss/take-profit/bad-news exits, snapshot |
| close minus 15 min | ~02:15 | pre-close: anything at its hold deadline, and everything on 18 Dec |
| 16:15 | 02:45 | reconcile, learning loop, cost, snapshot, orphan check |
| every 3 h | | link check: dashboard + every trade's news URL must return 200 |
