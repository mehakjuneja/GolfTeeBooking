"""Configuration loading: .env values + CLI arguments."""

from __future__ import annotations

import argparse
import os
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Dict, Optional

from dotenv import load_dotenv


BOOKING_ID = "20154"

# Confirmed course IDs from the Monmouth County tenant's #schedule_select dropdown
# (see logs/dom_snapshot.txt). All four courses live under booking_id 20154.
SEED_FACILITIES: Dict[str, Dict[str, str]] = {
    "charleston_north": {
        "name": "Charleston Springs North Course",
        "booking_id": "20154",
        "course_id": "3780",
    },
    "charleston_south": {
        "name": "Charleston Springs South Course",
        "booking_id": "20154",
        "course_id": "3781",
    },
    "howell_park": {
        "name": "Howell Park",
        "booking_id": "20154",
        "course_id": "3783",
    },
    "hominy_hill": {
        "name": "Hominy Hill",
        "booking_id": "20154",
        "course_id": "3782",
    },
}

TARGET_COURSE_NAMES = [entry["name"] for entry in SEED_FACILITIES.values()]


# A single frozen snapshot of "how should this run behave", built once by
# load_config() from .env + CLI args and then passed around read-only to
# every other module (browser, foreup_client, gmail_client). Keeping it in
# one dataclass means no module reaches into os.environ or argparse itself.
@dataclass
class Config:
    foreup_email: str
    foreup_password: str
    gmail_email: str
    gmail_app_password: str
    headless: bool
    target_date: date
    num_players: int
    dry_run: bool
    facility_filter: Optional[str]
    login_only: bool
    logs_dir: str = "logs"
    facility_cache_path: str = "facility_cache.json"
    browser_data_dir: str = "browser_data"


# .env stores booleans as plain strings (e.g. HEADLESS=true); this just
# normalizes the handful of spellings someone might reasonably type.
def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


# Same idea as _env_bool but for integers (e.g. TARGET_DATE_OFFSET=7); an
# unset or blank value falls back to `default` instead of raising.
def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw)


# Defines every CLI flag book_tee_time.py accepts. Kept separate from
# load_config() so the flag definitions (and their --help text) are easy to
# scan in one place, independent of how the values get validated/combined.
def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Automate a Monmouth County golf tee-time booking on foreupsoftware.com.",
    )
    parser.add_argument(
        "--date",
        help="Target booking date in YYYY-MM-DD. Defaults to today + TARGET_DATE_OFFSET days.",
    )
    parser.add_argument(
        "--players",
        type=int,
        help="Number of players. Defaults to NUM_PLAYERS from .env (or 4).",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run browser headless. Required for cron. Overrides HEADLESS in .env.",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Force a visible browser window (overrides HEADLESS=true in .env).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Search all facilities and log the earliest slot, but do NOT book it.",
    )
    parser.add_argument(
        "--facility",
        help="Only check this facility (case-insensitive substring match on course name).",
    )
    parser.add_argument(
        "--login-only",
        action="store_true",
        help="Login, screenshot the post-login page, and exit. For flow verification.",
    )
    return parser


# Builds the Config the rest of the app runs on: reads .env, parses CLI
# args, applies defaults, and validates everything up front so a bad/missing
# value fails fast here with a clear message instead of surfacing later as a
# confusing Playwright timeout deep in foreup_client.
def load_config(argv=None) -> Config:
    load_dotenv()
    args = build_arg_parser().parse_args(argv)

    foreup_email = os.getenv("FOREUP_EMAIL", "").strip()
    foreup_password = os.getenv("FOREUP_PASSWORD", "")
    gmail_email = os.getenv("GMAIL_EMAIL", "").strip()
    gmail_app_password = os.getenv("GMAIL_APP_PASSWORD", "").strip()

    # Fail immediately if .env is incomplete, rather than getting partway
    # through a login or Gmail poll with an empty credential.
    missing = [
        name for name, val in [
            ("FOREUP_EMAIL", foreup_email),
            ("FOREUP_PASSWORD", foreup_password),
            ("GMAIL_EMAIL", gmail_email),
            ("GMAIL_APP_PASSWORD", gmail_app_password),
        ] if not val
    ]
    if missing:
        raise SystemExit(
            f"Missing required env vars: {', '.join(missing)}. "
            "Copy .env.example to .env and fill in values."
        )

    # We only ever want weekend tee times, so the date logic enforces that
    # in both paths: reject an explicit --date that isn't Sat/Sun, or walk
    # the computed default date forward until it lands on one.
    if args.date:
        target_date = date.fromisoformat(args.date)
        if target_date.weekday() not in (5, 6):  # Saturday=5, Sunday=6
            raise SystemExit(
                f"--date {target_date.isoformat()} is a "
                f"{target_date.strftime('%A')}; this tool only books Saturday or Sunday tee times."
            )
    else:
        offset = _env_int("TARGET_DATE_OFFSET", 7)
        target_date = date.today() + timedelta(days=offset)
        while target_date.weekday() not in (5, 6):  # walk forward to next Sat/Sun
            target_date += timedelta(days=1)

    num_players = args.players if args.players is not None else _env_int("NUM_PLAYERS", 4)
    if num_players < 1 or num_players > 4:
        raise SystemExit(f"--players must be between 1 and 4 (got {num_players})")

    # --headless/--headed (CLI) take priority over HEADLESS (.env) so a
    # one-off manual run can always override whatever cron normally uses.
    if args.headless and args.headed:
        raise SystemExit("Cannot pass both --headless and --headed.")
    if args.headless:
        headless = True
    elif args.headed:
        headless = False
    else:
        headless = _env_bool("HEADLESS", False)

    return Config(
        foreup_email=foreup_email,
        foreup_password=foreup_password,
        gmail_email=gmail_email,
        gmail_app_password=gmail_app_password,
        headless=headless,
        target_date=target_date,
        num_players=num_players,
        dry_run=args.dry_run,
        facility_filter=args.facility,
        login_only=args.login_only,
    )
