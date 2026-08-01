# Golf Tee Time Booking Automation

Automates booking a Monmouth County tee time on foreupsoftware.com. Checks all
4 courses (Charleston Springs North, Charleston Springs South, Howell Park,
Hominy Hill), picks the earliest 4-player slot, fetches the confirmation code
from Gmail, and completes the booking.

## Prerequisites

- **Python 3.9+ required.** Your current system Python is 3.7, which is EOL and
  won't run Playwright. Install a newer one:
  ```bash
  brew install python@3.11
  # then use python3.11 in the setup below
  ```
- Gmail account with 2-Step Verification enabled and an
  [App Password](https://myaccount.google.com/apppasswords) generated. Regular
  Gmail passwords do **not** work with IMAP.
- IMAP enabled: Gmail → Settings → Forwarding and POP/IMAP → Enable IMAP.

## Setup

```bash
cd /Users/mehakjuneja/Documents/DeepakJ/GolfTeeBooking
python3.11 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
playwright install chromium

cp .env.example .env
# edit .env and fill in real credentials
```

## Running

```bash
# Show what would be booked without actually booking (safe to run repeatedly)
python book_tee_time.py --dry-run

# Book earliest slot for today + 7 days, 4 players
python book_tee_time.py

# Book a specific date
python book_tee_time.py --date 2026-08-05

# Verify login only (writes a screenshot to logs/)
python book_tee_time.py --login-only

# Restrict to a single facility
python book_tee_time.py --facility "Howell"

# Headless (required for cron)
python book_tee_time.py --headless
```

## How It Works

1. **Login** — reuses a persisted browser profile in `browser_data/`, so
   after the first successful login you shouldn't need to re-authenticate.
2. **Facility discovery** — reads the course selector on the site, matches
   course names to IDs, caches the mapping in `facility_cache.json`.
3. **Slot search** — for each of the 4 target courses: navigates to the
   date, sets 4 players, reads the available tee times.
4. **Book earliest** — clicks the earliest slot across all facilities.
5. **Fetch code** — polls Gmail IMAP for the confirmation email (up to 2
   minutes) and extracts the numeric booking code.
6. **Confirm** — enters the code and clicks "Book Time" to finalize.

If Monmouth County's foreUP config doesn't require a booking code, step 5 is
skipped and step 6 runs directly.

## Files

| File | Purpose |
|---|---|
| `book_tee_time.py` | Main entry point / CLI |
| `config.py` | Loads `.env` and CLI args |
| `browser.py` | Playwright browser lifecycle |
| `foreup_client.py` | Site interaction (login, search, book) |
| `gmail_client.py` | IMAP polling for the booking code |
| `.env` | Credentials (git-ignored) |
| `logs/booking.log` | Rotating log |
| `logs/*.png` | Screenshots on errors and on successful booking |
| `browser_data/` | Persistent browser profile (git-ignored) |
| `facility_cache.json` | Discovered course IDs (git-ignored) |

## Cron (once flow is proven)

```
0 20 * * * cd /Users/mehakjuneja/Documents/DeepakJ/GolfTeeBooking && ./venv/bin/python book_tee_time.py --headless >> logs/cron.log 2>&1
```

macOS cron notes:
- The process running cron needs **Full Disk Access** in System Settings →
  Privacy & Security → Full Disk Access.
- Always use absolute paths — cron has a minimal `PATH`.
- Log rotation is handled by `RotatingFileHandler` (5 × 1MB backups).

## Troubleshooting

- **"Login form never appeared"** — the site UI may have changed. Run
  `--login-only` with `--headed` and watch the browser to see where it gets
  stuck. Adjust the selectors in `foreup_client.py`.
- **"Gmail IMAP login failed"** — the `GMAIL_APP_PASSWORD` must be a 16-char
  App Password, not your normal Gmail password. IMAP must be enabled.
- **"No foreUP booking-code email found within 120s"** — either the email
  hasn't landed (check the inbox manually) or the regex in
  `gmail_client.CODE_PATTERNS` doesn't match this format. Save the real
  email body and tune the pattern.
- **"No tee times available"** — Monmouth County typically opens bookings 7
  days out at a specific time. Try `--date` values within the booking
  window.
- **Falling back to seed ID warnings** — happens when the course selector
  didn't include a target name. Delete `facility_cache.json` and rerun to
  force re-discovery.

## Files worth deleting to start fresh

- `browser_data/` — clears the saved login session
- `facility_cache.json` — forces re-discovery of course IDs
- `logs/` — old logs and screenshots
