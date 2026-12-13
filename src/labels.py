"""Single source of truth for user-facing Spanish labels across the entire app.

Internal identifiers (MID_LARGE_COMPOUNDER, NO_VALID_ENTRY, fast_candidate, …) never leak into
templates or messages: every screen reads display names from here. Strategy definitions and
display names come dynamically from `src/strategy_registry.py` (`config/strategies/*.json`).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from src.strategy_registry import (
    EXTERNAL_STRATEGY_ID,
    all_strategies,
    default_cli_key,
    default_strategy_id,
    known_strategy_ids,
    resolve_strategy_id,
    strategy_choices,
    strategy_cli_key as _registry_cli_key,
    strategy_label as _registry_label,
    valid_strategy_ids,
)

STAGE_LABELS: Dict[str, str] = {
    "fast_blocked": "Descartada en FAST",
    "fast_candidate": "Candidata FAST",
    "deep_in_progress": "DEEP en curso",
    "deep_done": "DEEP completado",
    "technical_done": "Plan técnico disponible",
    "watchlist": "En Watchlist",
    "portfolio": "En Cartera",
    "exited": "Posición cerrada",
}

STAGE_COLORS: Dict[str, str] = {
    "fast_blocked": "none",
    "fast_candidate": "blue",
    "deep_in_progress": "amber",
    "deep_done": "blue",
    "technical_done": "blue",
    "watchlist": "blue",
    "portfolio": "green",
    "exited": "none",
}

DEEP_STAGE_LABELS: Dict[str, str] = {
    "collect": "Recogiendo documentos",
    "reading": "Leyendo informes SEC",
    "news": "Analizando noticias",
    "growth_bottom_up": "Estimando crecimiento (abajo arriba)",
    "growth_top_down": "Estimando crecimiento (sector)",
    "thesis": "Construyendo tesis",
    "antithesis": "Construyendo antítesis",
    "smell_test": "Prueba de coherencia",
    "write": "Redactando ficha",
    "done": "Completado",
}

ACTION_LABELS: Dict[str, str] = {
    "run_deep": "Analizar DEEP",
    "continue_deep": "Continuar DEEP",
    "review_deep": "Revisar DEEP",
    "run_technical": "Calcular análisis técnico",
    "investable": "Añadir a Cartera o Watchlist",
    "watchlist_or_technical": "Añadir a Watchlist o calcular análisis técnico",
    "monitor": "Seguimiento activo",
    "none": "Sin acción disponible",
}

REVIEW_KIND_LABELS: Dict[str, str] = {
    "none": "Al día",
    "price_only": "Solo ajuste de precio",
    "deep_required": "Requiere revisar DEEP",
}

THESIS_STATE_LABELS: Dict[str, str] = {
    "intacta": "Tesis intacta",
    "reforzada": "Tesis reforzada",
    "debilitada": "Tesis debilitada",
    "rota": "Tesis rota",
}

TASK_STATUS_LABELS: Dict[str, str] = {
    "running": "En curso",
    "done": "Completada",
    "error": "Error",
    "cancelled": "Cancelada",
}


def strategy_specs(include_inactive: bool = False) -> Tuple[Dict[str, Any], ...]:
    """Dynamic strategy spec dicts derived from `config/strategies/*.json`."""
    return tuple(s.as_dict() for s in all_strategies(include_inactive=include_inactive))


def __getattr__(name: str) -> Any:
    """Dynamic compatibility accessors so legacy imports always reflect live `config/strategies/*.json`."""
    if name == "STRATEGY_SPECS":
        return strategy_specs()
    if name == "VALID_STRATEGIES":
        return valid_strategy_ids()
    if name == "CLI_KEY_BY_STRATEGY":
        return {s.strategy_id: s.cli_key for s in all_strategies(include_inactive=True)}
    if name == "STRATEGY_BY_CLI_KEY":
        out: Dict[str, str] = {}
        for s in all_strategies(include_inactive=True):
            for a in s.aliases:
                out[a] = s.strategy_id
        return out
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def strategy_label(strategy_id: Optional[str], conn: Any = None) -> str:
    """User-facing Spanish name of a strategy (reads `config/strategies/*.json` -> SQLite registry)."""
    return _registry_label(strategy_id, conn=conn)


def strategy_cli_key(strategy_id: Optional[str]) -> str:
    """Canonical CLI key (`value-investing`, `mid-large`, `small`, …) for any strategy id or alias."""
    return _registry_cli_key(strategy_id)


def normalize_strategy_id(raw: Optional[str], allow_external: bool = True) -> str:
    """Normalizes any strategy alias into its canonical uppercase ID."""
    return resolve_strategy_id(raw, allow_external=allow_external)


def stage_label(stage: Optional[str]) -> str:
    return STAGE_LABELS.get(str(stage or ""), str(stage or "—"))


def stage_color(stage: Optional[str]) -> str:
    return STAGE_COLORS.get(str(stage or ""), "none")


def action_label(action: Optional[str]) -> str:
    return ACTION_LABELS.get(str(action or ""), str(action or "—"))


def review_kind_label(kind: Optional[str]) -> str:
    return REVIEW_KIND_LABELS.get(str(kind or ""), str(kind or "—"))


__all__ = [
    "ACTION_LABELS",
    "DEEP_STAGE_LABELS",
    "EXTERNAL_STRATEGY_ID",
    "REVIEW_KIND_LABELS",
    "STAGE_COLORS",
    "STAGE_LABELS",
    "TASK_STATUS_LABELS",
    "THESIS_STATE_LABELS",
    "action_label",
    "all_strategies",
    "default_cli_key",
    "default_strategy_id",
    "known_strategy_ids",
    "normalize_strategy_id",
    "review_kind_label",
    "stage_color",
    "stage_label",
    "strategy_choices",
    "strategy_cli_key",
    "strategy_label",
    "strategy_specs",
    "valid_strategy_ids",
]
