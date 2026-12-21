"""The user's own choices from the Ajustes page.

config/ keeps the defaults (versioned in git). A value saved here overrides one default for this
installation only: it lives in the `user_setting` table of data/federales.db, outside git, so a
`git pull` never clashes with it. The config loaders (`src/<module>/config.py`) merge these
overrides through `apply()`, so the rest of the code keeps reading its config as before.
"""
import copy
import json
import math
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from src import i18n
from src.db import db_path
from src.paths import config_dir
from src.strategy_registry import all_strategies, valid_strategy_ids


def _strategy_weight_meta() -> tuple[str, str]:
    specs = all_strategies()
    names = [s.display_name for s in specs]
    if not names:
        return (
            i18n.choose("Reparto base entre estrategias", "Base allocation across strategies"),
            i18n.choose("Porcentajes objetivo por estrategia (deben sumar 100 %).", "Target percentages per strategy (must sum to 100%)."),
        )
    joined_slash = " / ".join(names)
    conj = i18n.choose(" y ", " and ")
    joined_comma = ", ".join(names[:-1]) + f"{conj}{names[-1]}" if len(names) > 1 else names[0]
    return (
        i18n.choose(
            f"Reparto base entre estrategias ({joined_slash})",
            f"Base allocation across strategies ({joined_slash})",
        ),
        i18n.choose(
            f"Porcentajes objetivo entre {joined_comma} (deben sumar 100 %).",
            f"Target percentages across {joined_comma} (must sum to 100%).",
        ),
    )


def no_llm_blind_spots(lang: Optional[str] = None) -> List[str]:
    if i18n.active_lang(lang) == "en":
        return [
            "Concentration in a single product, customer or patent, and their expiration dates.",
            "Dependence on regulation or public funding (healthcare, education…), direct/MLM selling, fads and temporary demand spikes.",
            "What changed in the 10-K risk factors: text change share is measured, not what it says.",
            "What 8-K filings disclose: executive turnover, litigation, deals or restructurings.",
            "One-off expenses or income (starting margin is not adjusted) and whether management delivers on prior guidance.",
            "Competitive moat, thesis/antithesis reasoning, and news sentiment.",
        ]
    return list(NO_LLM_BLIND_SPOTS)


