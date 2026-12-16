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

import os
from pathlib import Path
import sys


def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def is_repo_checkout() -> bool:
    r = repo_root()
    return (r / "config" / "deep.json").is_file() and (r / "pyproject.toml").is_file()


def config_dir() -> Path:
    env = os.getenv("HONEY_MONEY_CONFIG_DIR")
    if env:
        return Path(env).expanduser().resolve()
    if is_repo_checkout():
        return repo_root() / "config"
    bundled = Path(__file__).resolve().parent / "_config"
    if bundled.is_dir():
        return bundled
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
    if is_repo_checkout():
        return config_dir() / "strategies"
    from src.screening.config.settings import settings
    return settings.DATA_DIR / "custom_strategies"


def user_deep_strategies_dir() -> Path:
    if is_repo_checkout():
        return config_dir() / "deep_strategies"
    from src.screening.config.settings import settings
    return settings.DATA_DIR / "custom_deep_strategies"
