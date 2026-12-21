"""The numbers the score of a strategy reads, computed for one company of the catalog (in the workers).

An input is named in the strategy as
    {"metric": "<catalog metric>"}                                   a value of the catalog
    {"series": "<catalog annual series>", "aggregate": "<name>",     a series of fiscal years made one number
     "base": "<catalog annual series>", "params": {...}}             (src/scoring/aggregate.py)
Every input of the quality, the penalties and the valuation is computed for every company that passes the
hygiene of the strategy: they are the comparison group of the percentiles and of the price regression.
"""
from typing import Any, Dict, Iterable, Tuple

from src.financials.catalog import NOT_COMPUTABLE, OK
from src.scoring.aggregate import AGGREGATES

Input = Tuple[Any, str, str]  # (value, catalog status, note)
PROFITABLE_INPUT = "valuation:profitable"


def specs(strategy: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """{input id: spec} of a strategy (quality metrics, penalties with an input, valuation)."""
    out: Dict[str, Dict[str, Any]] = {}
    for pillar in strategy["quality"]["pillars"].values():
        for mid, m in pillar["metrics"].items():
            out[mid] = m["input"]
    for p in strategy.get("penalties", {}).get("rules", []):
        if "input" in p:
            out[f"penalty:{p['id']}"] = p["input"]
    val = strategy["valuation"]
    for yid, y in val["yields"].items():
        out[f"yield:{yid}"] = {"metric": y["metric"]}
        if "implied_return" in y:
            out[f"yield:{yid}:growth"] = {"metric": y["implied_return"]["growth"]}
    if "ev_floor_to_market_cap" in val:
        out["valuation:enterprise_value"] = {"metric": "enterprise_value"}
        out["valuation:market_cap"] = {"metric": "market_cap"}
    if "profitable_peer_metric" in val:
        out[PROFITABLE_INPUT] = {"metric": val["profitable_peer_metric"]}
    rel = val.get("relative")
    if rel:
        out["relative:multiple"] = {"metric": rel["multiple"]}
    return out


def is_profitable(inputs: Dict[str, Any]) -> bool:
    """True when the strategy's profitability metric (valuation.profitable_peer_metric) is above zero:
    the peers of the vProf, live (src/scoring/valuation.py) and in the weekly study (src/study/weekly.py)."""
    pair = inputs.get(PROFITABLE_INPUT)
    return bool(pair) and pair[0] is not None and float(pair[0]) > 0.0


def catalog_names(spec: Dict[str, Any]) -> Iterable[str]:
    for key in ("metric", "series", "base"):
        if key in spec:
            yield spec[key]


def compute(c, spec: Dict[str, Any], recency: Dict[str, Any]) -> Input:
    if "metric" in spec:
        v = c.get(spec["metric"])
        return (v.value if v.ok else None, v.status, v.note)
    v = c.get(spec["series"])
    if not v.ok:
        return (None, v.status, v.note)
    kwargs = dict(spec.get("params", {}))
    if "base" in spec:
        b = c.get(spec["base"])
        if not b.ok:
            return (None, b.status, b.note)
        kwargs["base"] = b.value
    value, note = AGGREGATES[spec["aggregate"]](v.value, recency, **kwargs)
    return (value, OK if value is not None else NOT_COMPUTABLE, note)


def compute_all(c, strategy_specs: Dict[str, Dict[str, Any]], recency: Dict[str, Any]) -> Dict[str, Input]:
    return {k: compute(c, s, recency) for k, s in strategy_specs.items()}
