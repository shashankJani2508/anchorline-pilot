"""Environment-driven settings and hard guardrails.

Everything secret comes from environment variables. Nothing in here can be
changed by email: the email pipeline can only touch the rules config.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

try:  # local development convenience; on the host env vars are set directly
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # pragma: no cover
    pass

PAPER_TRADING_URL = "https://paper-api.alpaca.markets"
ALPACA_DATA_URL = "https://data.alpaca.markets"
ET = ZoneInfo("America/New_York")
IST = ZoneInfo("Asia/Kolkata")

# Hard guardrails (code-level constants, never editable at runtime)
GUARDRAILS = {
    "paper_only": True,
    "allow_margin": False,
    "allow_short": False,
    "allow_options": False,
    "allow_leverage": False,
}


class PaperOnlyViolation(RuntimeError):
    """Raised when anything tries to point the system at a non-paper broker."""


def assert_paper_url(url: str) -> str:
    """Refuse to run unless the trading URL is exactly Alpaca's paper URL."""
    normalized = (url or "").strip().rstrip("/")
    if normalized != PAPER_TRADING_URL:
        raise PaperOnlyViolation(
            f"Refusing to run: trading URL {normalized!r} is not the Alpaca paper URL "
            f"{PAPER_TRADING_URL!r}. This system is paper-only."
        )
    return normalized


def _bool(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    alpaca_key: str = field(default_factory=lambda: os.getenv("ALPACA_API_KEY_ID", ""))
    alpaca_secret: str = field(default_factory=lambda: os.getenv("ALPACA_API_SECRET_KEY", ""))
    alpaca_base_url: str = field(default_factory=lambda: os.getenv("ALPACA_BASE_URL", PAPER_TRADING_URL))
    alpaca_data_feed: str = field(default_factory=lambda: os.getenv("ALPACA_DATA_FEED", "iex"))

    # Google Gemini API (free tier). Several comma-separated keys rotate on rate limits.
    gemini_keys: list = field(default_factory=lambda: [k for k in os.getenv("GEMINI_API_KEYS", os.getenv("GEMINI_API_KEY", "")).split(",") if k.strip()])
    # "smtp" sends directly; "relay" queues mail for the GitHub Actions relay (hosts that block outbound SMTP).
    mail_transport: str = field(default_factory=lambda: os.getenv("MAIL_TRANSPORT", "smtp").strip().lower())
    relay_token: str = field(default_factory=lambda: os.getenv("RELAY_TOKEN", ""))
    model_decide: str = field(default_factory=lambda: os.getenv("MODEL_DECIDE", "gemini-3.5-flash"))
    model_bulk: str = field(default_factory=lambda: os.getenv("MODEL_BULK", "gemini-3.5-flash"))

    mail_address: str = field(default_factory=lambda: os.getenv("MAIL_ADDRESS", ""))
    mail_password: str = field(default_factory=lambda: os.getenv("MAIL_APP_PASSWORD", ""))
    imap_host: str = field(default_factory=lambda: os.getenv("IMAP_HOST", "imap.gmail.com"))
    smtp_host: str = field(default_factory=lambda: os.getenv("SMTP_HOST", "smtp.gmail.com"))
    smtp_port: int = field(default_factory=lambda: int(os.getenv("SMTP_PORT", "465")))

    # Karthik's address: reports go here, condition changes come from here.
    report_to: str = field(default_factory=lambda: os.getenv("REPORT_TO", "squad_1@pg27.mesaschool.co"))
    # Failure alerts go ONLY to the team's own address, never to report_to.
    team_alert_email: str = field(default_factory=lambda: os.getenv("TEAM_ALERT_EMAIL", ""))

    db_path: str = field(default_factory=lambda: os.getenv("DB_PATH", "./data/anchorline.db"))
    public_base_url: str = field(default_factory=lambda: os.getenv("PUBLIC_BASE_URL", "http://localhost:8000"))
    sec_user_agent: str = field(default_factory=lambda: os.getenv("SEC_USER_AGENT", ""))

    dry_run: bool = field(default_factory=lambda: _bool("DRY_RUN", False))
    enable_scheduler: bool = field(default_factory=lambda: _bool("ENABLE_SCHEDULER", True))

    pilot_start: str = field(default_factory=lambda: os.getenv("PILOT_START", "2026-12-14"))
    pilot_end: str = field(default_factory=lambda: os.getenv("PILOT_END", "2026-12-18"))
    initial_capital: float = field(default_factory=lambda: float(os.getenv("INITIAL_CAPITAL", "100000")))
    infra_cost_usd_per_day: float = field(default_factory=lambda: float(os.getenv("INFRA_COST_USD_PER_DAY", "0.17")))
    family_count: int = 14

    @property
    def alert_to(self) -> str:
        return self.team_alert_email or self.mail_address

    def allowed_recipients(self) -> set[str]:
        """The only two addresses the system may ever email."""
        return {a.lower() for a in (self.report_to, self.alert_to) if a}

    def validate_broker(self) -> None:
        assert_paper_url(self.alpaca_base_url)


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        s = Settings()
        s.validate_broker()  # paper-only guard at startup
        _settings = s
    return _settings


def reset_settings_for_tests() -> None:
    global _settings
    _settings = None