_EN_SETTING_META: Dict[str, Dict[str, Any]] = {
    "cash_eur": {
        "group": "Your portfolio",
        "label": "Available cash (€)",
        "help": "Cash available to invest. Counted in total capital: position weights and concentration are measured on stocks + cash.",
    },
    "deep_llm_mode": {
        "group": "DEEP analysis",
        "label": "Default analysis mode",
        "help": "Choose whether new runs use your LLM coding assistant or run in mechanical mode (Python only, P25/P50/P75 base-rate scenarios, low reliability).",
        "choices": {
            "skill": "With LLM, answered by your coding assistant (request queue)",
            "none": "Mechanical (no LLM): base-rate scenarios in Python (low reliability)",
        },
    },
    "deep_agent": {
        "group": "DEEP analysis",
        "label": "LLM assistant answering requests",
        "help": "Uses your own subscription, never a paid API: the app launches it automatically when DEEP, Macro or Technical requests LLM input (config/llm_agent.json).",
    },
    "allocation.base_weights": {
        "group": "Strategy allocation",
    },
    "new_money.default_target_position_weight": {
        "group": "Weights & concentration",
        "label": "Target weight per company",
        "help": "Default position size used by the New Money Assistant unless overridden for a specific company.",
    },
    "risk.position_weight_amber": {
        "group": "Weights & concentration",
        "label": "Company weight alert (amber)",
    },
    "risk.position_weight_red": {
        "group": "Weights & concentration",
        "label": "Company weight alert (red)",
    },
    "risk.sector_weight_alert": {
        "group": "Weights & concentration",
        "label": "Sector weight alert",
    },
    "planning.default_tranches_pct": {
        "group": "Entry tranches",
        "label": "Tranches in normal market",
        "help": "Enter two or three positive percentages adding up to 100%.",
    },
    "macro_auto_prudent_tranches": {
        "group": "Entry tranches",
        "label": "Switch to prudent tranches on Macro alert",
        "help": "Macro never changes your settings: it only selects which of your two tranche splits applies.",
        "choices": {"on": "Yes, automatically", "off": "No, always use standard tranches"},
    },
    "planning.stressed_tranches_pct": {
        "group": "Entry tranches",
        "label": "Tranches under market stress",
        "help": "Enter three positive percentages adding up to 100% for prudent entries.",
    },
    "dividends.default_withholding_rate": {
        "group": "Dividends & trades",
        "label": "Dividend withholding tax",
    },
    "trades.default_commission_eur": {
        "group": "Dividends & trades",
        "label": "Default commission per trade (€)",
        "help": "Applied automatically when recording buys or sells (converted using the trade's EUR/USD rate).",
    },
    "trades.price_tolerance_pct": {
        "group": "Dividends & trades",
        "label": "Warn if trade price deviates from close by more than",
        "help": "When logging a buy or sell, the price is checked against that day's close and asks for confirmation if farther away.",
    },
    "triggers.market_relative.drawdown_since_deep_pct": {
        "group": "«Review DEEP» alerts",
        "label": "Lagging S&P 500 since last DEEP",
    },
    "triggers.market_relative.drawdown_30d_pct": {
        "group": "«Review DEEP» alerts",
        "label": "Lagging S&P 500 over 30 days",
    },
    "triggers.freshness.portfolio_max_days": {
        "group": "«Review DEEP» alerts",
        "label": "Analysis freshness in Portfolio (days)",
    },
    "triggers.freshness.watchlist_max_days": {
        "group": "«Review DEEP» alerts",
        "label": "Analysis freshness in Watchlist (days)",
    },
}

LLM_MODES = {
    "skill": "Con LLM, respondido por el asistente de código (cola de peticiones)",
    "none": "Mecánico (sin LLM): escenarios por tasas base en Python (fiabilidad baja)",
}

# The assistants of the user's subscription that can answer the DEEP queue (config/llm_agent.json).
_AGENT_CFG = json.loads((config_dir() / "llm_agent.json").read_text(encoding="utf-8"))
LLM_AGENTS = {k: v["label"] for k, v in _AGENT_CFG["agents"].items()}
_EN_SETTING_META["deep_agent"]["choices"] = {
    k: v.get("label_en") or re.sub(r"\(suscripción de ([^)]+)\)", r"(\1 subscription)", v["label"])
    for k, v in _AGENT_CFG["agents"].items()
}

# What only the reading of the documents by an LLM finds: shown wherever the mode without LLM is
# chosen or its basic sheet is read. (Form 4 insider trades and how much of the 10-K risk text
# changed are computed in Python and stay available.)
NO_LLM_BLIND_SPOTS = [
    "Concentración en un producto, un cliente o una patente, y sus vencimientos.",
    "Dependencia de la regulación o de dinero público (sanidad, educación…), venta directa o multinivel, modas y picos puntuales de demanda.",
    "Qué ha cambiado en los factores de riesgo del 10-K: se mide cuánto texto cambia, no qué dice.",
    "Lo que cuentan los 8-K: relevos en la dirección, litigios, acuerdos o reestructuraciones.",
    "Gastos e ingresos extraordinarios (el margen de partida no se limpia) y si la dirección cumple lo que anuncia.",
    "La ventaja competitiva, la tesis y su antítesis, y el tono de las noticias.",
]

