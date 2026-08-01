"""foreupsoftware.com booking flow (Playwright).

The site is a hash-routed SPA -- always wait for specific selectors, never
raw sleeps. Selectors have layered fallbacks because the exact markup varies
between foreUP tenants.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, asdict
from datetime import date, datetime, time as dtime
from typing import Dict, List, Optional

from playwright.async_api import Page, TimeoutError as PWTimeoutError

from config import Config, SEED_FACILITIES, TARGET_COURSE_NAMES


BASE_URL = "https://foreupsoftware.com/index.php/booking/{booking_id}/{course_id}#/teetimes"

log = logging.getLogger(__name__)


class NoSlotsAvailable(RuntimeError):
    pass


class LoginFailed(RuntimeError):
    pass


@dataclass
class Facility:
    key: str
    name: str
    booking_id: str
    course_id: str

    def url(self) -> str:
        return BASE_URL.format(booking_id=self.booking_id, course_id=self.course_id)


@dataclass
class Slot:
    facility: Facility
    time_text: str          # e.g. "7:36am"
    time_of_day: dtime
    slot_index: int         # index within the tile list on that facility page
    holes: str = ""
    players_remaining: int = 0
    side: str = ""          # "Front" or "Back"

    def when_on(self, d: date) -> datetime:
        return datetime.combine(d, self.time_of_day)


class ForeUpClient:
    def __init__(self, page: Page, config: Config):
        self.page = page
        self.config = config

    # ---------- Login ----------

    async def is_logged_in(self) -> bool:
        # Look for a "logout" link or a user badge -- either indicates a session.
        for sel in [
            "a:has-text('Logout')",
            "a:has-text('Log out')",
            "a:has-text('Sign Out')",
            "a:has-text('My Account')",
            ".user-menu",
            ".account-nav",
        ]:
            if await self.page.locator(sel).count() > 0:
                return True
        return False

    async def login(self) -> None:
        seed = "20154"
        await self.page.goto(BASE_URL.format(booking_id=seed, course_id="3780"))
        await self._wait_for_spa()

        if await self.is_logged_in():
            log.info("Already logged in (reusing persisted session).")
            await self._select_booking_class()
            return

        log.info("Logging in as %s", self.config.foreup_email)

        # Monmouth tenant lands on a booking-class picker. Clicking "Golf
        # Passholder" either (a) shows the login form for members, or (b) if
        # a session cookie is still valid, drops us straight onto the booking
        # page already authenticated.
        await self._select_booking_class()
        await self.page.wait_for_timeout(1000)

        if await self.is_logged_in():
            log.info("Logged in via persisted session cookie.")
            return

        # If the login form isn't visible yet, click the top-nav Log In link.
        if not await self._is_login_form_visible(timeout_ms=2000):
            await self._open_login_form()

        await self._submit_login_form()

        # Some tenants show the booking-class picker again after login.
        await self._select_booking_class()

    async def _debug_screenshot(self, tag: str) -> None:
        try:
            import os, time as _t
            os.makedirs(self.config.logs_dir, exist_ok=True)
            path = os.path.join(self.config.logs_dir, f"debug_{tag}_{int(_t.time())}.png")
            await self.page.screenshot(path=path, full_page=True)
            log.info("Debug screenshot: %s", path)
        except Exception as e:
            log.debug("Could not save debug screenshot %s: %s", tag, e)

    async def dump_dom_snapshot(self, path: str) -> None:
        """Write outerHTML of key booking controls to `path` for selector-tuning."""
        snippets: Dict[str, str] = {}
        selectors = {
            "facility_select": "select",
            "date_input": "input[type='text'][placeholder*='date' i], input[name*='date' i]",
            "datepicker": ".datepicker",
            "players_container": "text=Players >> xpath=..",
            "time_of_day_container": "text=Time of Day >> xpath=..",
            "holes_container": "text=Holes >> xpath=..",
            "times_area": "#times, .times, .tee-times-list",
            "first_time_tile": "#times > *, .times > *, .time-tile, .tee-times-list > *",
            "nav": "nav, header",
        }
        for name, sel in selectors.items():
            try:
                loc = self.page.locator(sel).first
                if await loc.count() == 0:
                    snippets[name] = "(not found)"
                    continue
                html = await loc.evaluate("el => el.outerHTML")
                snippets[name] = html[:4000]  # cap each
            except Exception as e:
                snippets[name] = f"(error: {e})"

        # Also dump all <select> options so we can see the facility list.
        try:
            options = await self.page.locator("select option").all()
            opts = []
            for opt in options[:40]:
                text = (await opt.inner_text()).strip()
                value = (await opt.get_attribute("value") or "").strip()
                opts.append(f"  value={value!r}  text={text!r}")
            snippets["all_select_options"] = "\n".join(opts) if opts else "(none)"
        except Exception as e:
            snippets["all_select_options"] = f"(error: {e})"

        with open(path, "w") as fh:
            for name, html in snippets.items():
                fh.write(f"\n===== {name} =====\n{html}\n")
        log.info("DOM snapshot written to %s", path)

    async def _is_login_form_visible(self, timeout_ms: int = 1500) -> bool:
        loc = self.page.locator(
            "#login_email, input[type='email'], input[name='email']"
        ).first
        try:
            await loc.wait_for(state="visible", timeout=timeout_ms)
            return True
        except PWTimeoutError:
            return False

    async def _open_login_form(self) -> None:
        """Click the Log In link/button in the top nav and wait for the form."""
        login_button_candidates = [
            "a.login",
            "nav a:has-text('Log In')",
            "a:has-text('Log In')",
            "a:has-text('Login')",
            "button:has-text('Log In')",
            "button:has-text('Login')",
        ]
        for sel in login_button_candidates:
            loc = self.page.locator(sel).first
            if await loc.count() > 0:
                try:
                    await loc.click(timeout=3000)
                    break
                except PWTimeoutError:
                    continue

        email_input = self.page.locator(
            "#login_email, input[type='email'], input[name='email']"
        ).first
        try:
            await email_input.wait_for(state="visible", timeout=10000)
        except PWTimeoutError:
            raise LoginFailed(
                "Login form never appeared -- check the site UI for changes. "
                "See logs/login_failed_*.png for the browser state."
            )

    async def _submit_login_form(self) -> None:
        email_input = self.page.locator(
            "#login_email, input[type='email'], input[name='email']"
        ).first
        password_input = self.page.locator(
            "#login_password, input[type='password'], input[name='password']"
        ).first
        await email_input.fill(self.config.foreup_email)
        await password_input.fill(self.config.foreup_password)

        submit_candidates = [
            "button[type='submit']:has-text('Log')",
            "button.login",
            "input[type='submit']",
            "button:has-text('Log In')",
            "button:has-text('Login')",
        ]
        submitted = False
        for sel in submit_candidates:
            loc = self.page.locator(sel).first
            if await loc.count() > 0:
                try:
                    await loc.click(timeout=3000)
                    submitted = True
                    break
                except PWTimeoutError:
                    continue
        if not submitted:
            await password_input.press("Enter")

        try:
            await self.page.wait_for_function(
                """() => {
                    const txt = document.body.innerText;
                    return /log ?out|sign ?out/i.test(txt) || document.querySelector('.user-menu, .account-nav');
                }""",
                timeout=15000,
            )
        except PWTimeoutError:
            raise LoginFailed("Login did not complete -- credentials may be wrong or UI changed.")
        log.info("Logged in successfully.")

    async def _select_booking_class(self) -> bool:
        """Click 'Golf Passholder' if the booking-class landing screen is showing.

        Returns True if a class was selected. Safe to call when no such screen
        is present (just returns False).
        """
        candidates = [
            "button:has-text('Golf Passholder')",
            "a:has-text('Golf Passholder')",
            "button:has-text('Passholder')",
            "button:has-text('Annual Member')",
            "button:has-text('Member')",
        ]
        for sel in candidates:
            loc = self.page.locator(sel).first
            if await loc.count() == 0:
                continue
            try:
                if not await loc.is_visible():
                    continue
                log.info("Selecting booking class via %s", sel)
                await loc.click(timeout=3000)
                await self.page.wait_for_timeout(800)
                return True
            except PWTimeoutError:
                continue
        return False

    # ---------- Facility discovery ----------

    async def discover_facilities(self) -> List[Facility]:
        """Return the 4 target facilities as Facility objects.

        Course IDs are confirmed from the live #schedule_select dropdown
        (see logs/dom_snapshot.txt) and stored in config.SEED_FACILITIES.
        We cache them for reference but the seed values are the source of truth.
        """
        facilities = [
            Facility(key=key, name=entry["name"],
                     booking_id=entry["booking_id"], course_id=entry["course_id"])
            for key, entry in SEED_FACILITIES.items()
        ]
        self._save_facility_cache(facilities)
        return self._filter_facilities(facilities)

    def _filter_facilities(self, facilities: List[Facility]) -> List[Facility]:
        if not self.config.facility_filter:
            return facilities
        needle = self.config.facility_filter.lower()
        filtered = [f for f in facilities if needle in f.name.lower()]
        if not filtered:
            log.warning("--facility %r matched no known courses; using all.", self.config.facility_filter)
            return facilities
        return filtered

    def _load_facility_cache(self) -> List[Facility]:
        if not os.path.exists(self.config.facility_cache_path):
            return []
        try:
            with open(self.config.facility_cache_path) as fh:
                raw = json.load(fh)
            return [Facility(**item) for item in raw]
        except Exception as e:
            log.warning("Could not read facility cache (%s); will rediscover.", e)
            return []

    def _save_facility_cache(self, facilities: List[Facility]) -> None:
        with open(self.config.facility_cache_path, "w") as fh:
            json.dump([asdict(f) for f in facilities], fh, indent=2)

    # ---------- Per-facility slot enumeration ----------

    async def gather_slots_for_facility(self, facility: Facility) -> List[Slot]:
        log.info("Checking %s...", facility.name)
        await self.page.goto(facility.url())
        await self._wait_for_spa()
        # Direct navigation to a course URL drops back to the booking-class
        # picker (Golf Passholder / Resident / Non Passholder), same as login.
        await self._select_booking_class()
        await self._select_date(self.config.target_date)
        await self._set_players(self.config.num_players)
        return await self._read_slot_list(facility)

    async def find_earliest(self, facilities: List[Facility]) -> Slot:
        all_slots: List[Slot] = []
        for facility in facilities:
            try:
                slots = await self.gather_slots_for_facility(facility)
            except PWTimeoutError as e:
                log.warning("Skipping %s: %s", facility.name, e)
                continue
            log.info("  %s: %d slots", facility.name, len(slots))
            all_slots.extend(slots)

        if not all_slots:
            raise NoSlotsAvailable("No tee times available at any facility for this date.")

        all_slots.sort(key=lambda s: s.time_of_day)
        earliest = all_slots[0]
        log.info(
            "Earliest slot: %s at %s (%s)",
            earliest.facility.name, earliest.time_text, earliest.holes or "?",
        )
        return earliest

    # ---------- Booking ----------

    async def book(self, slot: Slot) -> None:
        """Click the chosen slot, handle any booking-code prompt, click final Book Time."""
        log.info("Booking %s at %s...", slot.facility.name, slot.time_text)
        # Ensure we're on that facility with the right date/players.
        if slot.facility.url() not in self.page.url:
            await self.page.goto(slot.facility.url())
            await self._wait_for_spa()
            await self._select_booking_class()
            await self._select_date(self.config.target_date)
            await self._set_players(self.config.num_players)

        await self.page.wait_for_selector("#times .time.time-tile")

        time_items = self.page.locator("#times .time.time-tile")
        # Prefer matching by visible time text (more resilient to list re-ordering
        # than the raw index we captured earlier).
        target_item = None
        count = await time_items.count()
        for i in range(count):
            item = time_items.nth(i)
            label = item.locator(".booking-start-time-label").first
            if await label.count() == 0:
                continue
            item_text = (await label.inner_text()).strip()
            if slot.time_text.lower() in item_text.lower():
                target_item = item
                break
        if target_item is None:
            if count <= slot.slot_index:
                raise NoSlotsAvailable("Chosen slot disappeared before we could click it.")
            target_item = time_items.nth(slot.slot_index)

        # Some layouts have a dedicated book button; others expect a click on the row.
        book_button = target_item.locator(
            "a.book-btn, .btn-book, button:has-text('Book'), a:has-text('Book Now')"
        ).first
        if await book_button.count() > 0:
            await book_button.click()
        else:
            await target_item.click()

    async def enter_booking_code(self, code: str) -> None:
        code_input = self.page.locator(
            "#reservation_confirmation_uid, #booking-code-input, input[name*='code' i], input[placeholder*='code' i]"
        ).first
        try:
            await code_input.wait_for(state="visible", timeout=5000)
        except PWTimeoutError:
            log.info("No booking-code input present -- proceeding to final confirmation.")
            return
        await code_input.fill(code)
        # No separate submit for the code -- finalize_booking() clicks the
        # modal's single "Book Time" button, which submits code + booking together.

    async def finalize_booking(self) -> None:
        for sel in [
            "button:has-text('Book Time')",
            "button:has-text('Confirm Booking')",
            "button:has-text('Confirm')",
            "input[type='submit'][value*='Book' i]",
        ]:
            loc = self.page.locator(sel).first
            if await loc.count() > 0:
                try:
                    await loc.click(timeout=5000)
                    break
                except PWTimeoutError:
                    continue

        try:
            await self.page.wait_for_selector(".booking-success, .reservation-confirmed", timeout=15000)
        except PWTimeoutError:
            confirmed_text = self.page.get_by_text(
                re.compile(r"(booking|reservation) (is )?confirmed", re.IGNORECASE)
            )
            try:
                await confirmed_text.first.wait_for(state="visible", timeout=3000)
            except PWTimeoutError:
                log.warning("Did not see a confirmation sentinel -- check the browser and Gmail to verify booking.")

    # ---------- Internal helpers ----------

    async def _wait_for_spa(self) -> None:
        try:
            await self.page.wait_for_load_state("domcontentloaded")
            # Any one of: booking landing (class picker), datepicker, tee-times list.
            await self.page.wait_for_selector(
                "#date-field, .datepicker-switch, #times, button:has-text('Golf Passholder')",
                timeout=15000,
            )
        except PWTimeoutError:
            log.warning("SPA did not fully hydrate within 15s; continuing anyway.")

    async def _select_date(self, target: date) -> None:
        """Set the date via the #date-field input (MM-DD-YYYY)."""
        date_field = self.page.locator("#date-field").first
        try:
            await date_field.wait_for(state="visible", timeout=15000)
        except PWTimeoutError:
            log.warning("Date field not visible; skipping date change.")
            return

        formatted = target.strftime("%m-%d-%Y")
        # Fill programmatically then dispatch a change so bootstrap-datepicker updates.
        await date_field.click()
        await date_field.press("Control+A")
        await date_field.press("Meta+A")  # macOS
        await date_field.type(formatted, delay=20)
        await date_field.press("Enter")
        # Wait for the tile list to refresh.
        await self.page.wait_for_timeout(800)

    async def _set_players(self, num_players: int) -> None:
        selector = f".players a[data-value='{num_players}']"
        loc = self.page.locator(selector).first
        try:
            await loc.wait_for(state="visible", timeout=15000)
            await loc.click()
            await self.page.wait_for_timeout(400)
        except PWTimeoutError:
            log.warning("Player button %s not found; leaving default.", selector)

    async def _read_slot_list(self, facility: Facility) -> List[Slot]:
        try:
            # Wait for actual tiles to render, not just the (always-present)
            # #times wrapper -- tiles populate asynchronously after date/player
            # filters change, so waiting on the wrapper alone races the AJAX call.
            await self.page.wait_for_selector("#times .time.time-tile, .no-times", timeout=10000)
        except PWTimeoutError:
            return []

        no_times_text = self.page.get_by_text(re.compile(r"no times available", re.IGNORECASE))
        if await self.page.locator(".no-times").count() > 0 or await no_times_text.count() > 0:
            return []

        tiles = self.page.locator("#times .time.time-tile")
        count = await tiles.count()
        slots: List[Slot] = []
        for i in range(count):
            tile = tiles.nth(i)

            time_loc = tile.locator(".booking-start-time-label").first
            if await time_loc.count() == 0:
                continue
            time_text = (await time_loc.inner_text()).strip()
            parsed = _parse_time_string(time_text)
            if parsed is None:
                continue

            side = ""
            side_loc = tile.locator(".js-booking-side-name").first
            if await side_loc.count() > 0:
                side = (await side_loc.inner_text()).strip()

            holes = ""
            holes_loc = tile.locator(".booking-slot-holes span").last
            if await holes_loc.count() > 0:
                holes = (await holes_loc.inner_text()).strip()

            remaining = 0
            players_loc = tile.locator(".booking-slot-players span").last
            if await players_loc.count() > 0:
                try:
                    remaining = int((await players_loc.inner_text()).strip())
                except ValueError:
                    remaining = 0

            slots.append(Slot(
                facility=facility,
                time_text=time_text,
                time_of_day=parsed,
                slot_index=i,
                holes=holes,
                players_remaining=remaining,
                side=side,
            ))
        return slots


def _parse_time_string(s: str) -> Optional[dtime]:
    m = re.search(r"(\d{1,2}):(\d{2})\s*([ap]m)?", s, re.IGNORECASE)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2))
    ampm = (m.group(3) or "").lower()
    if ampm == "pm" and hour != 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        return None
    return dtime(hour, minute)


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
