"""A strategy: one JSON file (config/strategies/<name>.json) that defines every stage of FAST for it.

    hygiene     what is not analysed: sector profiles, foreign issuers, size range, required metrics
                (the companies that pass it are the universe of the strategy)
    mandate     the strategy's hard rules (src/screening/rules.py)
    quality     pillars of metrics (src/scoring/quality.py)
    penalties   multiplicative penalties of the quality (src/scoring/penalties.py)
    valuation   price ranking (src/scoring/valuation.py)
    selection   who goes to DEEP (src/scoring/selection.py)

The file is read and checked once: an unknown key (a parameter that would do nothing), a malformed rule or
a metric that is not in the catalog stops the run with a clear error. A strategy is named by its key
(mid-large, small) or by the path of its file, so a new strategy needs no code.
"""
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List

from src.financials.catalog import require
from src.screening import rules
from src.screening.sectors import industry_names, profile_names
from src import strategy_registry as _reg

from src.paths import config_dir

STRATEGIES_DIR = config_dir() / "strategies"
SCHEMA_VERSION = "3"
TOP_KEYS = {"strategy_id", "strategy_version", "schema_version", "description", "metadata", "hygiene", "mandate",
            "quality", "penalties", "valuation", "selection", "exit_monitoring", "use_deep_entry_veto"}
KEYS = {
    "metadata": {"display_name", "cli_key", "aliases", "short", "color", "benchmark", "macro_profile", "order", "active"},
    "hygiene": {"description", "exclude_profiles", "exclude_industries", "exclude_foreign_issuers", "market_cap_usd", "required_metrics",
                "exclude_sic_codes", "exclude_ciks", "exclude_sic_when"},
    "quality": {"description", "recency", "peers", "business_model", "min_pillar_coverage", "pillars"},
    "recency": {"period_weights", "transition_weights", "cagr_span_weights", "drawdown_decay_per_year", "drawdown_min_factor"},
    "peers": {"group_by", "min_group_size"},
    "business_model": {"capital_intensive_capex_to_revenue", "high_turnover_min"},
    "pillar": {"weight", "metrics"},
    "metric": {"weight", "input", "score", "missing"},
    "penalties": {"description", "floor", "lookback_years", "rules"},
    "valuation": {"description", "yields", "yields_weight", "relative", "ev_floor_to_market_cap", "profitable_peer_metric"},
    "relative": {"weight", "multiple", "drivers", "industry_dummies", "min_r2", "min_companies"},
    "selection": {"description", "min_quality", "quality_exponent", "auto_threshold", "manual_threshold", "max_auto_companies"},
    "exit_monitoring": {
        "description", "deterioration_mode", "combined_below",
        "deterioration_persist_runs", "quality_drop_from_entry", "agile_deterioration",
        "overextension_vprof_below", "overextension_sma_weeks",
        "overextension_step1_sma_weeks", "overextension_exit_split",
        "entry_tranche_expiry_weeks",
    },
}
SCORE_KEYS = {"absolute": {"normalization", "curve"}, "peer": {"normalization", "higher_is_better"},
              "blend": {"normalization", "curve", "higher_is_better", "absolute_weight"}}
GROUPS = ("industry", "business_model", "profile", "none")


class StrategyError(ValueError):
    pass


def path_of(name: str) -> Path:
    spec = _reg.get_strategy(name, include_inactive=True)
    if spec is not None and spec.config_path.is_file():
        return spec.config_path
    p = Path(name)
    if p.suffix == ".json" and p.is_file():
        return p.resolve()
    p_in_dir = STRATEGIES_DIR / name
    if p_in_dir.suffix == ".json" and p_in_dir.is_file():
        return p_in_dir.resolve()
    avail = sorted(s.cli_key for s in _reg.all_strategies(include_inactive=True))
    raise StrategyError(f"Unknown strategy {name!r}: use one of {avail} or the path of a strategy file")


def key_of(name: str) -> str:
    """Short name used in file names: the CLI key, or the file name of a strategy given by path."""
    spec = _reg.get_strategy(name, include_inactive=True)
    if spec is not None:
        return spec.cli_key
    return Path(name).stem.lower().replace("_", "-")


def _keys(d: Dict[str, Any], allowed: set, where: str, required: set = frozenset()) -> None:
    if not isinstance(d, dict):
        raise StrategyError(f"{where}: must be an object")
    unknown = set(d) - allowed
    if unknown:
        raise StrategyError(f"{where}: unknown keys {sorted(unknown)} (allowed: {sorted(allowed)})")
    lacking = set(required) - set(d)
    if lacking:
        raise StrategyError(f"{where}: missing {sorted(lacking)}")


def _input(spec: Dict[str, Any], where: str) -> None:
    from src.scoring.aggregate import AGGREGATES
    if "metric" in spec:
        _keys(spec, {"metric"}, where)
    else:
        _keys(spec, {"series", "aggregate", "base", "params"}, where, {"series", "aggregate"})
        if spec["aggregate"] not in AGGREGATES:
            raise StrategyError(f"{where}: unknown aggregate {spec['aggregate']!r}; use one of {sorted(AGGREGATES)}")