# key -> where its default lives (config file and dotted path; None = no default in config/), how it
# is shown and its limits. kind: money (€), pct (fraction shown as %), days, choice, tranches.
SETTINGS: List[Dict[str, Any]] = [
    {"key": "ui_language", "group": "Interfaz", "label": "Idioma de la aplicación", "kind": "choice",
     "choices": i18n.LANGUAGE_CHOICES, "default": i18n.DEFAULT_LANG,
     "help": "Cambia el idioma de los menús, etiquetas y formato numérico. Las fichas ya guardadas en la base de datos conservan el idioma en que se generaron."},
    {"key": "cash_eur", "group": "Tu cartera", "label": "Liquidez disponible (€)", "kind": "money",
     "default": 0.0, "min": 0.0, "max": 1e9,
     "help": "Efectivo que tienes para invertir. Cuenta en el capital total: los pesos y la concentración se miden sobre acciones + liquidez."},
    {"key": "deep_llm_mode", "group": "Análisis DEEP", "label": "Modo de análisis por defecto", "kind": "choice",
     "choices": LLM_MODES, "default": None,
     "help": "Decide si las ejecuciones nuevas usan el asistente LLM o trabajan en modo mecánico (solo Python, con escenarios de tasas base P25/P50/P75 y fiabilidad baja)."},
    {"key": "deep_agent", "group": "Análisis DEEP", "label": "Asistente LLM que contesta las peticiones", "kind": "choice",
     "choices": LLM_AGENTS, "default": _AGENT_CFG["default_agent"],
     "help": "Se usa tu suscripción, nunca una API de pago: la app lo lanza sola cuando DEEP, Macro o Técnico piden el LLM. Modelo barato para lecturas y noticias y uno mejor para el resto (config/llm_agent.json)."},
    {"key": "allocation.base_weights", "file": "macro", "group": "Reparto entre estrategias",
     "label": "Reparto base entre estrategias (Value / Compounders / Small Caps)", "kind": "strategy_weights",
     "help": "Porcentajes objetivo entre Value Investing, Compounders y Small Caps (deben sumar 100 %)."},
    {"key": "new_money.default_target_position_weight", "file": "portfolio", "group": "Pesos y concentración",
     "label": "Peso objetivo por empresa", "kind": "pct", "min": 0.01, "max": 0.50,
     "help": "Tamaño de posición que el Asistente de dinero nuevo usa si no fijas otro para esa empresa."},
    {"key": "risk.position_weight_amber", "file": "portfolio", "group": "Pesos y concentración",
     "label": "Aviso de peso por empresa (amarillo)", "kind": "pct", "min": 0.01, "max": 1.0, "help": ""},
    {"key": "risk.position_weight_red", "file": "portfolio", "group": "Pesos y concentración",
     "label": "Aviso de peso por empresa (rojo)", "kind": "pct", "min": 0.01, "max": 1.0, "help": ""},
    {"key": "risk.sector_weight_alert", "file": "portfolio", "group": "Pesos y concentración",
     "label": "Aviso de peso por sector", "kind": "pct", "min": 0.05, "max": 1.0, "help": ""},
    {"key": "planning.default_tranches_pct", "file": "technical", "group": "Tramos de entrada",
     "label": "Tramos en mercado normal", "kind": "tranches",
     "help": "Indica dos o tres porcentajes positivos que sumen 100 %."},
    {"key": "macro_auto_prudent_tranches", "group": "Tramos de entrada",
     "label": "Pasar a los tramos prudentes con aviso Macro", "kind": "choice",
     "choices": {"on": "Sí, automáticamente", "off": "No, usar siempre los tramos habituales"}, "default": "on",
     "help": "Macro nunca cambia tus ajustes: solo elige cuál de tus dos repartos de tramos se usa."},
    {"key": "planning.stressed_tranches_pct", "file": "technical", "group": "Tramos de entrada",
     "label": "Tramos con tensión en el mercado", "kind": "tranches",
     "help": "Indica tres porcentajes positivos que sumen 100 % para las entradas prudentes."},
    {"key": "dividends.default_withholding_rate", "file": "portfolio", "group": "Dividendos y operaciones",
     "label": "Retención de dividendos", "kind": "pct", "min": 0.0, "max": 0.50, "help": ""},
    {"key": "trades.default_commission_eur", "file": "portfolio", "group": "Dividendos y operaciones",
     "label": "Comisión por defecto por operación (€)", "kind": "money", "min": 0.0, "max": 500.0,
     "help": "Se aplica automáticamente al registrar compras o ventas (convertida al tipo de cambio EUR/USD de la fecha)."},
    {"key": "trades.price_tolerance_pct", "file": "portfolio", "group": "Dividendos y operaciones",
     "label": "Aviso si el precio de una operación se aparta del cierre más de", "kind": "pct",
     "min": 0.01, "max": 0.50,
     "help": "Al registrar una compra o venta se compara el precio con el cierre de ese día y se pide confirmación si se aparta más."},
    {"key": "triggers.market_relative.drawdown_since_deep_pct", "file": "monitoring", "group": "Avisos «Revisar DEEP»",
     "label": "Peor que el S&P 500 desde el último DEEP", "kind": "pct", "min": 0.05, "max": 0.80, "help": ""},
    {"key": "triggers.market_relative.drawdown_30d_pct", "file": "monitoring", "group": "Avisos «Revisar DEEP»",
     "label": "Peor que el S&P 500 en 30 días", "kind": "pct", "min": 0.05, "max": 0.80, "help": ""},
    {"key": "triggers.freshness.portfolio_max_days", "file": "monitoring", "group": "Avisos «Revisar DEEP»",
     "label": "Caducidad del análisis en cartera (días)", "kind": "days", "min": 30, "max": 1095, "help": ""},
    {"key": "triggers.freshness.watchlist_max_days", "file": "monitoring", "group": "Avisos «Revisar DEEP»",
     "label": "Caducidad del análisis en Watchlist (días)", "kind": "days", "min": 30, "max": 1095, "help": ""},
]
_BY_KEY = {s["key"]: s for s in SETTINGS}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_STORED_CACHE: Optional[tuple] = None
# A page reads the settings thousands of times (every translated label asks for the language): the file is
# checked again at most every _RECHECK_S seconds. Saving here clears the cache at once.
_RECHECK_S = 0.5
_LAST_CHECK: Optional[tuple] = None   # (path, monotonic time of the last file check)


