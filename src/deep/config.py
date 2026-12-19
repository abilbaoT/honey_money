"""config/deep.json, per-strategy DEEP profiles in config/deep_strategies/ and prompts in config/deep_prompts/."""
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Set

from src.paths import config_dir, user_deep_strategies_dir

ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = config_dir()
CONFIG_FILE = CONFIG_DIR / "deep.json"
STRATEGIES_DIR = CONFIG_DIR / "deep_strategies"
PROMPTS_DIR = CONFIG_DIR / "deep_prompts"


@lru_cache(maxsize=1)
def load() -> Dict[str, Any]:
    return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def _profiles_index() -> Dict[str, tuple[Path, Dict[str, Any]]]:
    out: Dict[str, tuple[Path, Dict[str, Any]]] = {}
    dirs = [STRATEGIES_DIR]
    udir = user_deep_strategies_dir()
    if udir != config_dir() / "deep_strategies" and udir != STRATEGIES_DIR and udir.is_dir():
        dirs.append(udir)
    for d in dirs:
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.json")):
            data = json.loads(p.read_text(encoding="utf-8"))
            sid = data.get("strategy_id")
            if sid:
                if sid in out:
                    raise ValueError(f"Duplicate DEEP profile: {sid}")
                out[sid] = (p, data)
    return out


def all_profiles() -> Dict[str, Dict[str, Any]]:
    return {sid: data for sid, (_, data) in _profiles_index().items()}


def clear_cache() -> None:
    load.cache_clear()
    _profiles_index.cache_clear()


try:
    from src.strategy_registry import register_cache_clear as _reg_clear
    _reg_clear(clear_cache)
except Exception:
    pass


def strategy_profile(strategy_id: str) -> Dict[str, Any]:
    idx = _profiles_index()
    if strategy_id not in idx:
        available = ", ".join(sorted(idx)) or "(ninguno)"
        raise KeyError(f"Perfil DEEP no encontrado para {strategy_id!r} en {STRATEGIES_DIR}; disponibles: {available}")
    return idx[strategy_id][1]


def default_profile() -> Dict[str, Any]:
    idx = _profiles_index()
    if not idx:
        raise FileNotFoundError(f"No hay perfiles de estrategia DEEP en {STRATEGIES_DIR}")
    return next(iter(idx.values()))[1]


def _collect_cond_signals(cond: Dict[str, Any], out: Set[str]) -> None:
    if "any_of" in cond:
        for sub in cond["any_of"]:
            _collect_cond_signals(sub, out)
    elif "all_of" in cond:
        for sub in cond["all_of"]:
            _collect_cond_signals(sub, out)
    elif cond.get("signal"):
        out.add(cond["signal"])


def profile_signals(profile: Dict[str, Any]) -> Set[str]:
    """Every signal referenced by a profile's questions, danger checklist or positive strengths."""
    sigs: Set[str] = set()
    for q in profile.get("questions") or []:
        sigs.update(q.get("signals") or [])
    for t in ((profile.get("checklist") or {}).get("tests") or {}).values():
        if t.get("signal"):
            sigs.add(t["signal"])
        if t.get("periods_signal"):
            sigs.add(t["periods_signal"])
    for st in profile.get("strengths") or []:
        for c in st.get("conditions") or []:
            _collect_cond_signals(c, sigs)
    return sigs


def prompt(name: str) -> str:
    """Common prompt template in the active language; strategy-specific wording comes from `framing`."""
    from src import i18n

    return i18n.render_prompt(PROMPTS_DIR, name)
