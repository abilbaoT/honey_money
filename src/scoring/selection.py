"""FAST -> DEEP gate: quality and valuation combined, governed by strategy thresholds.

strategy["selection"]:
    min_quality         quality (after penalties) needed to pass safety gate
    quality_exponent    a in S = Q^a * V^(1-a) (geometric: a very expensive company is not saved by
                        being excellent, nor a weak one by being cheap; a = 1 is quality only)
    auto_threshold      combined >= auto_threshold passes automatically to DEEP (up to safety cap)
    manual_threshold    manual_threshold <= combined < auto_threshold is manually eligible in UI/CLI
    max_auto_companies  safety cap on automatic DEEP passes (e.g. during market crashes; overflow
                        remains manually eligible)

Safety guarantees (required for both auto and manual): survivor of filter and distress, complete
quality pillar coverage, quality >= min_quality, valuation score present, and not blocked by the
10-K contrast (src/scoring/contrast.py). Companies already in Portfolio or Watchlist are never
blocked from DEEP review (enforced in src/deep/run.py).
"""
import json
from typing import Any, Dict, List, Optional, Tuple


def combined(q: Optional[float], v: Optional[float], a: float) -> Optional[float]:
    if q is None or v is None:
        return None
    return round((max(q, 0.0) ** a) * (max(v, 0.0) ** (1.0 - a)), 2)


def selection_config(strategy_id: str) -> Dict[str, Any]:
    """The `selection` block of the strategy with that id (config/strategies/<file>.json): the only source of
    the gate thresholds."""
    from src.strategy_registry import get_strategy

    spec = get_strategy(strategy_id, include_inactive=True)
    if spec is not None and spec.config_path.is_file():
        return json.loads(spec.config_path.read_text(encoding="utf-8"))["selection"]
    raise KeyError(f"No hay configuración de FAST para la estrategia {strategy_id} en config/strategies/")


def gate_for(quality: Optional[float], comb: Optional[float], covered: bool, held: bool,
             sel: Dict[str, Any], auto_used: int) -> Tuple[str, int]:
    """The gate of one company, called in rank order (combined from high to low): 'auto' up to
    `max_auto_companies`, then 'manual'; 'manual' in the manual zone; 'blocked' otherwise or when a safety
    guarantee fails (`held`: 10-K contrast or entry veto). Returns (gate, automatic passes used so far)."""
    if held or not covered or quality is None or float(quality) < float(sel["min_quality"]) or comb is None:
        return "blocked", auto_used
    if float(comb) >= float(sel["auto_threshold"]):
        if auto_used < int(sel["max_auto_companies"]):
            return "auto", auto_used + 1
        return "manual", auto_used
    if float(comb) >= float(sel["manual_threshold"]):
        return "manual", auto_used
    return "blocked", auto_used


def select(companies: List[Dict[str, Any]], sel: Dict[str, Any],
           held: Optional[Dict[str, str]] = None) -> Dict[str, Dict[str, Any]]:
    """companies: [{"ticker", "quality", "valuation", "covered"}] (survivors); held: {ticker: reason}
    blocked by 10-K contrast. Returns {ticker: decision} with gate in {'auto', 'manual', 'blocked'}."""
    a = float(sel["quality_exponent"])
    qmin = float(sel["min_quality"])
    auto_t = float(sel["auto_threshold"])
    manual_t = float(sel["manual_threshold"])
    max_auto = int(sel["max_auto_companies"])

    out: Dict[str, Dict[str, Any]] = {}
    eligible: List[tuple] = []
    quality = {c["ticker"]: c["quality"] for c in companies}
    for c in companies:
        s = combined(c["quality"], c["valuation"], a)
        why: List[str] = []
        if not c["covered"]:
            why.append("quality coverage incomplete (a pillar without enough data)")
        if c["quality"] is None or c["quality"] < qmin:
            why.append(f"quality {c['quality']} < {qmin:g}")
        if c["valuation"] is None:
            why.append("valuation not computable: enterprise value <= 0"
                       if c.get("valuation_reason") == "nonpositive_enterprise_value" else "no valuation score")
        if held and c["ticker"] in held:
            why.append(held[c["ticker"]])
        out[c["ticker"]] = {
            "combined": s,
            "rank": None,
            "selected": False,
            "gate": "blocked",
            "reason": "; ".join(why),
        }
        if not why:
            eligible.append((s, c["ticker"]))

    eligible.sort(key=lambda x: (-x[0], x[1]))
    auto_count = 0
    for rank, (s, t) in enumerate(eligible, 1):
        d = out[t]
        d["rank"] = rank
        gate, auto_count = gate_for(quality[t], s, True, False, sel, auto_count)   # guarantees already checked
        d["gate"], d["selected"] = gate, gate == "auto"
        if gate == "auto":
            d["reason"] = f"rank {rank}: auto DEEP (combined {s:.2f} >= {auto_t:g})"
        elif s >= auto_t:
            d["reason"] = (f"rank {rank}: combined {s:.2f} >= {auto_t:g}, capped at top {max_auto} auto "
                           "(eligible manually)")
        elif gate == "manual":
            d["reason"] = f"rank {rank}: eligible manually ({manual_t:g} <= {s:.2f} < {auto_t:g})"
        else:
            d["reason"] = f"rank {rank}: combined {s:.2f} < {manual_t:g} (blocked for new DEEP)"
    return out
