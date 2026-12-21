"""The one rule engine of the filter: declarative rules of a strategy evaluated on the catalog of metrics.

A rule is a JSON node:

    {"id": "growth", "metric": "revenue_cagr_3y", "op": "GTE", "value": 0.10, "reason": "Rev CAGR 3Y < 10%"}
    {"id": "...", "all": [node, ...]}          every child passes
    {"id": "...", "any": [node, ...]}          at least one child passes
    {"id": "...", "not": node}
    {"id": "...", "if": node, "then": node, "else": node}
    {"id": "...", "by_profile": {"BIOTECH": node, "COMMODITY,CYCLICAL": node, "DEFAULT": node}}
                                               the node of the company's sector profile (null: no rule)

Operators: GT, GTE, LT, LTE, EQ, NEQ. A metric without value gives INSUFFICIENT_DATA (with its catalog status
in the reason), unless the rule says "if_missing": "fail" or "pass". "if_non_positive": "fail" fails the rule when
the metric is a growth that cannot be computed because its value or its base is <= 0 (the data exist: it is the
mandate, not missing data). Results: PASS, FAIL, INSUFFICIENT_DATA.

Transition zone (optional, numeric GT/GTE/LT/LTE rules): "transition": {"band": b, "factor_at_band": f}. A value
that misses the threshold by less than b passes, with a factor that goes from 1 at the threshold to f at the end
of the band; the score multiplies the quality by it, like a penalty (src/scoring/penalties.py).
"""
import operator
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List

from src.financials.catalog import NON_POSITIVE, NOT_COMPUTABLE

PASS, FAIL, INSUFFICIENT = "PASS", "FAIL", "INSUFFICIENT_DATA"
OPS: Dict[str, Callable[[Any, Any], bool]] = {
    "GT": operator.gt, "GTE": operator.ge, "LT": operator.lt, "LTE": operator.le, "EQ": operator.eq, "NEQ": operator.ne,
}
KINDS = ("metric", "all", "any", "not", "if", "by_profile")


class RuleError(ValueError):
    pass


@dataclass
class Outcome:
    status: str
    failed: List[str] = field(default_factory=list)        # reasons of the rules that failed
    missing: List[str] = field(default_factory=list)       # rules without data
    branches: List[str] = field(default_factory=list)      # ids of the "any" children that passed
    soft: List[List[Any]] = field(default_factory=list)    # [rule id, factor, reason] of the transition zones
    assumed: List[str] = field(default_factory=list)       # rules decided by "if_missing" (the value is missing)

    @property
    def passed(self) -> bool:
        return self.status == PASS


def _kind(node: Dict[str, Any], path: str) -> str:
    kinds = [k for k in KINDS if k in node]
    if len(kinds) != 1:
        raise RuleError(f"{path}: a rule needs exactly one of {KINDS}, got {sorted(node)}")
    return kinds[0]


def validate(node: Dict[str, Any], profiles: Iterable[str], path: str = "$") -> None:
    """Shape of a rule tree (the metric names are checked against the catalog by the strategy loader)."""
    if not isinstance(node, dict):
        raise RuleError(f"{path}: a rule must be an object")
    kind = _kind(node, path)
    here = f"{path}.{node.get('id', kind)}"
    if kind == "metric":
        if node.get("op") not in OPS:
            raise RuleError(f"{here}: unknown operator {node.get('op')!r}; use one of {sorted(OPS)}")
        if "value" not in node:
            raise RuleError(f"{here}: missing 'value'")
        if node.get("if_missing", "insufficient") not in ("insufficient", "fail", "pass"):
            raise RuleError(f"{here}: if_missing must be insufficient, fail or pass")
        if node.get("if_non_positive", "insufficient") not in ("insufficient", "fail"):
            raise RuleError(f"{here}: if_non_positive must be insufficient or fail")
        tr = node.get("transition")
        if tr is not None and (node["op"] not in ("GT", "GTE", "LT", "LTE") or set(tr) != {"band", "factor_at_band"}
                               or not tr["band"] > 0 or not 0 <= tr["factor_at_band"] <= 1):
            raise RuleError(f"{here}: transition needs a GT/GTE/LT/LTE rule and {{'band': > 0, 'factor_at_band': 0-1}}")
    elif kind in ("all", "any"):
        if not node[kind]:
            raise RuleError(f"{here}: empty '{kind}'")
        for i, child in enumerate(node[kind]):
            validate(child, profiles, f"{here}[{i}]")
    elif kind == "not":
        validate(node["not"], profiles, here)
    elif kind == "if":
        for part in ("then", "else"):
            if part not in node:
                raise RuleError(f"{here}: 'if' needs 'then' and 'else'")
            validate(node[part], profiles, f"{here}.{part}")
        validate(node["if"], profiles, f"{here}.if")
    else:
        keys = [k for key in node["by_profile"] for k in key.split(",")]
        unknown = set(keys) - set(profiles)
        if unknown or "DEFAULT" not in keys or len(keys) != len(set(keys)):
            raise RuleError(f"{here}: by_profile needs DEFAULT, known profiles and each profile once; unknown: {sorted(unknown)}")
        for name, child in node["by_profile"].items():
            if child is not None:
                validate(child, profiles, f"{here}.{name}")


