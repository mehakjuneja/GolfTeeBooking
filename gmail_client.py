"""Poll Gmail for the foreUP booking-code email via IMAP over SSL.

Requires a Gmail App Password (16 chars, no spaces) generated at
https://myaccount.google.com/apppasswords. Regular passwords are rejected
by Google. IMAP must be enabled in Gmail settings.
"""

from __future__ import annotations

import email
import imaplib
import logging
import re
import time
from email.message import Message
from typing import Optional


IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993

# Ordered from most specific to most permissive. First match wins.
# The real foreUP email reads "Your booking code is: 247233" -- "is:" contains
# word characters, so patterns must tolerate that instead of just [^\w]*.
# Capture groups are digits-only: with IGNORECASE, [A-Z0-9] also matches
# lowercase words like the "...booking code is here." lead-in sentence that
# precedes the real code in the email body, producing false matches.
CODE_PATTERNS = [
    re.compile(r"booking\s+code\s+is:?\s*(\d{4,10})", re.IGNORECASE),
    re.compile(r"confirmation\s+code\s+is:?\s*(\d{4,10})", re.IGNORECASE),
    re.compile(r"verification\s+code\s+is:?\s*(\d{4,10})", re.IGNORECASE),
    re.compile(r"booking\s+code[^\w]*(\d{4,10})", re.IGNORECASE),
    re.compile(r"code[^\w]*(\d{4,8})", re.IGNORECASE),
    re.compile(r"\b(\d{6})\b"),
]

log = logging.getLogger(__name__)


class GmailAuthError(RuntimeError):
    pass


class BookingCodeNotFound(RuntimeError):
    pass


def _decode_body(msg: Message) -> str:
    """Extract text content from an email, preferring text/plain over text/html."""
    plain, html = "", ""
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype not in ("text/plain", "text/html"):
                continue
            try:
                payload = part.get_payload(decode=True) or b""
                charset = part.get_content_charset() or "utf-8"
                text = payload.decode(charset, errors="ignore")
            except Exception:
                continue
            if ctype == "text/plain" and not plain:
                plain = text
            elif ctype == "text/html" and not html:
                html = text
    else:
        ctype = msg.get_content_type()
        payload = msg.get_payload(decode=True) or b""
        charset = msg.get_content_charset() or "utf-8"
        text = payload.decode(charset, errors="ignore")
        if ctype == "text/html":
            html = text
        else:
            plain = text

    body = plain or html
    if body and not plain:
        # Strip HTML tags roughly so regex patterns can hit the text.
        body = re.sub(r"<[^>]+>", " ", body)
        body = re.sub(r"\s+", " ", body)
    return body


def _extract_code(msg: Message) -> Optional[str]:
    body = _decode_body(msg)
    subject = msg.get("Subject", "")
    haystack = f"{subject}\n{body}"
    for pattern in CODE_PATTERNS:
        m = pattern.search(haystack)
        if m:
            return m.group(1)
    return None


def _connect(email_addr: str, app_password: str) -> imaplib.IMAP4_SSL:
    try:
        mail = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
        mail.login(email_addr, app_password)
    except imaplib.IMAP4.error as e:
        raise GmailAuthError(
            f"Gmail IMAP login failed: {e}. Check that GMAIL_APP_PASSWORD is a "
            "16-char App Password (not your regular password) and that IMAP is "
            "enabled under Gmail settings."
        )
    return mail


def fetch_booking_code(
    email_addr: str,
    app_password: str,
    since_epoch: float,
    timeout: int = 120,
    poll_interval: int = 8,
) -> str:
    """Poll INBOX until a foreUP email newer than `since_epoch` appears; return its code.

    Raises BookingCodeNotFound on timeout, GmailAuthError on auth failure.
    """
    deadline = time.time() + timeout
    since_str = time.strftime("%d-%b-%Y", time.gmtime(since_epoch))
    log.info("Polling Gmail for booking code (up to %ds)...", timeout)

    while time.time() < deadline:
        try:
            mail = _connect(email_addr, app_password)
            try:
                mail.select("INBOX")
                # Broad search then filter by date locally -- IMAP SINCE has day
                # granularity so we can't rely on it for a per-run boundary.
                # SUBJECT filter excludes unrelated foreUP mail (e.g. the
                # "Reservation Details" confirmation sent after a real booking).
                status, data = mail.search(
                    None, f'(FROM "foreupsoftware.com" SUBJECT "Booking Code" SINCE {since_str})'
                )
                if status == "OK" and data and data[0]:
                    for eid in reversed(data[0].split()):
                        status, msg_data = mail.fetch(eid, "(RFC822)")
                        if status != "OK" or not msg_data or not msg_data[0]:
                            continue
                        msg = email.message_from_bytes(msg_data[0][1])
                        msg_date = email.utils.parsedate_to_datetime(msg["Date"])
                        if msg_date.timestamp() < since_epoch:
                            continue
                        code = _extract_code(msg)
                        if code:
                            log.info("Booking code extracted from email dated %s", msg_date.isoformat())
                            return code
            finally:
                try:
                    mail.logout()
                except Exception:
                    pass
        except GmailAuthError:
            raise
        except Exception as e:
            log.warning("Transient Gmail error, will retry: %s", e)

        time.sleep(poll_interval)

    raise BookingCodeNotFound(
        f"No foreUP booking-code email found within {timeout}s. "
        "Check the inbox manually and adjust the regex if the format changed."
    )
