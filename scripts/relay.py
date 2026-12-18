"""Mail relay, run by GitHub Actions every 5 minutes (.github/workflows/mail-relay.yml).

The live server's host blocks outbound SMTP, so the server queues finished emails. This script fetches them over
HTTPS (shared RELAY_TOKEN), sends each through the system mailbox with SMTP, and acknowledges it. Standard library
only. Recipients are re-checked here: only the pilot report address and the system's own address.
"""
from __future__ import annotations

import email
import json
import os
import smtplib
import ssl
import sys
import urllib.request

BASE = os.environ["RELAY_URL"].rstrip("/")
TOKEN = os.environ["RELAY_TOKEN"]
USER = os.environ["MAIL_ADDRESS"]
PASSWORD = os.environ["MAIL_APP_PASSWORD"]
ALLOWED = {"squad_1@pg27.mesaschool.co", USER.lower()}


def call(path: str, payload: dict | None = None) -> dict:
    req = urllib.request.Request(BASE + path, headers={"x-relay-token": TOKEN, "Content-Type": "application/json"},
                                 data=json.dumps(payload).encode() if payload is not None else None,
                                 method="POST" if payload is not None else "GET")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())


def main() -> int:
    msgs = call("/api/relay/outbox").get("messages", [])
    print(f"{len(msgs)} queued message(s)")
    if not msgs:
        return 0
    failures = 0
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=60) as smtp:
        smtp.login(USER, PASSWORD)
        for m in msgs:
            to = (m["to_addr"] or "").strip().lower()
            if to not in ALLOWED:
                call(f"/api/relay/ack/{m['id']}", {"ok": False, "error": "recipient not allowed by relay"})
                print(f"#{m['id']}: refused recipient")
                continue
            try:
                smtp.send_message(email.message_from_string(m["raw"]), from_addr=USER, to_addrs=[to])
                call(f"/api/relay/ack/{m['id']}", {"ok": True})
                print(f"#{m['id']}: sent")
            except Exception as e:  # keep going; the server retries it next run
                failures += 1
                call(f"/api/relay/ack/{m['id']}", {"ok": False, "error": str(e)[:200]})
                print(f"#{m['id']}: failed: {e}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
