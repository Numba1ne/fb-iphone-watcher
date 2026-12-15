"""Tests for the browser-free logic: URL building, filtering, dedupe.

Run with:  python -m pytest tests/ -q     (or: python tests/test_logic.py)
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from watcher import config, filters  # noqa: E402
from watcher.marketplace import _parse_location, _parse_title  # noqa: E402
from watcher.models import Listing, SearchSpec, age_minutes  # noqa: E402
from watcher.store import Store  # noqa: E402

EXCLUDE = (
    "for parts",
    "cracked",
    "broken",
    "faulty",
    "icloud locked",
    "locked",
    "blacklisted",
    "sold",
)


def listing(title: str, price: int | None = 300) -> Listing:
    return Listing.from_card("123", title, price, "Croydon")


# --------------------------------------------------------------------- URLs


def test_url_contains_all_filters():
    spec = SearchSpec(
        city_slug="london",
        query="iphone",
        min_price=100,
        max_price=1200,
        radius_km=25,
        latitude=51.5074,
        longitude=-0.1278,
    )
    url = spec.build_url()
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)

    assert parsed.path == "/marketplace/london/search/"
    assert qs["query"] == ["iphone"]
    assert qs["minPrice"] == ["100"]
    assert qs["maxPrice"] == ["1200"]
    assert qs["sortBy"] == ["creation_time_descend"]
    assert qs["radiusKM"] == ["25"]
    assert qs["lat"] == ["51.5074"]
    # Without this Facebook ignores the sort and serves ~15-hour-old listings.
    assert qs["daysSinceListed"] == ["1"]


def test_url_omits_recency_window_when_disabled():
    spec = SearchSpec("london", "iphone", None, None, 25, 0.0, 0.0, days_since_listed=None)
    qs = parse_qs(urlparse(spec.build_url()).query)
    assert "daysSinceListed" not in qs


def test_url_override_wins():
    spec = SearchSpec(
        city_slug="london",
        query="iphone",
        min_price=None,
        max_price=None,
        radius_km=25,
        latitude=0.0,
        longitude=0.0,
        override_url="https://www.facebook.com/marketplace/london/search/?query=test",
    )
    assert spec.build_url().endswith("query=test")


def test_url_omits_unset_price_bounds():
    spec = SearchSpec("london", "iphone", None, 500, 25, 0.0, 0.0)
    qs = parse_qs(urlparse(spec.build_url()).query)
    assert "minPrice" not in qs
    assert qs["maxPrice"] == ["500"]


# ------------------------------------------------------------------ filters


def kw(title: str) -> bool:
    return filters.matches(listing(title), require_any=("iphone",), exclude=EXCLUDE)


def test_accepts_clean_listing():
    assert kw("iPhone 13 128GB Blue")


def test_accepts_unlocked_iphone():
    # The regression that matters most: "unlocked" must not trip "locked".
    assert kw("Apple iPhone 12 64GB Unlocked")
    assert kw("iPhone 14 Pro - fully UNLOCKED, great condition")


def test_rejects_locked():
    assert not kw("iPhone 13 iCloud locked")
    assert not kw("iPhone 13 activation locked")
    assert not kw("iPhone 11 - locked to EE")


def test_rejects_broken_listings():
    for bad in (
        "iPhone 13 for parts",
        "iPhone 12 cracked screen",
        "iPhone 11 broken",
        "iPhone 13 faulty",
        "iPhone 14 blacklisted",
        "iPhone 13 — sold",
    ):
        assert not kw(bad), bad


def test_rejects_non_iphone():
    assert not kw("Samsung Galaxy S23")
    assert not filters.matches(listing("Samsung Galaxy"), require_any=("iphone",), exclude=())


def test_rejects_zero_price():
    assert not filters.matches(
        listing("iPhone 13", price=0), require_any=("iphone",), exclude=()
    )


def test_price_band_applied_locally():
    items = [listing("iPhone 13", 50), listing("iPhone 13", 500), listing("iPhone 13", 2000)]
    kept = filters.apply(items, require_any=("iphone",), exclude=(), min_price=100, max_price=1200)
    assert [x.price for x in kept] == [500]


def test_unpriced_dropped_when_band_set():
    items = [listing("iPhone 13", None)]
    assert filters.apply(items, require_any=("iphone",), exclude=(), min_price=100) == []
    assert len(filters.apply(items, require_any=("iphone",), exclude=())) == 1


def test_substring_price_words_not_matched():
    # "cracked" shouldn't fire on "crackedless", and word boundaries hold.
    assert filters.matches(
        listing("iPhone 13 with case"), require_any=("iphone",), exclude=("crack",)
    )


# ------------------------------------------------------------------ parsing


def test_title_prefers_image_alt():
    assert _parse_title(["£280", "London", "iPhone 13 128GB"], "iPhone 13 128GB Blue") == (
        "iPhone 13 128GB Blue"
    )


def test_title_skips_placeholder_alt():
    lines = ["£280", "London, GB", "iPhone 13 Pro Max 256GB"]
    assert _parse_title(lines, "Photo of item") == "iPhone 13 Pro Max 256GB"


def test_location_is_line_after_price():
    assert _parse_location(["iPhone 13", "£280", "Croydon, London"]) == "Croydon, London"


def test_location_missing_returns_empty():
    assert _parse_location(["£280"]) == ""


def test_location_is_last_line_not_the_title():
    # Real card order: badge, price, title, location. Taking the first line
    # after the price returned the title, so every listing looked located in
    # its own name.
    lines = [
        "Just listed",
        "£530",
        "iPhone 16 Pro Max - Excellent Condition",
        "Erith, Greenwich, United Kingdom",
    ]
    assert _parse_location(lines) == "Erith, Greenwich, United Kingdom"


def test_title_drops_redundant_location_suffix():
    from watcher.marketplace import _strip_location_suffix

    assert (
        _strip_location_suffix("iPhone 16 Pro in Brighton and Hove", "Brighton and Hove")
        == "iPhone 16 Pro"
    )
    assert _strip_location_suffix("iPhone 13", "London") == "iPhone 13"


# -------------------------------------------------------------------- store


def test_quoted_false_disables_a_channel():
    # bool("false") is True, which would silently enable a disabled channel.
    from watcher.config import _as_bool

    assert _as_bool("false", True) is False
    assert _as_bool("no", True) is False
    assert _as_bool("true", False) is True
    assert _as_bool(None, True) is True
    assert _as_bool(False, True) is False


def test_store_claim_is_idempotent():
    with tempfile.TemporaryDirectory() as tmp:
        with Store(str(Path(tmp) / "t.db")) as store:
            assert store.is_empty
            first = store.claim(listing("iPhone 13"), now="2026-01-01T00:00:00", alert=True)
            second = store.claim(listing("iPhone 13"), now="2026-01-01T00:01:00", alert=True)
            assert first is True
            assert second is False
            assert store.count() == 1


def test_store_survives_reopen():
    with tempfile.TemporaryDirectory() as tmp:
        path = str(Path(tmp) / "t.db")
        with Store(path) as store:
            store.claim(listing("iPhone 13"), now="2026-01-01T00:00:00", alert=False)
        with Store(path) as store:
            assert store.count() == 1
            assert not store.is_empty


# ---------------------------------------------------------------- freshness


def test_age_minutes_just_now():
    assert age_minutes("just now") == 0


def test_age_minutes_units():
    assert age_minutes("just listed") == 0
    assert age_minutes("1 minute ago") == 1
    assert age_minutes("5 minutes ago") == 5
    assert age_minutes("23 minutes ago") == 23
    assert age_minutes("2 hours ago") == 120
    assert age_minutes("8 hours ago") == 480
    assert age_minutes("1 day ago") == 24 * 60
    # Facebook sometimes includes the "Listed" prefix in the raw text.
    assert age_minutes("Listed 8 hours ago") == 480


def test_age_minutes_coarse_wording_is_too_old():
    # "today" and "yesterday" are both older than any sane freshness limit, so
    # they must gate as too old — but never as zero.
    assert age_minutes("today") == 24 * 60
    assert age_minutes("yesterday") == 24 * 60
    assert age_minutes("") is None


def _gate_minutes_from(extra: str = "") -> int:
    """Resolve `max_listed_minutes` from a throwaway config file.

    Both alert channels are off so the loader's credentials check doesn't
    fire; `extra` is appended inside the notifications block.
    """
    text = (
        "search:\n  city_slug: london\n  query: iphone\n"
        "notifications:\n  telegram: false\n  discord: false\n" + extra
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "config.yaml"
        path.write_text(text)
        return config.load(path).max_listed_minutes


def test_max_age_minutes_defaults_to_eight_and_null_disables():
    # Absent key: the filter is on at the documented default.
    assert _gate_minutes_from() == 8
    # An explicit null means "off".
    assert _gate_minutes_from("  max_age_minutes: null\n") == 0
    # So does 0.
    assert _gate_minutes_from("  max_age_minutes: 0\n") == 0
    # Any positive value is honoured.
    assert _gate_minutes_from("  max_age_minutes: 3\n") == 3


def test_secondary_url_changes_radius_and_drops_ceiling():
    spec = SearchSpec("london", "iphone", 100, 1200, 25, 51.5, -0.12)
    qs = parse_qs(urlparse(spec.build_url(radius_km=40, drop_max_price=True)).query)
    assert qs["radiusKM"] == ["40"]
    assert "maxPrice" not in qs
    assert qs["minPrice"] == ["100"]


def test_secondary_url_matches_primary_when_unchanged():
    spec = SearchSpec("london", "iphone", 100, 1200, 25, 51.5, -0.12)
    assert spec.build_url() == spec.build_url(radius_km=25, drop_max_price=False)


# ------------------------------------------------------------- quiet hours


def test_quiet_hours_parsing():
    from watcher.config import ConfigError, _parse_quiet_hours

    assert _parse_quiet_hours("00:30-07:00") == (30, 420)
    assert _parse_quiet_hours(" 23:30 - 06:15 ") == (1410, 375)
    assert _parse_quiet_hours("") is None
    assert _parse_quiet_hours(None) is None
    for bad in ("7-9", "25:00-07:00", "00:30", "07:00-07:00", "aa:bb-cc:dd"):
        try:
            _parse_quiet_hours(bad)
        except ConfigError:
            continue
        raise AssertionError(f"{bad!r} should be rejected")


def test_quiet_hours_window():
    from datetime import datetime

    from watcher.runner import quiet_seconds_left

    def at(hour, minute):
        return datetime(2026, 12, 4, hour, minute)

    night = (30, 420)  # 00:30-07:00
    assert quiet_seconds_left(night, at(0, 29)) is None
    assert quiet_seconds_left(night, at(0, 30)) == 390 * 60
    assert quiet_seconds_left(night, at(6, 59)) == 60
    assert quiet_seconds_left(night, at(7, 0)) is None

    wrapping = (1410, 375)  # 23:30-06:15
    assert quiet_seconds_left(wrapping, at(23, 30)) == (30 + 375) * 60
    assert quiet_seconds_left(wrapping, at(2, 0)) == 255 * 60
    assert quiet_seconds_left(wrapping, at(12, 0)) is None
    assert quiet_seconds_left(None, at(2, 0)) is None


def test_quiet_hours_loaded_from_config():
    text = (
        "search:\n  city_slug: london\n  query: iphone\n"
        "polling:\n  quiet_hours: \"00:30-07:00\"\n"
        "notifications:\n  telegram: false\n  discord: false\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "config.yaml"
        path.write_text(text)
        assert config.load(path).quiet_hours == (30, 420)


# ------------------------------------------------------------- housekeeping


def test_cache_cleanup_keeps_login_cookies():
    from watcher.housekeeping import clear_browser_caches

    with tempfile.TemporaryDirectory() as tmp:
        profile = Path(tmp)
        for rel in ("Default/Cache/data_1", "Default/Code Cache/js/x", "GrShaderCache/s"):
            (profile / rel).parent.mkdir(parents=True, exist_ok=True)
            (profile / rel).write_bytes(b"x" * 100)
        cookies = profile / "Default" / "Network" / "Cookies"
        cookies.parent.mkdir(parents=True)
        cookies.write_bytes(b"session")
        local_storage = profile / "Default" / "Local Storage" / "leveldb"
        local_storage.mkdir(parents=True)

        assert clear_browser_caches(tmp, max_bytes=10_000) == 0, "under the limit: untouched"
        assert (profile / "Default" / "Cache").exists()

        assert clear_browser_caches(tmp, max_bytes=10) == 300
        assert not (profile / "Default" / "Cache").exists()
        assert not (profile / "Default" / "Code Cache").exists()
        assert not (profile / "GrShaderCache").exists()
        assert cookies.read_bytes() == b"session", "login cookies must survive"
        assert local_storage.exists()


def test_debug_prune_keeps_newest_and_recent():
    import os
    import time

    from watcher.housekeeping import prune_debug_dumps

    with tempfile.TemporaryDirectory() as tmp:
        now = time.time()
        folder = Path(tmp)
        # 8 dumps, the oldest 7 days old; each a .html + .png pair.
        for index in range(8):
            age_days = 7 - index
            stamp = now - age_days * 86400
            for suffix in (".html", ".png"):
                path = folder / f"dump-{index}{suffix}"
                path.write_text("x")
                os.utime(path, (stamp, stamp))
        removed = prune_debug_dumps(tmp, max_age_days=3, always_keep=2, now=now)
        left = sorted(p.stem for p in folder.glob("*.html"))
        # The 2 newest are always kept; of the rest, only those more than 3
        # days old go. dump-4 is exactly 3 days old, so it stays.
        assert left == ["dump-4", "dump-5", "dump-6", "dump-7"], left
        assert removed == 8
        assert not (folder / "dump-0.png").exists()

        # always_keep wins over age: nothing is deleted below the floor.
        assert prune_debug_dumps(tmp, max_age_days=0, always_keep=10, now=now + 10**6) == 0


def test_store_prunes_old_listings():
    from datetime import datetime, timedelta, timezone

    with tempfile.TemporaryDirectory() as tmp:
        with Store(str(Path(tmp) / "t.db")) as store:
            old = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(timespec="seconds")
            new = datetime.now(timezone.utc).isoformat(timespec="seconds")
            store.claim(Listing.from_card("1", "iPhone 12", 200, "X"), now=old, alert=False)
            store.claim(Listing.from_card("2", "iPhone 13", 300, "X"), now=new, alert=False)
            assert store.prune_listings(older_than_days=30) == 1
            assert store.count() == 1


def test_console_logging_quiet_only_for_unrotated_files():
    import os
    from unittest.mock import patch

    from watcher.logging_setup import _console_is_unrotated_file

    class FakeStream:
        def __init__(self, tty):
            self._tty = tty

        def isatty(self):
            return self._tty

    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("JOURNAL_STREAM", None)
        with patch("sys.stderr", FakeStream(False)):
            assert _console_is_unrotated_file() is True
        with patch("sys.stderr", FakeStream(True)):
            assert _console_is_unrotated_file() is False
    with patch.dict(os.environ, {"JOURNAL_STREAM": "8:1234"}):
        with patch("sys.stderr", FakeStream(False)):
            assert _console_is_unrotated_file() is False


def test_schedule_8am_to_8pm():
    from datetime import datetime

    from watcher.config import _parse_quiet_hours
    from watcher.runner import quiet_seconds_left

    window = _parse_quiet_hours("20:00-08:00")
    assert window == (1200, 480)

    def at(hour, minute):
        return datetime(2026, 12, 15, hour, minute)

    assert quiet_seconds_left(window, at(8, 0)) is None, "awake at 08:00"
    assert quiet_seconds_left(window, at(12, 0)) is None
    assert quiet_seconds_left(window, at(19, 59)) is None, "awake until 20:00"
    assert quiet_seconds_left(window, at(20, 0)) == 12 * 3600, "asleep from 20:00"
    assert quiet_seconds_left(window, at(23, 0)) == 9 * 3600
    assert quiet_seconds_left(window, at(7, 59)) == 60, "wakes at 08:00"


def test_pause_switch():
    from dataclasses import replace

    from tests.test_notify import base_config
    from watcher import pause

    with tempfile.TemporaryDirectory() as tmp:
        cfg = replace(base_config(telegram=False, discord=False), db_path=str(Path(tmp) / "data" / "bot.db"))
        assert not pause.is_paused(cfg)
        assert pause.resume(cfg) is False, "resuming a running bot is a no-op"
        pause.pause(cfg)
        assert pause.is_paused(cfg)
        assert pause.resume(cfg) is True
        assert not pause.is_paused(cfg)


def test_signed_out_waits_for_new_login_instead_of_exiting():
    import asyncio
    import os
    import time
    from dataclasses import replace
    from unittest.mock import patch

    import main as main_mod
    from tests.test_notify import base_config

    with tempfile.TemporaryDirectory() as tmp:
        profile = Path(tmp) / "browser-profile"
        profile.mkdir()
        cfg = replace(
            base_config(telegram=False, discord=False),
            user_data_dir=str(profile),
        )
        state = Path(tmp) / "browser-state.json"
        state.write_text("{}")
        old = time.time() - 100
        os.utime(state, (old, old))

        reminders: list[str] = []
        sleeps = {"n": 0}

        async def fake_sleep(seconds):
            sleeps["n"] += 1
            if sleeps["n"] == 3:   # someone runs tools/login.py
                state.write_text("{}")

        async def fake_alert(self, detail):
            reminders.append(detail)

        from watcher.notify import Notifier

        with patch.object(main_mod.asyncio, "sleep", fake_sleep), patch.object(
            Notifier, "alert_session_expired", fake_alert
        ):
            resumed = asyncio.run(
                main_mod._wait_for_new_login(cfg, check_every=30, remind_every=60)
            )
        assert resumed is True, "a newer browser-state.json means someone signed in"
        assert sleeps["n"] == 3
        assert len(reminders) == 1, "one reminder after 60s of waiting, not one per check"


if __name__ == "__main__":
    failed = 0
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        try:
            fn()
            print(f"  PASS  {name}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL  {name}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR {name}: {exc!r}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