def _db_file_sig(p: Path) -> tuple:
    st = p.stat()
    wal = Path(f"{p}-wal")
    if wal.is_file():
        wst = wal.stat()
        return (str(p), st.st_mtime_ns, st.st_size, wst.st_mtime_ns, wst.st_size)
    return (str(p), st.st_mtime_ns, st.st_size, 0, 0)


def stored() -> Dict[str, Any]:
    """Saved overrides {key: value}; empty when the database or the table does not exist yet.
    Opens the database read-only so reading a config never creates or migrates it.
    Memoized by `(path, mtime, size, wal_mtime, wal_size)` to avoid opening dozens of connections per request."""
    global _STORED_CACHE, _LAST_CHECK
    p = db_path()
    now = time.monotonic()
    if (_STORED_CACHE is not None and _LAST_CHECK is not None and _LAST_CHECK[0] == str(p)
            and now - _LAST_CHECK[1] < _RECHECK_S):
        return dict(_STORED_CACHE[1])
    if not p.is_file():
        _STORED_CACHE = None
        return {}
    sig = _db_file_sig(p)
    _LAST_CHECK = (str(p), now)
    if _STORED_CACHE is not None and _STORED_CACHE[0] == sig:
        return dict(_STORED_CACHE[1])
    try:
        conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=30)
        try:
            rows = conn.execute("SELECT key, value FROM user_setting").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    raw_map = {k: json.loads(v) for k, v in rows}
    data = {k: v for k, v in raw_map.items() if k in _BY_KEY}
    legacy = raw_map.get(LEGACY_COMMISSION_USD) if "trades.default_commission_eur" not in raw_map else None
    _STORED_CACHE = (sig, data, legacy)
    return dict(data)


