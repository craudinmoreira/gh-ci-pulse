"""Where configuration, cache (profiles) and data (history) live, per OS.

Linux/macOS: XDG (`~/.config`, `~/.cache`, `~/.local/share`), honouring the `XDG_*`
variables. Windows: `%APPDATA%` (configuration) and `%LOCALAPPDATA%` (cache and data).
The folder is named `gh-ci-pulse` everywhere.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP = "gh-ci-pulse"
_root: Path | None = None  # see `use`


def use(root: Path | None) -> None:
    """Keeps everything under `root` instead of the user's folders (demo mode)."""
    global _root
    _root = root


def _base(xdg: str, default: str, windows: str) -> Path:
    if os.environ.get(xdg):
        return Path(os.environ[xdg])
    if sys.platform == "win32":
        win = os.environ.get(windows)
        if win:
            return Path(win)
    return Path.home() / default


def config_dir() -> Path:
    if _root:
        return _root / "config"
    return _base("XDG_CONFIG_HOME", ".config", "APPDATA") / APP


def cache_dir() -> Path:
    if _root:
        return _root / "cache"
    return _base("XDG_CACHE_HOME", ".cache", "LOCALAPPDATA") / APP / (
        "cache" if sys.platform == "win32" and not os.environ.get("XDG_CACHE_HOME") else "")


def data_dir() -> Path:
    if _root:
        return _root / "data"
    return _base("XDG_DATA_HOME", ".local/share", "LOCALAPPDATA") / APP