def _curve(points, where: str) -> None:
    if not points or any(len(p) != 2 for p in points) or [p[0] for p in points] != sorted(p[0] for p in points):
        raise StrategyError(f"{where}: a curve is a list of [x, score] points with increasing x")


def _check(d: Dict[str, Any], where: str) -> None:
    _keys(d, TOP_KEYS, where, TOP_KEYS - {"description", "metadata", "exit_monitoring", "use_deep_entry_veto"})
    if "metadata" in d:
        meta = d["metadata"]
        _keys(meta, KEYS["metadata"], f"{where} metadata")
        if "aliases" in meta and not (isinstance(meta["aliases"], list) and all(isinstance(x, str) for x in meta["aliases"])):
            raise StrategyError(f"{where} metadata.aliases: must be a list of strings")
        if "macro_profile" in meta and meta["macro_profile"] not in _reg.MACRO_PROFILES:
            raise StrategyError(f"{where} metadata.macro_profile: must be one of {_reg.MACRO_PROFILES}")
        if "order" in meta and (not isinstance(meta["order"], int) or isinstance(meta["order"], bool)):
            raise StrategyError(f"{where} metadata.order: must be an integer")
        if "active" in meta and not isinstance(meta["active"], bool):
            raise StrategyError(f"{where} metadata.active: must be a boolean")
    if "use_deep_entry_veto" in d and not isinstance(d["use_deep_entry_veto"], bool):
        raise StrategyError(f"{where}.use_deep_entry_veto: must be a boolean")
    if "exit_monitoring" in d:
        _keys(d["exit_monitoring"], KEYS["exit_monitoring"], f"{where} exit_monitoring")
    if str(d["schema_version"]) != SCHEMA_VERSION:
        raise StrategyError(f"{where}: schema_version {d['schema_version']!r}, expected {SCHEMA_VERSION!r}")
    hyg = d["hygiene"]
    _keys(hyg, KEYS["hygiene"], f"{where} hygiene")
    bad = set(hyg.get("exclude_profiles", [])) - set(profile_names())
    if bad:
        raise StrategyError(f"{where}: hygiene.exclude_profiles names unknown profiles {sorted(bad)}")
    bad_ind = set(hyg.get("exclude_industries", [])) - set(industry_names())
    if bad_ind:
        raise StrategyError(f"{where}: hygiene.exclude_industries names unknown industries {sorted(bad_ind)}")
    if "exclude_sic_codes" in hyg and not (isinstance(hyg["exclude_sic_codes"], list) and all(isinstance(x, str) for x in hyg["exclude_sic_codes"])):
        raise StrategyError(f"{where}: hygiene.exclude_sic_codes must be a list of SIC strings")
    if "exclude_ciks" in hyg and not (isinstance(hyg["exclude_ciks"], dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in hyg["exclude_ciks"].items())):
        raise StrategyError(f"{where}: hygiene.exclude_ciks must be an object mapping 10-digit CIK strings to reasons")
    for i, ex in enumerate(hyg.get("exclude_sic_when", [])):
        ew = f"{where} hygiene.exclude_sic_when[{i}]"
        _keys(ex, {"sic_codes", "sic_prefixes", "reason", "rule"}, ew, {"reason", "rule"})
        if not ex.get("sic_codes") and not ex.get("sic_prefixes"):
            raise StrategyError(f"{ew}: needs sic_codes or sic_prefixes")
        try:
            rules.validate(ex["rule"], profile_names(), ew)
        except rules.RuleError as e:
            raise StrategyError(f"{where}: {e}") from None
    try:
        rules.validate(d["mandate"], profile_names(), "mandate")
    except rules.RuleError as e:
        raise StrategyError(f"{where}: {e}") from None
    q = d["quality"]
    _keys(q, KEYS["quality"], f"{where} quality", KEYS["quality"] - {"description", "peers"})
    inputs = [m["input"] for p in q["pillars"].values() for m in p["metrics"].values()] + [
        r["input"] for r in d["penalties"]["rules"] if "input" in r]
    aggregates = {i.get("aggregate") for i in inputs}
    needed = {"period_weights", "transition_weights"} | (
        {"cagr_span_weights"} if "cagr_blend" in aggregates else set()) | (
        {"drawdown_decay_per_year", "drawdown_min_factor"} if "decayed_drawdown" in aggregates else set())
    _keys(q["recency"], needed, f"{where} quality.recency (cagr_span_weights only with the cagr_blend aggregate, the "
                                f"drawdown weights only with decayed_drawdown)", needed)
    relative = any(m["score"].get("normalization") in ("peer", "blend") for p in q["pillars"].values() for m in p["metrics"].values())
    if relative or "peers" in q:
        if not relative:
            raise StrategyError(f"{where}: quality.peers is only used by peer or blend normalizations; remove it")
        _keys(q.get("peers"), KEYS["peers"], f"{where} quality.peers", KEYS["peers"])
        if q["peers"]["group_by"] not in GROUPS:
            raise StrategyError(f"{where}: quality.peers.group_by must be one of {GROUPS}")
    _keys(q["business_model"], KEYS["business_model"], f"{where} quality.business_model", KEYS["business_model"])
    ids = set()
    for pid, p in q["pillars"].items():
        _keys(p, KEYS["pillar"], f"{where} pillar {pid}", KEYS["pillar"])
        for mid, m in p["metrics"].items():
            w = f"{where} metric {pid}.{mid}"
            if mid in ids:
                raise StrategyError(f"{w}: metric id used twice")
            ids.add(mid)
            _keys(m, KEYS["metric"], w, {"weight", "input", "score"})
            _input(m["input"], w)
            kind = m["score"].get("normalization")
            if kind not in SCORE_KEYS:
                raise StrategyError(f"{w}: normalization must be one of {sorted(SCORE_KEYS)}")
            _keys(m["score"], SCORE_KEYS[kind], w, SCORE_KEYS[kind])
            if "curve" in m["score"]:
                _curve(m["score"]["curve"], w)
            miss = m.get("missing", "reweight")
            if miss != "reweight" and not (isinstance(miss, dict) and "value" in miss and set(miss) <= {"value", "statuses"}):
                raise StrategyError(f"{w}: missing must be 'reweight' or {{'value': v, 'statuses': [...]}}")
    pen = d["penalties"]
    _keys(pen, KEYS["penalties"], f"{where} penalties", {"floor", "lookback_years", "rules"})
    from src.scoring.integrity import SIGNALS
    for r in pen["rules"]:
        w = f"{where} penalty {r.get('id')}"
        if "signal" in r:
            _keys(r, {"id", "signal", "factor"}, w, {"id", "signal", "factor"})
            if r["signal"] not in SIGNALS:
                raise StrategyError(f"{w}: unknown signal; use one of {SIGNALS}")
        elif "ramp" in r:
            _keys(r, {"id", "input", "ramp"}, w, {"id", "input", "ramp"})
            _keys(r["ramp"], {"from", "to", "factor_at_to"}, w, {"from", "to", "factor_at_to"})
            _input(r["input"], w)
        else:
            _keys(r, {"id", "input", "step"}, w, {"id", "input", "step"})
            _keys(r["step"], {"op", "value", "factor"}, w, {"op", "value", "factor"})
            _input(r["input"], w)
    val = d["valuation"]
    req_val = {"yields", "yields_weight"} if "relative" in val else {"yields"}
    _keys(val, KEYS["valuation"], f"{where} valuation", req_val)
    for yid, y in val["yields"].items():
        _keys(y, {"metric", "weight", "required_return", "implied_return"}, f"{where} yield {yid}", {"metric", "weight"})
        if "implied_return" in y:
            keys = {"growth", "terminal_growth", "fade_years", "max_growth"}
            _keys(y["implied_return"], keys, f"{where} yield {yid}.implied_return", keys)
            if "ev_floor_to_market_cap" not in val:
                raise StrategyError(f"{where} yield {yid}: implied_return needs valuation.ev_floor_to_market_cap")
        if "required_return" in y and (not isinstance(y["required_return"], (int, float)) or y["required_return"] <= 0):
            raise StrategyError(f"{where} yield {yid}: required_return must be a positive number")
    if "relative" in val:
        rel = val["relative"]
        _keys(rel, KEYS["relative"], f"{where} valuation.relative", KEYS["relative"] - {"industry_dummies"})
        bad = [x for x in rel["drivers"] if x != "quality" and x not in ids]
        if bad:
            raise StrategyError(f"{where}: valuation.relative.drivers must be 'quality' or quality metric ids; unknown {bad}")
    sel = d["selection"]
    _keys(sel, KEYS["selection"], f"{where} selection", KEYS["selection"] - {"description"})
    if not (0 <= sel["manual_threshold"] <= sel["auto_threshold"] <= 100):
        raise StrategyError(f"{where} selection: require 0 <= manual_threshold <= auto_threshold <= 100")
    if int(sel["max_auto_companies"]) < 1:
        raise StrategyError(f"{where} selection: max_auto_companies must be >= 1")


@lru_cache(maxsize=None)
def load(name: str) -> Dict[str, Any]:
    path = path_of(name)
    data = json.loads(path.read_text(encoding="utf-8"))
    where = f"Strategy {path.name}"
    _check(data, where)
    require(metric_names(data), where)
    return data


_reg.register_cache_clear(load.cache_clear)


def metric_names(data: Dict[str, Any]) -> List[str]:
    """Catalog metrics the strategy reads."""
    from src.scoring.inputs import catalog_names, specs
    names = set(rules.metrics_of(data["mandate"])) | set(data["hygiene"].get("required_metrics", []))
    for ex in data["hygiene"].get("exclude_sic_when", []):
        names.update(rules.metrics_of(ex["rule"]))
    for spec in specs(data).values():
        names.update(catalog_names(spec))
    return sorted(names)
