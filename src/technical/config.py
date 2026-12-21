"""Configuration loader for `src/technical/` (`config/technical.json`)."""
import json
from functools import lru_cache
from typing import Any, Dict

from src.paths import config_dir

CONFIG_PATH = config_dir() / "technical.json"
PROMPTS_DIR = config_dir() / "technical_prompts"


@lru_cache(maxsize=1)
def load() -> Dict[str, Any]:
    from src import user_settings
    return user_settings.apply("technical", json.loads(CONFIG_PATH.read_text(encoding="utf-8")))


def prompt(name: str) -> str:
    from src import i18n

    return i18n.render_prompt(PROMPTS_DIR, name)


def exit_policy(strategy_id: str) -> dict:
    from src.labels import strategy_cli_key
    from src.strategy import load as load_strategy

    if strategy_id:
        try:
            return load_strategy(strategy_cli_key(strategy_id)).get("exit_monitoring") or {}
        except (ValueError, FileNotFoundError):
            pass
    return {}


def exit_sma_weeks(cfg: Dict[str, Any], strategy_id: str) -> int:
    rules = (cfg.get("rules") or {}).get("trend_exit") or load()["rules"]["trend_exit"]
    return int(exit_policy(strategy_id).get("overextension_sma_weeks") or rules["default_sma_weeks"])


def exit_step1_sma_weeks(cfg: Dict[str, Any], strategy_id: str) -> int:
    rules = (cfg.get("rules") or {}).get("trend_exit") or load()["rules"]["trend_exit"]
    return int(exit_policy(strategy_id).get("overextension_step1_sma_weeks") or rules["default_step1_sma_weeks"])


def entry_tranche_expiry_weeks(cfg: Dict[str, Any], strategy_id: str) -> int:
    pcfg = (cfg or load())["planning"]
    return int(exit_policy(strategy_id).get("entry_tranche_expiry_weeks") or pcfg["default_tranche_expiry_weeks"])


def exit_split_base(cfg: Dict[str, Any], strategy_id: str) -> tuple:
    rules = (cfg.get("rules") or {}).get("trend_exit") or load()["rules"]["trend_exit"]
    split = exit_policy(strategy_id).get("overextension_exit_split")
    if not isinstance(split, (list, tuple)) or len(split) != 2 or sum(split) <= 0:
        split = rules["default_exit_split"]
    first = round(float(split[0]) / sum(split), 2)
    return first, round(1 - first, 2)
