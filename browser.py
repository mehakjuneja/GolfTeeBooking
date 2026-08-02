"""Playwright browser lifecycle."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from playwright.async_api import async_playwright


@asynccontextmanager
async def playwright_page(config):
    """Yield a ready-to-use Playwright page. Cleans up browser + playwright on exit.

    Uses a persistent context stored in `config.browser_data_dir` so that a
    valid login session is reused across runs (no re-login unless the cookie
    has expired).
    """
    # launch_persistent_context (rather than a throwaway browser) writes
    # cookies/localStorage to this folder, which is exactly what lets a
    # second run skip the login form entirely ("Already logged in").
    os.makedirs(config.browser_data_dir, exist_ok=True)

    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            user_data_dir=config.browser_data_dir,
            headless=config.headless,
            viewport={"width": 1280, "height": 900},
            # A realistic desktop-Chrome UA; the site's SPA behaves
            # differently (or blocks outright) for obvious automation UAs.
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/126.0.0.0 Safari/537.36"
            ),
            # Slight artificial delay between actions when running headed,
            # so the browser is watchable during manual debugging; skipped
            # entirely in headless mode where nothing needs to be seen.
            slow_mo=50 if not config.headless else 0,
        )
        # A persistent context may already have a page open from its saved
        # session; reuse it instead of opening a redundant second tab.
        page = context.pages[0] if context.pages else await context.new_page()
        page.set_default_timeout(15000)
        try:
            yield page
        finally:
            # Runs even if the caller raises, so a crash mid-booking never
            # leaves an orphaned browser process behind.
            await context.close()
