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


# Pulls plain, readable text out of an email regardless of how it's
# structured (single-part vs. multipart, plain-text vs. HTML). foreUP's
# emails are single-part HTML, so this always ends up in the "else" branch
# below, which is why that branch specifically checks the content type
# instead of assuming non-multipart automatically means plain text.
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


# Tries each CODE_PATTERNS regex in order (most specific first) against the
# subject + body combined, and returns the first digit-string it captures.
# Returns None rather than raising, so the caller can just skip this email
# and keep looking at older/newer ones instead of the whole poll blowing up.
def _extract_code(msg: Message) -> Optional[str]:
    body = _decode_body(msg)
    subject = msg.get("Subject", "")
    haystack = f"{subject}\n{body}"
    for pattern in CODE_PATTERNS:
        m = pattern.search(haystack)
        if m:
            return m.group(1)
    return None


# Opens one IMAP connection for a single search attempt (fetch_booking_code
# calls this fresh on every poll, rather than holding one connection open,
# since a long-lived idle IMAP connection can silently drop).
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


# Polls the inbox every `poll_interval` seconds, up to `timeout` seconds
# total, looking for the one email that matters: the "Booking Code" email
# sent right after we click a tee time. Returns the extracted code as soon
# as it finds a match; raises BookingCodeNotFound if the deadline passes.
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
                #
                # FROM must be "foreupsoftware.com", not just "foreup": Gmail's
                # IMAP search matches whole indexed tokens, not raw substrings,
                # so a search for "foreup" against sender
                # no-reply@foreupsoftware.com returns zero results even though
                # "foreup" is textually a substring of it. This was the actual
                # cause of every early "no code email found" failure -- the
                # emails were arriving fine, the search just couldn't see them.
                status, data = mail.search(
                    None, f'(FROM "foreupsoftware.com" SUBJECT "Booking Code" SINCE {since_str})'
                )
                if status == "OK" and data and data[0]:
                    # Newest first: if an earlier attempt this run also sent a
                    # code email, we want the most recent one, not a stale code
                    # from a hold that's already expired.
                    for eid in reversed(data[0].split()):
                        status, msg_data = mail.fetch(eid, "(RFC822)")
                        if status != "OK" or not msg_data or not msg_data[0]:
                            continue
                        msg = email.message_from_bytes(msg_data[0][1])
                        msg_date = email.utils.parsedate_to_datetime(msg["Date"])
                        if msg_date.timestamp() < since_epoch:
                            # IMAP's SINCE is day-granularity, so this catches
                            # same-day emails that are still too old (e.g. from
                            # an earlier run today).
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
            # Not worth retrying -- the password is wrong or IMAP is off,
            # and that won't fix itself between polls.
            raise
        except Exception as e:
            # Network blip, etc. -- log and let the loop try again rather
            # than failing the whole booking attempt over one bad request.
            log.warning("Transient Gmail error, will retry: %s", e)

        time.sleep(poll_interval)

    raise BookingCodeNotFound(
        f"No foreUP booking-code email found within {timeout}s. "
        "Check the inbox manually and adjust the regex if the format changed."
    )
