import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("ALPACA_BASE_URL", "https://paper-api.alpaca.markets")
os.environ["DB_PATH"] = ":memory:"
os.environ["ENABLE_SCHEDULER"] = "0"
os.environ["REPORT_TO"] = "squad_1@pg27.mesaschool.co"
os.environ["MAIL_ADDRESS"] = "anchorline.bot@example.com"
os.environ["TEAM_ALERT_EMAIL"] = "anchorline.bot@example.com"


@pytest.fixture(autouse=True)
def fresh_db():
    from anchorline import db, settings
    settings.reset_settings_for_tests()
    db.reset_for_tests(":memory:")
    from anchorline.config.rules import ensure_default_rules
    from anchorline.ingest.base import ensure_sources
    ensure_default_rules()
    ensure_sources()
    yield
