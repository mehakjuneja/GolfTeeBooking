"""End-to-end golf tee-time booking orchestrator.

Usage:
    python book_tee_time.py --dry-run                  # find earliest, don't book
    python book_tee_time.py                            # book today+7, 4 players
    python book_tee_time.py --date 2026-08-05
    python book_tee_time.py --headless                 # for cron
    python book_tee_time.py --login-only               # smoke-test login only
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler

from browser import playwright_page
from config import Config, load_config
from foreup_client import ForeUpClient, LoginFailed, NoSlotsAvailable
from gmail_client import (
    BookingCodeNotFound,
    GmailAuthError,
    fetch_booking_code,
)


# Sets up two log destinations: the terminal (so `--headed` runs show live
# progress) and a rotating file (so a `--headless` cron run still leaves a
# record you can check after the fact, capped at 5MB total across 5 files).
def setup_logging(logs_dir: str) -> None:
    os.makedirs(logs_dir, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    root.addHandler(stream)

    file_handler = RotatingFileHandler(
        os.path.join(logs_dir, "booking.log"),
        maxBytes=1_000_000,
        backupCount=5,
    )
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)


# The main orchestration function: log in, find the earliest matching slot
# across all 4 courses, and (unless --dry-run) book it end to end, including
# waiting for the emailed booking code. Returns a process exit code (0 = ok).
async def _run(config: Config) -> int:
    # playwright_page() owns the browser lifecycle -- it opens a persistent,
    # already-logged-in Chrome profile and guarantees it gets closed on exit,
    # even if something below raises.
    async with playwright_page(config) as page:
        client = ForeUpClient(page, config)

        try:
            await client.login()
        except LoginFailed as e:
            # Site UI likely changed -- a screenshot is the fastest way to
            # see what the login form actually looked like when it broke.
            logging.error("Login failed: %s", e)
            await _screenshot(page, config.logs_dir, "login_failed")
            return 1

        if config.login_only:
            # --login-only is a smoke test: prove we can authenticate and
            # capture what the booking widget's markup looks like right now,
            # without touching real availability or booking anything.
            await _screenshot(page, config.logs_dir, "login_ok")
            dom_path = os.path.join(config.logs_dir, "dom_snapshot.txt")
            await client.dump_dom_snapshot(dom_path)
            logging.info("--login-only: post-login screenshot + DOM snapshot saved. Exiting.")
            return 0

        # Charleston Springs North/South, Howell Park, Hominy Hill -- the 4
        # courses we're willing to book at (see config.SEED_FACILITIES).
        facilities = await client.discover_facilities()
        logging.info(
            "Checking %d facilities for %d-player slot on %s",
            len(facilities), config.num_players, config.target_date.isoformat(),
        )

        try:
            # Searches every facility in turn and returns the single
            # earliest-in-the-day slot across all of them combined.
            earliest = await client.find_earliest(facilities)
        except NoSlotsAvailable as e:
            logging.warning("%s", e)
            return 0

        if config.dry_run:
            # --dry-run stops here on purpose: report what *would* be
            # booked without ever clicking a real tee time.
            logging.info(
                "[DRY RUN] Would book: %s at %s (%s)",
                earliest.facility.name, earliest.time_text, earliest.holes or "",
            )
            return 0

        # Recorded before clicking so the Gmail search below can start
        # looking slightly *before* this moment (see the -60s overlap),
        # which protects against small clock drift between this machine
        # and Gmail's mail servers.
        book_started_at = time.time()
        try:
            # Clicks the chosen tile. This is the action that actually
            # starts the site's 5-minute hold and triggers the booking-code
            # email -- nothing before this point touches a real reservation.
            await client.book(earliest)
        except NoSlotsAvailable as e:
            # Someone else grabbed it between search and click.
            logging.error("Slot vanished before we could click it: %s", e)
            return 1

        try:
            # Polls Gmail via IMAP for the "Your Booking Code" email the
            # site just sent, and pulls the 6-digit code out of the body.
            # since_epoch scopes the search to only emails sent for *this*
            # attempt, so it can't accidentally grab a stale code from an
            # earlier hold or a real reservation-confirmation email.
            code = fetch_booking_code(
                config.gmail_email,
                config.gmail_app_password,
                since_epoch=book_started_at - 60,  # small overlap for clock skew
                timeout=120,
                poll_interval=8,
            )
        except GmailAuthError as e:
            # Bad app password or IMAP disabled -- not a site problem.
            logging.error("%s", e)
            await _screenshot(page, config.logs_dir, "gmail_auth_error")
            return 1
        except BookingCodeNotFound as e:
            # Email never arrived (or arrived after our timeout) -- the
            # 5-minute hold will simply expire on its own; nothing to undo.
            logging.error("%s", e)
            await _screenshot(page, config.logs_dir, "no_code_email")
            return 1

        logging.info("Retrieved booking code: %s", code)
        # Types the code into the modal, then clicks the modal's single
        # "Book Time" button, which submits the code and the reservation
        # together (there's no separate "submit code" step on this site).
        await client.enter_booking_code(code)
        await client.finalize_booking()

        await _screenshot(page, config.logs_dir, "booked")
        logging.info(
            "Booked: %s on %s at %s (%d players).",
            earliest.facility.name, config.target_date.isoformat(),
            earliest.time_text, config.num_players,
        )
        return 0


# Best-effort screenshot for debugging -- failures here (e.g. page already
# closed) are logged but never allowed to crash the run, since a screenshot
# is a nice-to-have, not something the booking flow depends on.
async def _screenshot(page, logs_dir: str, tag: str) -> None:
    try:
        path = os.path.join(logs_dir, f"{tag}_{int(time.time())}.png")
        await page.screenshot(path=path, full_page=True)
        logging.info("Screenshot: %s", path)
    except Exception as e:
        logging.warning("Could not save screenshot (%s): %s", tag, e)


# Entry point: load config/CLI args, wire up logging, then run the async
# flow. Converts a Ctrl-C into a distinct exit code (130, the shell
# convention for SIGINT) and logs a full traceback for any other crash
# instead of letting Python dump a raw stack trace with no timestamp.
def main() -> int:
    config = load_config()
    setup_logging(config.logs_dir)
    try:
        return asyncio.run(_run(config))
    except KeyboardInterrupt:
        logging.warning("Interrupted by user.")
        return 130
    except Exception as e:
        logging.exception("Unhandled exception: %s", e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