LEGACY_COMMISSION_USD = "trades.default_commission_usd"


def confirm_commission_eur(conn: sqlite3.Connection, amount_eur: float) -> None:
    """The user confirms the default commission in EUR: it replaces the USD amount of an earlier version
    (also when the confirmed amount is zero, the default)."""
    val = validate("trades.default_commission_eur", amount_eur)
    conn.execute("DELETE FROM user_setting WHERE key=?", (LEGACY_COMMISSION_USD,))
    save(conn, {"trades.default_commission_eur": val})


def legacy_commission_usd() -> Optional[float]:
    """A default commission saved in USD by an earlier version and not yet confirmed in EUR: it keeps its
    currency (never copied as the same number of euros) until the user confirms the EUR preference."""
    stored()
    raw = _STORED_CACHE[2] if _STORED_CACHE is not None else None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) and val > 0 else None


i18n.register_persisted_lang_provider(lambda: stored().get("ui_language"))


def value(key: str) -> Any:
    """The user's saved value, or the default (config/ or the setting's own)."""
    saved = stored()
    return saved[key] if key in saved else _default(_BY_KEY[key])


def apply(file: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """`cfg` (the parsed config/<file>.json) with the user's overrides for that file."""
    saved = {k: v for k, v in stored().items() if _BY_KEY[k].get("file") == file}
    if not saved:
        return cfg
    out = copy.deepcopy(cfg)
    for key, val in saved.items():
        parts = key.split(".")
        node = out
        for p in parts[:-1]:
            node = node.setdefault(p, {})
        node[parts[-1]] = val
    return out


def validate(key: str, raw: Any) -> Any:
    """Parses one value as typed in the form (percentages in %, separators of either language)."""
    spec = _BY_KEY[key]
    kind = spec["kind"]
    if kind == "choice":
        if raw not in spec["choices"]:
            raise ValueError(i18n.choose(f"{_label(spec)}: opción no válida.", f"{_label(spec)}: invalid option."))
        return raw
    if kind == "strategy_weights":
        active_specs = all_strategies()
        active_ids = [s.strategy_id for s in active_specs]
        labels_by_id = {s.strategy_id: s.display_name for s in active_specs}
        lbl_txt, _ = _strategy_weight_meta()
        if isinstance(raw, dict):
            vals = [float(raw.get(k, 0.0)) for k in active_ids]
        else:
            parts = [p for p in str(raw).replace(";", "/").split("/") if p.strip()]
            vals = [_number(p, spec) / 100.0 for p in parts]
        n = len(active_ids)
        if (len(vals) != n or not all(math.isfinite(v) and v >= 0 for v in vals)
                or abs(sum(vals) - 1.0) > 0.001):
            order = " / ".join(labels_by_id[k] for k in active_ids)
            raise ValueError(i18n.choose(
                f"{lbl_txt}: escribe {n} porcentajes que sumen 100, uno por estrategia en este orden: {order}.",
                f"{lbl_txt}: enter {n} percentages adding up to 100, one per strategy in this order: {order}.",
            ))
        return {k: round(v, 4) for k, v in zip(active_ids, vals)}
    if kind == "tranches":
        parts = [p for p in str(raw).replace(";", "/").split("/") if p.strip()]
        vals = [_number(p, spec) / 100.0 for p in parts]
        # Keep existing three-part custom splits valid alongside the two-part normal plan.
        counts = (2, 3) if key == "planning.default_tranches_pct" else (3,)
        if len(vals) not in counts or not all(v > 0 for v in vals) or abs(sum(vals) - 1.0) > 0.001:
            meta = _EN_SETTING_META[key] if i18n.active_lang() == "en" else spec
            raise ValueError(f"{meta['label']}: {meta['help']}")
        return [round(v, 4) for v in vals]
    num = _number(raw, spec)
    if kind == "pct":
        num /= 100.0
    if kind == "days":
        num = int(round(num))
    if not (spec["min"] <= num <= spec["max"]):
        lo, hi = spec["min"], spec["max"]
        if kind == "pct":
            lo, hi = lo * 100, hi * 100
        raise ValueError(i18n.choose(f"{_label(spec)}: debe estar entre {lo:g} y {hi:g}.",
                                     f"{_label(spec)}: must be between {lo:g} and {hi:g}."))
    return round(num, 6) if kind == "pct" else num


def save(conn: sqlite3.Connection, values: Dict[str, Any]) -> List[str]:
    """Validates and stores the given values (already parsed by `validate`); a value equal to its
    default removes the override. Returns the keys changed."""
    changed = []
    for key, val in values.items():
        if val == _default(_BY_KEY[key]):
            cur = conn.execute("DELETE FROM user_setting WHERE key=?", (key,))
        else:
            cur = conn.execute(
                "INSERT INTO user_setting (key, value, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at "
                "WHERE user_setting.value != excluded.value",
                (key, json.dumps(val), _now()),
            )
        if cur.rowcount:
            changed.append(key)
    conn.commit()
    clear_caches()
    return changed


def reset(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM user_setting")
    conn.commit()
    clear_caches()


def rows() -> List[Dict[str, Any]]:
    """Every setting with its current value and default, for the Ajustes page."""
    saved = stored()
    is_en = i18n.active_lang() == "en"
    out = []
    for spec in SETTINGS:
        row_spec = dict(spec)
        default = _default(row_spec)
        val = saved.get(row_spec["key"], default)
        if row_spec["key"] == "ui_language":
            row_spec["group"] = i18n.t("settings.ui_language.group", default=row_spec["group"])
            row_spec["label"] = i18n.t("settings.ui_language.label", default=row_spec["label"])
            row_spec["help"] = i18n.t("settings.ui_language.help", default=row_spec["help"])
        elif is_en and row_spec["key"] in _EN_SETTING_META:
            meta = _EN_SETTING_META[row_spec["key"]]
            for fld in ("group", "label", "help", "choices"):
                if fld in meta:
                    row_spec[fld] = meta[fld]
        if row_spec["kind"] == "strategy_weights":
            row_spec["label"], row_spec["help"] = _strategy_weight_meta()
            active_ids = list(valid_strategy_ids())
            if isinstance(default, dict):
                default = {k: float(default.get(k, 0.0)) for k in active_ids}
            if isinstance(val, dict):
                val = {k: float(val.get(k, 0.0)) for k in active_ids}
        out.append({**row_spec, "value": val, "default": default,
                    "overridden": row_spec["key"] in saved})
    return out


def clear_caches() -> None:
    """Config loaders cache their file; drop those caches so a saved setting applies at once."""
    global _STORED_CACHE, _LAST_CHECK
    _STORED_CACHE = None
    _LAST_CHECK = None
    from src.macro import config as mac
    from src.monitoring import config as mon
    from src.portfolio import config as pf
    from src.technical import config as tech
    for loader in (mac.load, mon.load, pf.load, tech.load):
        loader.cache_clear()


def default(key: str) -> Any:
    return _default(_BY_KEY[key])


def _default(spec: Dict[str, Any]) -> Any:
    """The value without any user choice: config/ for most settings."""
    if spec["key"] == "deep_llm_mode":
        from src.deep.llm import env_or_config_backend
        return env_or_config_backend()
    if spec.get("file"):
        return _get_path(_load_default(spec["file"]), spec["key"])
    return spec.get("default")


def _load_default(file: str) -> Dict[str, Any]:
    from src.macro import config as mac
    from src.monitoring import config as mon
    from src.portfolio import config as pf
    from src.technical import config as tech
    path = {"macro": mac.CONFIG_PATH, "portfolio": pf.CONFIG_FILE, "technical": tech.CONFIG_PATH, "monitoring": mon.CONFIG_PATH}[file]
    return json.loads(path.read_text(encoding="utf-8"))


def _get_path(cfg: Dict[str, Any], key: str) -> Any:
    node: Any = cfg
    for p in key.split("."):
        node = node[p]
    return node


def _label(spec: Dict[str, Any]) -> str:
    if spec["kind"] == "strategy_weights":
        return _strategy_weight_meta()[0]
    if i18n.active_lang() == "en":
        return (_EN_SETTING_META.get(spec["key"]) or {}).get("label") or spec["label"]
    return spec["label"]


def parse_amount(raw: Any, label: str) -> float:
    """A trade or dividend amount typed in either language. Both separators: the last one is the decimal
    mark (1.234,56 or 1,234.56). A single separator followed by exactly three digits (1.234, 1,234) could be
    a thousands group or a decimal: refused with both readings instead of guessing."""
    s = str(raw).strip().replace("€", "").replace("$", "").replace(" ", "").replace("\u00a0", "")
    bad = ValueError(i18n.choose(f"{label}: «{raw}» no es un número.", f"{label}: «{raw}» is not a number."))
    if not re.fullmatch(r"[-+]?\d[\d.,]*", s):
        raise bad
    if "," in s and "." in s:
        dec = "," if s.rfind(",") > s.rfind(".") else "."
        s = s.replace("." if dec == "," else ",", "").replace(dec, ".")
    elif "," in s or "." in s:
        sep = "," if "," in s else "."
        if s.count(sep) > 1:
            if not re.fullmatch(rf"[-+]?\d{{1,3}}(\{sep}\d{{3}})+", s):
                raise bad
            s = s.replace(sep, "")
        elif re.fullmatch(rf"[-+]?[1-9]\d{{0,2}}\{sep}\d{{3}}", s):
            whole, frac = s.lstrip("+-").split(sep)
            raise ValueError(i18n.choose(
                f"{label}: «{raw}» es ambiguo: puede ser {whole}{frac} o {whole}{sep}{frac} con decimales. "
                f"Escribe {whole}{frac} si son miles o {whole}{sep}{frac}0 si son decimales.",
                f"{label}: «{raw}» is ambiguous: it may be {whole}{frac} or {whole}{sep}{frac} with decimals. "
                f"Type {whole}{frac} for thousands or {whole}{sep}{frac}0 for decimals.",
            ))
        else:
            s = s.replace(sep, ".")
    try:
        num = float(s)
    except ValueError:
        raise bad from None
    if not math.isfinite(num):
        raise bad
    return num


def _number(raw: Any, spec: Dict[str, Any]) -> float:
    """A finite number typed in either language: with both separators the last one is the decimal mark;
    with only one, a single group of three digits after it is a thousands separator only in the
    convention of the active language (ES `1.250` = 1250, EN `1,250` = 1250; otherwise a decimal)."""
    s = str(raw).strip().replace("%", "").replace("€", "").replace("$", "").replace(" ", "").replace(" ", "")
    bad = ValueError(i18n.choose(f"{_label(spec)}: «{raw}» no es un número.", f"{_label(spec)}: «{raw}» is not a number."))
    if not re.fullmatch(r"[-+]?\d[\d.,]*", s):
        raise bad
    if "," in s and "." in s:
        dec = "," if s.rfind(",") > s.rfind(".") else "."
        s = s.replace("." if dec == "," else ",", "").replace(dec, ".")
    elif "," in s or "." in s:
        sep = "," if "," in s else "."
        grouped = re.fullmatch(rf"[-+]?\d{{1,3}}(\{sep}\d{{3}})+", s)
        thousands = "," if i18n.active_lang() == "en" else "."
        if grouped and (s.count(sep) > 1 or sep == thousands):
            s = s.replace(sep, "")
        elif s.count(sep) > 1:
            raise bad
        else:
            s = s.replace(sep, ".")
    try:
        num = float(s)
    except ValueError:
        raise bad from None
    if not math.isfinite(num):
        raise bad
    return num
