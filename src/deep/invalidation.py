"""Measurable rules that Python recomputes on new data: invalidation criteria and scenario signposts.

A rule is «metric · operator · threshold · consecutive periods», for example revenue_yoy < 0.03 for
2 quarters. The metric is one of the quarterly series of signals.series(). It is TRIGGERED when the
last `periods` values all meet the condition. An invalidation rule that triggers says the thesis may
be wrong; a signpost of the bear, base or bull scenario that triggers says the company is moving
towards that scenario. Every check is stored (`rule_check`), so the history is never lost.
"""
import json
import operator
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple


OPS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}
SCENARIOS = ("bear", "base", "bull")


def evaluate(rule: Dict[str, Any], points: List[Tuple[str, float]]) -> Tuple[str, List[Tuple[str, float]]]:
    last = points[: rule["periods"]]
    if len(last) < rule["periods"]:
        return "NO_DATA", last
    hit = all(OPS[rule["operator"]](v, rule["threshold"]) for _, v in last)
    return ("TRIGGERED" if hit else "OK"), last


def record(conn: sqlite3.Connection, rule_id: int, cutoff: str, status: str, last) -> None:
    """Stores the check of a rule at `cutoff`: one row per cutoff, so repeating an update with the same
    data adds nothing and the history keeps one result per date."""
    conn.execute("DELETE FROM rule_check WHERE rule_id=? AND cutoff=?", (rule_id, cutoff))
    conn.execute("INSERT INTO rule_check (rule_id, checked_at, cutoff, status, last_values) VALUES (?,?,?,?,?)",
                 (rule_id, datetime.now(timezone.utc).isoformat(timespec="microseconds"), cutoff, status, json.dumps(last)))


def heading(statuses: Dict[str, List[str]]) -> Optional[str]:
    """{scenario: [status of each signpost]} → the scenario with the largest share of triggered
    signposts; None if no signpost triggers or two scenarios tie."""
    share = {k: sum(s == "TRIGGERED" for s in v) / len(v) for k, v in statuses.items() if v}
    best = max(share.values(), default=0)
    top = [k for k, v in share.items() if v == best]
    return top[0] if best > 0 and len(top) == 1 else None

