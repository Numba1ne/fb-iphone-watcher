"""Delete what the watcher writes but never reads again.

What it keeps is as deliberate as what it deletes:

  deleted   Chromium's caches (HTTP, compiled JS, GPU shaders) once they pass
            CACHE_MAX_BYTES - these grew a profile to 630 MB. Cleared only
            while the browser is closed (BrowserSession.start calls it).
            Debug dumps older than DEBUG_MAX_AGE_DAYS (the newest few are kept
            regardless, so there is always evidence of the last failure).
            Listing rows older than LISTING_MAX_AGE_DAYS.
  kept      Cookies, Local Storage, IndexedDB and preferences - the Facebook
            login lives there. data/browser-state.json. Rotating log files,
            which already cap themselves at 20 MB.
"""

from __future__ import annotations

import logging
import shutil
import time
from pathlib import Path

from .models import AppConfig
from .store import Store

log = logging.getLogger(__name__)

# Relative to the profile directory. Only caches: nothing here holds a cookie
# or a login token (those live in Default/Network/Cookies and Local Storage).
CACHE_DIRS = (
    "Default/Cache",
    "Default/Code Cache",
    "Default/GPUCache",
    "Default/DawnWebGPUCache",
    "Default/DawnGraphiteCache",
    "Default/Service Worker/CacheStorage",
    "Default/Service Worker/ScriptCache",
    "GrShaderCache",
    "GraphiteDawnCache",
    "ShaderCache",
)

# Clearing on every restart would re-download Facebook's scripts every ~20
# minutes, so the cache is kept warm until it passes this size.
CACHE_MAX_BYTES = 200 * 1024 * 1024
DEBUG_MAX_AGE_DAYS = 3
DEBUG_ALWAYS_KEEP = 5
LISTING_MAX_AGE_DAYS = 30
# Listing pruning touches the database, so once a day is plenty.
_LISTING_PRUNE_EVERY_S = 24 * 3600


def _size(path: Path) -> int:
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            continue
    return total


def clear_browser_caches(user_data_dir: str, *, max_bytes: int = CACHE_MAX_BYTES) -> int:
    """Delete Chromium's cache folders once together they exceed `max_bytes`.

    The browser must be closed. Returns bytes freed (0 when under the limit).
    Never raises.
    """
    profile = Path(user_data_dir)
    targets = [profile / rel for rel in CACHE_DIRS if (profile / rel).is_dir()]
    sizes = {target: _size(target) for target in targets}
    if sum(sizes.values()) <= max_bytes:
        return 0
    freed = 0
    for target, size in sizes.items():
        shutil.rmtree(target, ignore_errors=True)
        if not target.exists():
            freed += size
    if freed:
        log.info("Cleared %.0f MB of browser cache", freed / (1024 * 1024))
    return freed


def prune_debug_dumps(
    debug_dir: str,
    *,
    max_age_days: float = DEBUG_MAX_AGE_DAYS,
    always_keep: int = DEBUG_ALWAYS_KEEP,
    now: float | None = None,
) -> int:
    """Delete debug dumps older than `max_age_days`, keeping the newest few.

    Returns the number of files removed. Never raises.
    """
    folder = Path(debug_dir)
    if not folder.is_dir():
        return 0
    cutoff = (now if now is not None else time.time()) - max_age_days * 86400
    try:
        htmls = sorted(folder.glob("*.html"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return 0
    removed = 0
    for html in htmls[always_keep:]:
        try:
            if html.stat().st_mtime >= cutoff:
                continue
        except OSError:
            continue
        for path in (html, html.with_suffix(".png")):
            try:
                path.unlink()
                removed += 1
            except FileNotFoundError:
                continue
            except OSError:
                log.debug("Could not delete %s", path)
    return removed


class Housekeeper:
    """Prunes old debug dumps and listings; remembers the last database prune."""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self._last_listing_prune: float | None = None

    def run(self) -> None:
        """Clean up. Never raises."""
        try:
            dumps = prune_debug_dumps(self.cfg.debug_dir)
            rows = 0
            now = time.monotonic()
            if (
                self._last_listing_prune is None
                or now - self._last_listing_prune >= _LISTING_PRUNE_EVERY_S
            ):
                self._last_listing_prune = now
                with Store(self.cfg.db_path) as store:
                    rows = store.prune_listings(older_than_days=LISTING_MAX_AGE_DAYS)
        except Exception:  # noqa: BLE001 - cleanup must never stop the watcher
            log.exception("Housekeeping failed")
            return
        if dumps or rows:
            log.info(
                "Housekeeping: deleted %d old debug file(s) and %d listing(s) "
                "older than %d days",
                dumps,
                rows,
                LISTING_MAX_AGE_DAYS,
            )
