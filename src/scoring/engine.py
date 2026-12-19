"""The score of a strategy over its universe: quality of every company of the universe (the comparison
group), valuation, and for the survivors of the filter the penalties and the DEEP selection."""
from typing import Any, Dict, Iterable, List, Optional, Tuple

from src.scoring import penalties, quality, selection, valuation


def score_universe(uni: List[Dict[str, Any]], strat: Dict[str, Any], survivors: Iterable[str],
                   signals: Dict[str, Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """uni: [{"ticker", "cik", "name", "sic", "classification", "inputs"}]; survivors: tickers that passed the
    filter and distress; signals: integrity signals of the survivors. Returns (records of the survivors, fit of
    the price regression)."""
    q = strat["quality"]
    peers = quality.PeerTable(uni, q)
    qual = {r["ticker"]: quality.score(r, q, peers) for r in uni}
    val = valuation.score(uni, strat["valuation"], {t: v["quality_before_penalties"] for t, v in qual.items()})
    keep = set(survivors)
    records = []
    for r in uni:
        if r["ticker"] not in keep:
            continue
        sig = signals.get(r["ticker"], {})
        pen = penalties.apply(qual[r["ticker"]]["quality_before_penalties"], strat["penalties"], r["inputs"], sig,
                              r.get("soft"))
        records.append({"ticker": r["ticker"], "cik": r["cik"], "name": r["name"], "sic": r["sic"],
                        "classification": r["classification"],
                        "quality": {"score": pen["quality"], **qual[r["ticker"]], "penalty_factor": pen["factor"],
                                    "penalties": pen["penalties"], "integrity_signals": sig},
                        "valuation": val["companies"][r["ticker"]]})
    select(records, strat)
    return records, val["relative_fit"]


def select(records: List[Dict[str, Any]], strat: Dict[str, Any],
           held: Optional[Dict[str, str]] = None) -> None:
    """FAST -> DEEP gate of the scored survivors (in place); held: {ticker: reason} blocked by 10-K contrast."""
    chosen = selection.select(
        [{"ticker": x["ticker"], "quality": x["quality"]["score"], "valuation": x["valuation"]["score"],
          "valuation_reason": x["valuation"].get("unavailable_reason"),
          "covered": x["quality"]["covered"]} for x in records], strat["selection"], held)
    for x in records:
        x["selection"] = chosen[x["ticker"]]
