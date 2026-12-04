"""Playwright session lifecycle with a persisted, logged-in Facebook profile."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from playwright.async_api import BrowserContext, Page, async_playwright

from .models import AppConfig

log = logging.getLogger(__name__)

# Any of these in the URL or DOM after navigation means we are on a login
# wall, not on real results.
_LOGIN_URL_MARKERS = ("/login", "checkpoint", "login.php")
_LOGIN_DOM_SELECTOR = 'input[name="email"]'

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class SessionExpired(Exception):
    """The stored Facebook session is missing or no longer valid."""


async def _session_state(context: BrowserContext) -> tuple[bool, str]:
    """Report whether the context's Facebook cookie jar carries a session."""
    try:
        jar = {c["name"] for c in await context.cookies("https://www.facebook.com")}
    except Exception as exc:  # noqa: BLE001 - never break startup over this
        return False, f"could not read the cookie jar: {exc}"
    if "c_user" not in jar:
        return False, "no c_user cookie"
    if "xs" not in jar:
        return False, "c_user present but xs missing"
    return True, "c_user and xs present"


def _session_state_path(cfg: AppConfig) -> Path:
    return Path(cfg.user_data_dir).parent / "browser-state.json"


async def save_session_state(
    context: BrowserContext, cfg: AppConfig
) -> tuple[bool, str]:
    """Persist the live Facebook session cookies to data/browser-state.json.

    Chromium drops session-scoped c_user/xs cookies on a clean exit, so saving
    them while live (at sign-in and before each periodic browser restart) keeps
    rotated cookies intact across restarts.
    """
    ok, detail = await _session_state(context)
    if not ok:
        return False, detail
    state = _session_state_path(cfg)
    try:
        state.parent.mkdir(parents=True, exist_ok=True)
        await context.storage_state(path=str(state))
        return True, str(state)
    except Exception as exc:  # noqa: BLE001 - best-effort persistence
        log.warning("Could not save session cookies to %s: %s", state.name, exc)
        return False, str(exc)


async def restore_saved_session(
    context: BrowserContext, cfg: AppConfig
) -> tuple[bool, str]:
    """Re-apply the sign-in saved by watcher.login.sign_in(). Returns (ok, detail).

    A persistent profile is not enough on its own: Facebook hands out
    `c_user`/`xs` as session cookies for some sign-ins, and Chromium drops
    session cookies on a clean exit. The profile directory then looks untouched
    while the session is gone — and the loss is silent, because the search page
    still returns listings anonymously from a more heavily cached edge, with
    only the notifications page bouncing to a login form.

    Any tool that opens the profile itself (save_search, probe) calls this too,
    so none of them can be the one that quietly runs signed out.
    """
    ok, detail = await _session_state(context)
    if ok:
        return True, detail
    state = _session_state_path(cfg)
    if state.exists():
        try:
            cookies = json.loads(state.read_text(encoding="utf-8")).get("cookies") or []
            if cookies:
                await context.add_cookies(cookies)
                log.info("Restored %d saved cookie(s) from %s", len(cookies), state.name)
        except Exception as exc:  # noqa: BLE001 - a stale file is not fatal
            log.warning("Could not restore the saved session: %s", exc)
    return await _session_state(context)


class BrowserSession:
    """A persistent Chromium profile reused across every poll.

    Persisting the profile directory (rather than exporting cookies to JSON)
    keeps localStorage, device trust and the session intact, and survives
    Playwright upgrades.
    """

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self._playwright = None
        self._context: BrowserContext | None = None

    async def __aenter__(self) -> "BrowserSession":
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()

    async def start(self) -> None:
        Path(self.cfg.user_data_dir).mkdir(parents=True, exist_ok=True)
        # The browser is closed here, so this is the one safe moment to trim
        # its caches. Login cookies are untouched.
        from .housekeeping import clear_browser_caches

        clear_browser_caches(self.cfg.user_data_dir)
        self._playwright = await async_playwright().start()
        self._context = await self._playwright.chromium.launch_persistent_context(
            user_data_dir=self.cfg.user_data_dir,
            headless=self.cfg.headless,
            user_agent=_USER_AGENT,
            viewport={"width": 1400, "height": 1000},
            locale="en-GB",
            timezone_id="Europe/London",
            # A locale/geo mismatch with the session's cookies is a classic
            # trigger for Facebook's "something went wrong" screens.
            args=[
                "--disable-blink-features=AutomationControlled",
                # Facebook serves the search page from an edge cache. This keeps
                # the local profile from layering a second cache in front of it.
                "--disable-application-cache",
                "--disk-cache-size=1048576",
            ],
        )
        self._context.set_default_navigation_timeout(self.cfg.navigation_timeout_ms)
        log.info("Browser started (headless=%s)", self.cfg.headless)
        await self._restore_session()

    async def _restore_session(self) -> None:
        assert self._context is not None
        ok, detail = await restore_saved_session(self._context, self.cfg)
        if ok:
            log.info("Facebook session present (%s)", detail)
        else:
            log.warning(
                "No Facebook session (%s): polls will return logged-out (cached, "
                "older) results and notifications cannot be read. Stop the watcher "
                "and run `python tools/login.py` to sign in.",
                detail,
            )

    async def stop(self) -> None:
        if self._context is not None:
            # Snapshot live cookies before closing so rotated session cookies
            # survive the periodic browser restart.
            await save_session_state(self._context, self.cfg)
            await self._context.close()
            self._context = None
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None

    async def restart(self) -> None:
        log.info("Restarting browser to reclaim memory")
        await self.stop()
        await self.start()

    @property
    def context(self) -> BrowserContext:
        if self._context is None:
            raise RuntimeError("BrowserSession.start() was not called")
        return self._context

    async def new_page(self) -> Page:
        if self._context is None:
            raise RuntimeError("BrowserSession.start() was not called")
        page = await self._context.new_page()
        # Images and media aren't needed to parse listings; skipping them is
        # the single biggest speed-up for a text-only scrape.
        await page.route(
            "**/*.{png,jpg,jpeg,gif,webp,svg,mp4,woff,woff2}",
            lambda route: route.abort(),
        )
        # Ask every origin not to hand us a cached document. The URL nonce in
        # open_search() covers the edge cache; these cover the browser.
        await page.set_extra_http_headers(
            {
                "Cache-Control": "no-cache, no-store, max-age=0",
                "Pragma": "no-cache",
            }
        )
        return page

    async def assert_logged_in(self, page: Page) -> None:
        """Raise SessionExpired if this page is a login wall rather than results."""
        url = page.url.lower()
        if any(marker in url for marker in _LOGIN_URL_MARKERS):
            raise SessionExpired(f"Redirected to a login page: {page.url}")
        if await page.query_selector(_LOGIN_DOM_SELECTOR) is not None:
            raise SessionExpired("A login form is visible instead of listings")
