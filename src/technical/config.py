"""Configuration loader for `src/technical/` (`config/technical.json`)."""
import json
from functools import lru_cache
from typing import Any, Dict

from src.screening.config.settings import settings

CONFIG_PATH = settings.FEDERALES_ROOT / "config" / "technical.json"
PROMPTS_DIR = settings.FEDERALES_ROOT / "config" / "technical_prompts"


@lru_cache(maxsize=1)
def load() -> Dict[str, Any]:
    from src import user_settings
    return user_settings.apply("technical", json.loads(CONFIG_PATH.read_text(encoding="utf-8")))


def prompt(name: str) -> str:
    return (PROMPTS_DIR / name).read_text(encoding="utf-8")


def exit_sma_weeks(cfg: Dict[str, Any], strategy_id: str) -> int:
    from src.labels import strategy_cli_key
    from src.strategy import load as load_strategy

    rules = (cfg.get("rules") or {}).get("trend_exit") or load()["rules"]["trend_exit"]
    if strategy_id:
        try:
            strategy = load_strategy(strategy_cli_key(strategy_id))
        except (ValueError, FileNotFoundError):
            strategy = {}
        weeks = (strategy.get("exit_monitoring") or {}).get("overextension_sma_weeks")
        if weeks:
            return int(weeks)
    return int(rules["default_sma_weeks"])


def exit_step1_sma_weeks(cfg: Dict[str, Any], strategy_id: str) -> int:
    """Step-1 preventive overextension weekly SMA (e.g. 20w Small Caps, 30w Compounders)."""
    from src.labels import strategy_cli_key
    from src.strategy import load as load_strategy

    rules = (cfg.get("rules") or {}).get("trend_exit") or load()["rules"]["trend_exit"]
    if strategy_id:
        try:
            strategy = load_strategy(strategy_cli_key(strategy_id))
        except (ValueError, FileNotFoundError):
            strategy = {}
        weeks = (strategy.get("exit_monitoring") or {}).get("overextension_step1_sma_weeks")
        if weeks:
            return int(weeks)
    return int(rules.get("default_step1_sma_weeks", 20))


def entry_tranche_expiry_weeks(cfg: Dict[str, Any], strategy_id: str) -> int:
    """Default waiting expiry in weeks for pending entry tranches (e.g. 4w Compounders, 8w Value/Small)."""
    from src.labels import strategy_cli_key
    from src.strategy import load as load_strategy

    pcfg = (cfg.get("planning") or {}) if cfg else load()["planning"]
    if strategy_id:
        try:
            strategy = load_strategy(strategy_cli_key(strategy_id))
        except (ValueError, FileNotFoundError):
            strategy = {}
        weeks = (strategy.get("exit_monitoring") or {}).get("entry_tranche_expiry_weeks")
        if weeks:
            return int(weeks)
    return int(pcfg.get("default_tranche_expiry_weeks", 8))


def exit_split_base(cfg: Dict[str, Any], strategy_id: str) -> tuple:
    """Base 2-step overextension exit split (step1, step2) from strategy config or technical.json."""
    from src.labels import strategy_cli_key
    from src.strategy import load as load_strategy

    rules = (cfg.get("rules") or {}).get("trend_exit") or load()["rules"]["trend_exit"]
    if strategy_id:
        try:
            strategy = load_strategy(strategy_cli_key(strategy_id))
        except (ValueError, FileNotFoundError):
            strategy = {}
        split = (strategy.get("exit_monitoring") or {}).get("overextension_exit_split")
        if isinstance(split, (list, tuple)) and len(split) == 2:
            s1, s2 = float(split[0]), float(split[1])
            tot = s1 + s2
            if tot > 0:
                return (round(s1 / tot, 2), round(s2 / tot, 2))
    raw = rules.get("default_exit_split") or [0.50, 0.50]
    s1, s2 = float(raw[0]), float(raw[1])
    tot = s1 + s2 or 1.0
    return (round(s1 / tot, 2), round(s2 / tot, 2))
