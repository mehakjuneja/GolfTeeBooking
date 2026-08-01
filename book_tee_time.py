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


async def _run(config: Config) -> int:
    async with playwright_page(config) as page:
        client = ForeUpClient(page, config)

        try:
            await client.login()
        except LoginFailed as e:
            logging.error("Login failed: %s", e)
            await _screenshot(page, config.logs_dir, "login_failed")
            return 1

        if config.login_only:
            await _screenshot(page, config.logs_dir, "login_ok")
            dom_path = os.path.join(config.logs_dir, "dom_snapshot.txt")
            await client.dump_dom_snapshot(dom_path)
            logging.info("--login-only: post-login screenshot + DOM snapshot saved. Exiting.")
            return 0

        facilities = await client.discover_facilities()
        logging.info(
            "Checking %d facilities for %d-player slot on %s",
            len(facilities), config.num_players, config.target_date.isoformat(),
        )

        try:
            earliest = await client.find_earliest(facilities)
        except NoSlotsAvailable as e:
            logging.warning("%s", e)
            return 0

        if config.dry_run:
            logging.info(
                "[DRY RUN] Would book: %s at %s (%s)",
                earliest.facility.name, earliest.time_text, earliest.holes or "",
            )
            return 0

        book_started_at = time.time()
        try:
            await client.book(earliest)
        except NoSlotsAvailable as e:
            logging.error("Slot vanished before we could click it: %s", e)
            return 1

        try:
            code = fetch_booking_code(
                config.gmail_email,
                config.gmail_app_password,
                since_epoch=book_started_at - 60,  # small overlap for clock skew
                timeout=120,
                poll_interval=8,
            )
        except GmailAuthError as e:
            logging.error("%s", e)
            await _screenshot(page, config.logs_dir, "gmail_auth_error")
            return 1
        except BookingCodeNotFound as e:
            logging.error("%s", e)
            await _screenshot(page, config.logs_dir, "no_code_email")
            return 1

        logging.info("Retrieved booking code: %s", code)
        await client.enter_booking_code(code)
        await client.finalize_booking()

        await _screenshot(page, config.logs_dir, "booked")
        logging.info(
            "Booked: %s on %s at %s (%d players).",
            earliest.facility.name, config.target_date.isoformat(),
            earliest.time_text, config.num_players,
        )
        return 0


async def _screenshot(page, logs_dir: str, tag: str) -> None:
    try:
        path = os.path.join(logs_dir, f"{tag}_{int(time.time())}.png")
        await page.screenshot(path=path, full_page=True)
        logging.info("Screenshot: %s", path)
    except Exception as e:
        logging.warning("Could not save screenshot (%s): %s", tag, e)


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