def metrics_of(node: Dict[str, Any]) -> List[str]:
    """Catalog metrics a rule tree reads."""
    kind = _kind(node, "$")
    if kind == "metric":
        return [node["metric"]]
    if kind in ("all", "any"):
        return [m for child in node[kind] for m in metrics_of(child)]
    if kind == "not":
        return metrics_of(node["not"])
    if kind == "if":
        return metrics_of(node["if"]) + metrics_of(node["then"]) + metrics_of(node["else"])
    return [m for child in node["by_profile"].values() if child is not None for m in metrics_of(child)]


def evaluate(node: Dict[str, Any], company, profile: str) -> Outcome:
    """company: a catalog Company (src/financials/catalog.py); profile: its sector profile."""
    kind = _kind(node, "$")
    if kind == "metric":
        return _atomic(node, company)
    if kind == "not":
        inner = evaluate(node["not"], company, profile)
        if inner.status == INSUFFICIENT:
            return inner
        if inner.passed:
            return Outcome(FAIL, failed=[node.get("reason", f"NOT {node.get('id', '')}")], assumed=inner.assumed)
        return Outcome(PASS, assumed=inner.assumed)
    if kind == "if":
        cond = evaluate(node["if"], company, profile)
        if cond.status == INSUFFICIENT:
            return cond
        out = evaluate(node["then"] if cond.passed else node["else"], company, profile)
        if out.status == FAIL and cond.assumed:
            # the branch was chosen because a value is missing: that comes first, so no reason claims a value
            out.failed = cond.assumed + out.failed
        return out
    if kind == "by_profile":
        table = {k: child for key, child in node["by_profile"].items() for k in key.split(",")}
        branch = table.get(profile, table["DEFAULT"])
        return Outcome(PASS) if branch is None else evaluate(branch, company, profile)
    children = [evaluate(child, company, profile) for child in node[kind]]
    if kind == "all":
        failed = [r for c in children for r in c.failed]
        missing = [r for c in children for r in c.missing]
        branches = [b for c in children for b in c.branches]
        status = FAIL if failed else INSUFFICIENT if missing else PASS
        return Outcome(status, failed, missing, branches, [x for c in children for x in c.soft],
                       [a for c in children for a in c.assumed])
    ok = [(child, c) for child, c in zip(node[kind], children) if c.passed]
    if ok:
        best = min(ok, key=lambda oc: _product(oc[1].soft) * -1)   # the branch that passes with the least penalty
        return Outcome(PASS, branches=[best[0].get("id", "")] + best[1].branches, soft=best[1].soft,
                       assumed=best[1].assumed)
    if any(c.status == INSUFFICIENT for c in children):
        return Outcome(INSUFFICIENT, missing=[r for c in children for r in c.missing])
    return Outcome(FAIL, failed=[r for c in children for r in c.failed], assumed=[a for c in children for a in c.assumed])


def _atomic(node: Dict[str, Any], company) -> Outcome:
    v = company.get(node["metric"])
    reason = node.get("reason") or f"{node['metric']} {node['op']} {node['value']}"
    if not v.ok:
        how = node.get("if_missing", "insufficient")
        if node.get("if_non_positive") == "fail" and v.status == NOT_COMPUTABLE and v.note.startswith(NON_POSITIVE):
            how = "fail"
        why = f"{reason} ({node['metric']}: {v.status})"
        if how == "pass":
            return Outcome(PASS, assumed=[why])
        if how == "fail":
            return Outcome(FAIL, failed=[why], assumed=[why])
        return Outcome(INSUFFICIENT, missing=[f"{node['metric']} missing ({v.status}: {v.note})"[:240]])
    if OPS[node["op"]](v.value, node["value"]):
        return Outcome(PASS)
    tr = node.get("transition")
    if tr and isinstance(v.value, (int, float)):
        gap = abs(v.value - node["value"])
        if gap < tr["band"]:
            f = 1.0 - (1.0 - tr["factor_at_band"]) * gap / tr["band"]
            return Outcome(PASS, soft=[[node.get("id", node["metric"]), round(f, 4),
                                        f"{reason} ({node['metric']} {v.value:.4g}, in the transition zone)"]])
    return Outcome(FAIL, failed=[reason])


def _product(soft) -> float:
    out = 1.0
    for _, f, _ in soft:
        out *= f
    return out
