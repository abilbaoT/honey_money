"""Single source of truth for locating bundled config files vs writable user data.

- Inside a git repository checkout (`pyproject.toml` + `config/deep.json` next to `src/`):
  `config_dir()` -> `<repo>/config`, `default_data_dir()` -> `<repo>/data`, `env_file()` -> `<repo>/.env`.
- Inside a packaged installation (`uv tool install`, `pipx`, `pip install` wheel):
  `config_dir()` -> `site-packages/src/_config` (read-only bundled defaults),
  `default_data_dir()` -> user app data dir (`%LOCALAPPDATA%/HoneyMoney/data` on Windows,
  `~/Library/Application Support/HoneyMoney/data` on macOS, `~/.local/share/honey-money/data` on Linux),
  and custom Lab strategies live in `DATA_DIR/custom_strategies` + `DATA_DIR/custom_deep_strategies`.
"""
from __future__ import annotations

from contextlib import contextmanager, closing
import sqlite3
import os
from pathlib import Path
import sys


_REPO_ROOT: Path = Path(__file__).resolve().parents[1]
_IS_REPO_CHECKOUT: bool = (_REPO_ROOT / "config" / "deep.json").is_file() and (_REPO_ROOT / "pyproject.toml").is_file()
_BUNDLED_CONFIG_DIR: Path = Path(__file__).resolve().parent / "_config"
_HAS_BUNDLED_CONFIG_DIR: bool = _BUNDLED_CONFIG_DIR.is_dir()


def repo_root() -> Path:
    return _REPO_ROOT


def is_repo_checkout() -> bool:
    return _IS_REPO_CHECKOUT


def config_dir() -> Path:
    env = os.getenv("HONEY_MONEY_CONFIG_DIR")
    if env:
        return Path(env).expanduser().resolve()
    if is_repo_checkout():
        return repo_root() / "config"
    if _HAS_BUNDLED_CONFIG_DIR:
        return _BUNDLED_CONFIG_DIR
    return repo_root() / "config"


def app_home_dir() -> Path:
    env = os.getenv("HONEY_MONEY_HOME")
    if env:
        return Path(env).expanduser().resolve()
    if is_repo_checkout():
        return repo_root()
    if os.name == "nt":
        base = os.getenv("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "HoneyMoney"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "HoneyMoney"
    base = os.getenv("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "honey-money"


def default_data_dir() -> Path:
    env = os.getenv("FEDERALES_DATA_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return app_home_dir() / "data"


def env_file() -> Path:
    return app_home_dir() / ".env"


def user_strategies_dir() -> Path:
    from src.screening.config.settings import settings
    return settings.DATA_DIR / "custom_strategies"


def user_deep_strategies_dir() -> Path:
    from src.screening.config.settings import settings
    return settings.DATA_DIR / "custom_deep_strategies"


@contextmanager
def exclusive_access(path: Path):
    """Serialize local writers across processes. SQLite releases the lock even after a crash."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=30)) as lock:
        lock.execute("BEGIN EXCLUSIVE")
        yield
