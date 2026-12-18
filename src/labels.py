"""Single source of truth for user-facing Spanish labels across the entire app.

Internal identifiers (MID_LARGE_COMPOUNDER, NO_VALID_ENTRY, fast_candidate, …) never leak into
templates or messages: every screen reads display names from here. Strategy definitions and
display names come dynamically from `src/strategy_registry.py` (`config/strategies/*.json`).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from src import i18n
from src.contracts import (
    normalize_bias,
    normalize_confidence,
    normalize_reconcile_verdict,
    normalize_resolution,
    normalize_slowdown_verdict,
    normalize_succession_kind,
    normalize_thesis_state,
)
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

THESIS_STATE_WORDS: Dict[str, str] = {
    "intact": "intacta",
    "strengthened": "reforzada",
    "weakened": "debilitada",
    "broken": "rota",
}

SUCCESSION_KIND_LABELS: Dict[str, str] = {
    "orderly": "ordenada",
    "mixed": "mixta",
    "abrupt": "brusca",
}

THESIS_STATE_LABELS: Dict[str, str] = {
    "intact": "Tesis intacta",
    "strengthened": "Tesis reforzada",
    "weakened": "Tesis debilitada",
    "broken": "Tesis rota",
}

CONFIDENCE_LABELS: Dict[str, str] = {
    "high": "Alta",
    "medium": "Media",
    "low": "Baja",
}

RECONCILE_VERDICT_LABELS: Dict[str, str] = {
    "improved": "Mejora",
    "no_material_change": "Sin cambios materiales",
    "deteriorated": "Deterioro",
    "criteria_change": "Cambio de criterio",
}

PROJECTION_BIAS_LABELS: Dict[str, str] = {
    "optimistic": "optimista",
    "conservative": "prudente",
    "in_line": "en línea",
}

OBJECTION_RESOLUTION_LABELS: Dict[str, str] = {
    "rebutted": "respondida",
    "risk": "riesgo que vigilar",
    "bear": "al escenario bajista",
}

SLOWDOWN_VERDICT_LABELS: Dict[str, str] = {
    "temporary": "temporal",
    "uncertain": "incierto",
    "structural": "estructural",
}

TASK_STATUS_LABELS: Dict[str, str] = {
    "running": "En curso",
    "done": "Completada",
    "error": "Error",
    "cancelled": "Cancelada",
}

RISK_LEVEL_LABELS: Dict[str, str] = {
    "bajo": "bajo",
    "moderado": "moderado",
    "alto": "alto",
    "sin_dato": "sin dato",
}
_RISK_LEVEL_ALIASES: Dict[str, str] = {
    "low": "bajo",
    "moderate": "moderado",
    "medium": "moderado",
    "high": "alto",
    "no_data": "sin_dato",
    "no data": "sin_dato",
}


def strategy_specs(include_inactive: bool = False) -> Tuple[Dict[str, Any], ...]:
    """Dynamic strategy spec dicts derived from `config/strategies/*.json`."""
    return tuple(s.as_dict() for s in all_strategies(include_inactive=include_inactive))


def strategy_label(strategy_id: Optional[str], conn: Any = None) -> str:
    """User-facing Spanish name of a strategy (reads `config/strategies/*.json` -> SQLite registry)."""
    return _registry_label(strategy_id, conn=conn)


def strategy_cli_key(strategy_id: Optional[str]) -> str:
    """Canonical CLI key (`value-investing`, `mid-large`, `small`, …) for any strategy id or alias."""
    return _registry_cli_key(strategy_id)


def normalize_strategy_id(raw: Optional[str], allow_external: bool = True) -> str:
    """Normalizes any strategy alias into its canonical uppercase ID."""
    return resolve_strategy_id(raw, allow_external=allow_external)


def stage_label(stage: Optional[str], lang: Optional[str] = None) -> str:
    code = str(stage or "")
    return i18n.t(f"labels.stage.{code}", lang=lang, default=STAGE_LABELS.get(code, code or "—"))


def stage_color(stage: Optional[str]) -> str:
    return STAGE_COLORS.get(str(stage or ""), "none")


def risk_level_label(level: Optional[str], lang: Optional[str] = None) -> str:
    raw = str(level or "").strip().lower()
    if not raw:
        return "—"
    code = _RISK_LEVEL_ALIASES.get(raw, raw)
    return i18n.t(f"labels.risk_level.{code}", lang=lang, default=RISK_LEVEL_LABELS.get(code, str(level)))


def deep_stage_label(stage: Optional[str], lang: Optional[str] = None) -> str:
    code = str(stage or "")
    return i18n.t(f"labels.deep_stage.{code}", lang=lang, default=DEEP_STAGE_LABELS.get(code, code or "—"))


def task_status_label(status: Optional[str], lang: Optional[str] = None) -> str:
    code = str(status or "")
    return i18n.t(f"labels.task_status.{code}", lang=lang, default=TASK_STATUS_LABELS.get(code, code or "—"))


def action_label(action: Optional[str], lang: Optional[str] = None) -> str:
    code = str(action or "")
    return i18n.t(f"labels.action.{code}", lang=lang, default=ACTION_LABELS.get(code, code or "—"))


def review_kind_label(kind: Optional[str], lang: Optional[str] = None) -> str:
    code = str(kind or "")
    return i18n.t(f"labels.review_kind.{code}", lang=lang, default=REVIEW_KIND_LABELS.get(code, code or "—"))


def thesis_state_label(state: Optional[str], lang: Optional[str] = None) -> str:
    code = normalize_thesis_state(state, default="") or ""
    if not code:
        return str(state or "—")
    return i18n.t(f"labels.thesis_state.{code}", lang=lang, default=THESIS_STATE_LABELS.get(code, str(state or "—")))


def thesis_state_word(state: Optional[str], lang: Optional[str] = None) -> str:
    code = normalize_thesis_state(state, default="") or ""
    if not code:
        return str(state or "—")
    return i18n.t(f"labels.thesis_word.{code}", lang=lang, default=THESIS_STATE_WORDS.get(code, str(state or "—")))


def succession_kind_label(kind: Optional[str], lang: Optional[str] = None) -> str:
    code = normalize_succession_kind(kind, default="") or ""
    if not code:
        return str(kind or "—")
    return i18n.t(f"labels.succession_kind.{code}", lang=lang, default=SUCCESSION_KIND_LABELS.get(code, str(kind or "—")))


def confidence_label(level: Optional[str], lang: Optional[str] = None) -> str:
    code = normalize_confidence(level, default="") or ""
    if not code:
        return str(level or "—")
    return i18n.t(f"labels.confidence.{code}", lang=lang, default=CONFIDENCE_LABELS.get(code, str(level or "—")))


def reconcile_verdict_label(verdict: Optional[str], lang: Optional[str] = None) -> str:
    code = normalize_reconcile_verdict(verdict, default="") or ""
    if not code:
        return str(verdict or "—")
    return i18n.t(f"labels.reconcile_verdict.{code}", lang=lang, default=RECONCILE_VERDICT_LABELS.get(code, str(verdict or "—")))


def projection_bias_label(bias: Optional[str], lang: Optional[str] = None) -> str:
    code = normalize_bias(bias, default="") or ""
    if not code:
        return str(bias or "—")
    return i18n.t(f"labels.projection_bias.{code}", lang=lang, default=PROJECTION_BIAS_LABELS.get(code, str(bias or "—")))


def objection_resolution_label(resolution: Optional[str], lang: Optional[str] = None) -> str:
    code = normalize_resolution(resolution, default="") or ""
    if not code:
        return str(resolution or "—")
    return i18n.t(f"labels.objection_resolution.{code}", lang=lang, default=OBJECTION_RESOLUTION_LABELS.get(code, str(resolution or "—")))


def slowdown_verdict_label(verdict: Optional[str], lang: Optional[str] = None) -> str:
    code = normalize_slowdown_verdict(verdict, default="") or ""
    if not code:
        return str(verdict or "—")
    return i18n.t(f"labels.slowdown_verdict.{code}", lang=lang, default=SLOWDOWN_VERDICT_LABELS.get(code, str(verdict or "—")))


__all__ = [
    "ACTION_LABELS",
    "CONFIDENCE_LABELS",
    "DEEP_STAGE_LABELS",
    "EXTERNAL_STRATEGY_ID",
    "OBJECTION_RESOLUTION_LABELS",
    "PROJECTION_BIAS_LABELS",
    "RECONCILE_VERDICT_LABELS",
    "REVIEW_KIND_LABELS",
    "SLOWDOWN_VERDICT_LABELS",
    "STAGE_COLORS",
    "STAGE_LABELS",
    "TASK_STATUS_LABELS",
    "THESIS_STATE_LABELS",
    "action_label",
    "all_strategies",
    "confidence_label",
    "default_cli_key",
    "default_strategy_id",
    "known_strategy_ids",
    "normalize_strategy_id",
    "objection_resolution_label",
    "projection_bias_label",
    "reconcile_verdict_label",
    "review_kind_label",
    "slowdown_verdict_label",
    "stage_color",
    "stage_label",
    "strategy_choices",
    "strategy_cli_key",
    "strategy_label",
    "strategy_specs",
    "thesis_state_label",
    "valid_strategy_ids",
]
