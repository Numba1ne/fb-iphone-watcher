"""A manual on/off switch for days the bot is not wanted.

Pausing is a flag file (data/paused), not a stop signal, so it works from a
separate Terminal window while the bot keeps running under its LaunchAgent: the
loop checks the file every few seconds, closes the browser while it exists, and
polls again once it is gone. The scheduled quiet hours are unaffected.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from .models import AppConfig


def flag_path(cfg: AppConfig) -> Path:
    return Path(cfg.db_path).parent / "paused"


def is_paused(cfg: AppConfig) -> bool:
    return flag_path(cfg).exists()


def pause(cfg: AppConfig) -> Path:
    path = flag_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(datetime.now().isoformat(timespec="seconds"), encoding="utf-8")
    return path


def resume(cfg: AppConfig) -> bool:
    """Remove the flag. Returns True if the bot had been paused."""
    path = flag_path(cfg)
    if not path.exists():
        return False
    path.unlink()
    return True
