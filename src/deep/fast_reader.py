"""Read the result of one FAST run as DEEP's input.

Opens <run_dir>/company_scores.json (written by `honey_money score`) and returns, per company that
survived the filter, its two scores (quality with its pillars and penalties, and valuation), its
classification and its DEEP selection exactly as FAST wrote them. Nothing is recalculated, defaulted or
repaired; only runs written before the gate existed get it from the single gate rule (src/scoring/selection.py).
"""
import json
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Dict, Mapping, Optional, Tuple

from src.scoring.selection import gate_for, selection_config


@dataclass(frozen=True)
class FastCompanyResult:
    cik: str
    ticker: str
    name: str
    quality: Optional[float]                       # after penalties
    quality_before_penalties: Optional[float]
    pillars: Mapping[str, Optional[float]]
    penalties: Tuple[Mapping[str, Any], ...]       # the ones that took points
    valuation: Optional[float]
    combined: Optional[float]
    rank: Optional[int]
    deep_selected: bool
    gate: str                                      # 'auto' | 'manual' | 'blocked'
    selection_reason: str
    classification: Mapping[str, Any]
    record: Mapping[str, Any]


def _infer_gate(rec: Dict[str, Any], strategy_id: str) -> str:
    s = rec["selection"]
    if s.get("gate") in ("auto", "manual", "blocked"):
        return s["gate"]
    # Runs written before Phase 3 do not store the gate: the same rule with the strategy's thresholds
    # (without the cap on automatic passes, which those runs did not have)
    q = rec["quality"]
    ten_k = (rec.get("ten_k_check") or {}).get("status")
    return gate_for(q.get("score"), s.get("combined"), bool(q.get("covered")), ten_k == "BLOCKED",
                    {**selection_config(strategy_id), "max_auto_companies": 10 ** 9}, 0)[0]


def _company(rec: Dict[str, Any], strategy_id: str) -> FastCompanyResult:
    q, s = rec["quality"], rec["selection"]
    gate = _infer_gate(rec, strategy_id)
    return FastCompanyResult(
        cik=str(rec["cik"]).zfill(10), ticker=rec["ticker"], name=rec["name"],
        quality=q["score"], quality_before_penalties=q["quality_before_penalties"],
        pillars=MappingProxyType({k: v["score"] for k, v in q["pillars"].items()}),
        penalties=tuple(MappingProxyType(p) for p in q["penalties"] if p.get("points")),
        valuation=rec["valuation"]["score"], combined=s["combined"], rank=s["rank"],
        deep_selected=bool(s["selected"]), gate=gate, selection_reason=s["reason"],
        classification=MappingProxyType(rec["classification"]), record=MappingProxyType(rec),
    )


class FastRun:
    """All company results of one FAST run directory."""

    def __init__(self, run_dir: str):
        candidate = Path(run_dir)
        if not (candidate / "company_scores.json").is_file():
            from src.db import resolve_path

            resolved = resolve_path(str(run_dir))
            if (resolved / "company_scores.json").is_file():
                candidate = resolved
        self.run_dir = candidate
        path = self.run_dir / "company_scores.json"
        if not path.is_file():
            raise FileNotFoundError(f"{path} not found; run `honey_money score` first")
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.data_cutoff: str = payload["data_cutoff"]
        self.strategy_id: str = payload["strategy_id"]
        self.strategy_version: str = payload["strategy_version"]
        self.companies: Dict[str, FastCompanyResult] = {}
        for rec in payload["companies"]:
            res = _company(rec, self.strategy_id)
            if res.cik in self.companies:
                raise ValueError(f"Duplicate CIK {res.cik} in {path}")
            self.companies[res.cik] = res

    def get(self, key: str) -> FastCompanyResult:
        """Look up a company by CIK (any zero padding) or ticker."""
        key = str(key).strip()
        if key.isdigit() and key.zfill(10) in self.companies:
            return self.companies[key.zfill(10)]
        for res in self.companies.values():
            if res.ticker.upper() == key.upper():
                return res
        raise KeyError(f"{key!r} is not in run {self.run_dir.name}")

    def deep_selected(self) -> Tuple[FastCompanyResult, ...]:
        """Companies the strategy automatically sends to DEEP, in order of rank."""
        return tuple(sorted((r for r in self.companies.values() if r.deep_selected), key=lambda r: r.rank or 999999))

def read_fast_run(run_dir: str) -> FastRun:
    return FastRun(run_dir)
