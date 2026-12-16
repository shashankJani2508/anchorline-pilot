"""IMAP inbox reader (polled every 10 minutes, all day)."""
from __future__ import annotations

import email
import imaplib
import re
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime

from .. import db
from ..settings import get_settings
from ..util import log, retry


def _decode(h: str | None) -> str:
    if not h:
        return ""
    try:
        return str(make_header(decode_header(h)))
    except Exception:
        return h


def _body(msg: email.message.Message) -> str:
    text, html = "", ""
    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        if part.get_content_maintype() == "multipart" or part.get("Content-Disposition", "").startswith("attachment"):
            continue
        try:
            payload = part.get_payload(decode=True) or b""
            content = payload.decode(part.get_content_charset() or "utf-8", "replace")
        except Exception:
            continue
        if part.get_content_type() == "text/plain" and not text:
            text = content
        elif part.get_content_type() == "text/html" and not html:
            html = content
    if not text and html:
        text = re.sub(r"<br\s*/?>|</p>", "\n", html, flags=re.I)
        text = re.sub(r"<[^>]+>", " ", text)
    return strip_quoted(text)


def strip_quoted(text: str) -> str:
    """Keep only the new part of a reply (drop quoted history)."""
    out = []
    for line in text.splitlines():
        if re.match(r"^\s*On .+wrote:\s*$", line) or line.strip().startswith("-----Original Message"):
            break
        if line.lstrip().startswith(">"):
            continue
        out.append(line)
    return "\n".join(out).strip()[:8000]


def parse(raw: bytes) -> dict:
    msg = email.message_from_bytes(raw)
    _, addr = parseaddr(msg.get("From", ""))
    try:
        received = parsedate_to_datetime(msg.get("Date")).astimezone(timezone.utc).isoformat()
    except Exception:
        received = db.iso()
    return {
        "message_id": (msg.get("Message-ID") or "").strip() or f"<no-id-{hash(raw)}>",
        "from_addr": addr.lower(),
        "to_addr": msg.get("To", ""),
        "subject": _decode(msg.get("Subject")),
        "received_at": received,
        "auth_results": " ".join(msg.get_all("Authentication-Results") or []).lower(),
        "body": _body(msg),
    }


def fetch_new() -> list[dict]:
    s = get_settings()
    if not s.mail_address or not s.mail_password:
        log.info("mailbox not configured; skipping poll")
        return []

    def go():
        m = imaplib.IMAP4_SSL(s.imap_host, 993, timeout=30)
        try:
            m.login(s.mail_address, s.mail_password)
            out = []
            # Karthik's mail must never be missed, so the Spam folder is read too (same allowlist rules apply).
            for folder in ("INBOX", '"[Gmail]/Spam"'):
                typ, _ = m.select(folder, readonly=True)
                if typ != "OK":
                    continue
                since = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%d-%b-%Y")
                # Privacy: only messages FROM the pilot address are ever downloaded, so the owner's other mail
                # in this mailbox is never read, stored or shown.
                typ, data = m.uid("search", None, f'(SINCE {since} FROM "{s.report_to}")')
                uids = data[0].split() if data and data[0] else []
                prefix = "" if folder == "INBOX" else "spam_"
                for uid in uids[-200:]:
                    ukey = prefix + uid.decode()
                    if db.kv_get(f"imap_uid_{ukey}"):
                        continue
                    typ, msgdata = m.uid("fetch", uid, "(BODY.PEEK[])")
                    if typ != "OK" or not msgdata or not msgdata[0]:
                        continue
                    parsed = parse(msgdata[0][1])
                    parsed["uid"] = ukey
                    parsed["folder"] = folder.strip('"')
                    out.append(parsed)
            return out
        finally:
            try:
                m.logout()
            except Exception:
                pass

    return retry(go, attempts=3, base=2.0, what="imap poll")


def mark_done(uid: str) -> None:
    db.kv_set(f"imap_uid_{uid}", "1")
