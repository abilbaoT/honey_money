"""Financial observations shared by live monitoring and the weekly simulator."""
from dataclasses import dataclass
from datetime import date
from math import isfinite

from src.financials.config import param
from src.financials.facts import CORE_FLOWS, CompanyFacts


def publication(facts: CompanyFacts | None) -> dict:
    if not facts or not facts.latest_period_end:
        return {}
    end = facts.latest_period_end
    rows = [q for key in CORE_FLOWS for q in facts.quarters.get(key, ()) if q.end == end]
    rows.extend(facts.annual.get(key, {}).get(end) for key in CORE_FLOWS)
    rows.append(facts.instants.get("total_assets", {}).get(end))
    report = max((r for r in rows if r and r.form in ("10-Q", "10-Q/A", "10-K", "10-K/A")
                  and r.filed and r.accn), key=lambda r: (r.filed, r.accn), default=None)
    if not report:
        return {}
    return dict(period_end=end, form=report.form, filed=report.filed, accn=report.accn)


@dataclass(frozen=True)
class HoldingState:
    # One slot per fiscal close. A 10-K and its derived Q4 occupy the same slot.
    observations: tuple = ()
    streak: int = 0
    sharp_drop: bool = False


def transition(state: HoldingState, row: dict, *, mode: str, minimum: float, required: int,
               entry_date: str | None, entry_quality: float | None, drop: float | None) -> HoldingState:
    cutoff = row["data_cutoff"]
    if entry_date and cutoff <= entry_date:
        return state
    passed = row.get("passed_filter", True)
    quality = row.get("quality")
    missing = row.get("failure_type") == "DATA_QUALITY"
    valid_q = not missing and quality is not None and isfinite(quality)
    sharp = (mode != "mandate_only" and valid_q and entry_quality is not None
             and drop is not None and entry_quality - quality >= drop)
    if missing:
        bad = None
    elif not passed and mode != "quality_only":
        bad = True
    elif mode == "mandate_only":
        bad = False
    else:
        bad = quality < minimum if valid_q else None
    if required == 1:
        return HoldingState(streak=int(bool(bad)), sharp_drop=sharp)

    end, form = row.get("period_end"), row.get("form")
    filed, accn = row.get("filed"), row.get("accn")
    if not (end and filed and accn and form in ("10-Q", "10-K", "10-Q/A", "10-K/A")
            and end <= filed <= cutoff and (not entry_date or filed > entry_date)):
        return HoldingState(state.observations, state.streak, sharp)

    periods = dict(state.observations)
    previous = periods.get(end)
    if any(close != end and observation[1] == accn for close, observation in state.observations):
        return HoldingState(state.observations, state.streak, sharp)
    # A quote refresh is not another set of accounts. A missing observation may be
    # completed later; an amendment can correct a valid one, never erase it.
    if previous and (bad is None or (previous[2] is not None and
                                     (not form.endswith("/A") or previous[:2] >= (filed, accn)))):
        return HoldingState(state.observations, state.streak, sharp)
    periods[end] = (filed, accn, bad)
    ordered = sorted(periods.items(), reverse=True)
    low, high = param("quarter_period_days")
    streak = 0
    for i, (close, (_, _, failed)) in enumerate(ordered):
        if not failed:
            break
        if i and not low <= (date.fromisoformat(ordered[i-1][0]) - date.fromisoformat(close)).days <= high:
            break
        streak += 1
    return HoldingState(tuple(ordered), streak, sharp)
