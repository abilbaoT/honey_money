"""Tests for fiscal year-end matching, interim Year-1 progress and 3-way growth contrast in `/track-record`."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest

from src.db import connect
from src.financials import store as fstore
from src.financials.facts import CompanyFacts, Fact
from src.screening.config.settings import settings
from src.study import track_record as TR


def _mk_cf(
    cik: str,
    quarters_rev: List[Tuple[str, float]],
    quarters_ocf: Optional[List[Tuple[str, float]]] = None,
    quarters_capex: Optional[List[Tuple[str, float]]] = None,
    quarters_sbc: Optional[List[Tuple[str, float]]] = None,
    annual_rev: Optional[Dict[str, float]] = None,
    annual_ocf: Optional[Dict[str, float]] = None,
    annual_capex: Optional[Dict[str, float]] = None,
    annual_sbc: Optional[Dict[str, float]] = None,
) -> CompanyFacts:
    def _q_list(rows: Optional[List[Tuple[str, float]]]) -> List[Fact]:
        if not rows:
            return []
        return [Fact(val=v, end=e, form="10-Q") for e, v in sorted(rows, reverse=True)]

    def _a_map(rows: Optional[Dict[str, float]]) -> Dict[str, Fact]:
        if not rows:
            return {}
        return {e: Fact(val=v, end=e, form="10-K") for e, v in rows.items()}

    q_map: Dict[str, List[Fact]] = {"revenue": _q_list(quarters_rev)}
    if quarters_ocf is not None:
        q_map["operating_cash_flow"] = _q_list(quarters_ocf)
    if quarters_capex is not None:
        q_map["capex"] = _q_list(quarters_capex)
    if quarters_sbc is not None:
        q_map["stock_based_compensation"] = _q_list(quarters_sbc)

    a_map: Dict[str, Dict[str, Fact]] = {}
    if annual_rev is not None:
        a_map["revenue"] = _a_map(annual_rev)
    if annual_ocf is not None:
        a_map["operating_cash_flow"] = _a_map(annual_ocf)
    if annual_capex is not None:
        a_map["capex"] = _a_map(annual_capex)
    if annual_sbc is not None:
        a_map["stock_based_compensation"] = _a_map(annual_sbc)

    return CompanyFacts(
        cik=cik,
        standard="us-gaap",
        currency="USD",
        filer_category="DOMESTIC_SEC_FILER",
        latest_period_end=quarters_rev[0][0] if quarters_rev else None,
        fiscal_years=[],
        annual=a_map,
        quarters=q_map,
        instants={},
        rejected={},
    )


def _seed_analysis(
    conn,
    *,
    cik: str,
    ticker: str,
    strategy_id: str = "VALUE_INVESTING",
    cutoff: str = "2026-11-22",
    facts_as_of: str = "2026-09-30",
    start_rev: float = 1000e6,
    start_margin: float = 0.20,
    projections: List[Tuple[int, str, float, float, float]],  # (year, period_end, base_g, base_rev, base_m)
    tri: Optional[dict] = None,
) -> int:
    conn.execute(
        "INSERT OR IGNORE INTO company (cik, ticker, name, sic, industry) VALUES (?,?,?,?,?)",
        (cik, ticker, f"{ticker} Corp", "7372", "Tech"),
    )
    run_dir = f"runs/{cutoff}_{strategy_id.lower()}"
    cur_r = conn.execute("SELECT id FROM fast_run WHERE run_dir=?", (run_dir,)).fetchone()
    if cur_r:
        fr_id = int(cur_r["id"])
    else:
        fr_id = conn.execute(
            "INSERT INTO fast_run (run_dir, strategy_id, strategy_version, data_cutoff, imported_at) "
            "VALUES (?,?,?,?,?)",
            (run_dir, strategy_id, "1.0.0", cutoff, f"{cutoff}T00:00:00Z"),
        ).lastrowid
    aid = conn.execute(
        "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, "
        "deep_config_version, inputs_key, price, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (cik, fr_id, strategy_id, cutoff, facts_as_of, "done", "llm", "3.6.3", f"k_{cik}_{strategy_id}",
         100.0, f"{cutoff}T00:00:00Z", f"{cutoff}T00:00:00Z"),
    ).lastrowid
    for yr, pend, g, rev, m in projections:
        for sc, r_mult, m_off in (("bear", 0.92, -0.03), ("base", 1.0, 0.0), ("bull", 1.08, 0.03)):
            conn.execute(
                "INSERT INTO projection (analysis_id, scenario, year, period_end, growth, revenue, fcf_margin, cash_flow) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (aid, sc, yr, pend, g, rev * r_mult, m + m_off, rev * r_mult * (m + m_off)),
            )
    conn.execute(
        "INSERT INTO result (analysis_id, name, content) VALUES (?,?,?)",
        (aid, "numbers", json.dumps({"base": {"as_of": facts_as_of, "revenue": start_rev, "margin": start_margin}})),
    )
    if tri is not None:
        conn.execute(
            "INSERT INTO result (analysis_id, name, content) VALUES (?,?,?)",
            (aid, "growth_triangulation", json.dumps(tri)),
        )
    conn.commit()
    return int(aid)


def test_forward_registry_limits_both_fast_and_deep_to_cutoff(tmp_path, monkeypatch):
    monkeypatch.setattr(TR, "_lookup_prices_local", lambda *_: {})
    with connect(tmp_path / "t.db") as conn:
        aid = _seed_analysis(conn, cik="0000910521", ticker="DECK", cutoff="2026-12-05", projections=[])
        conn.execute("UPDATE fast_run SET data_cutoff='2026-11-22'")
        conn.execute("INSERT INTO deep_selection (fast_run_id, cik) SELECT fast_run_id, cik FROM analysis")

        before = TR.load_forward_registry(conn, cutoff="2026-11-21")
        assert before["items"] == before["disk_runs"] == []
        at_fast = TR.load_forward_registry(conn, cutoff="2026-11-22")
        assert len(at_fast["disk_runs"]) == 1
        assert at_fast["items"][0]["analysis_id"] is None
        assert at_fast["items"][0]["entry_price"] is None
        at_deep = TR.load_forward_registry(conn, cutoff="2026-12-05")
        assert at_deep["items"][0]["analysis_id"] == aid


def test_registry_uses_traded_dates_renamed_class_and_dividends_without_future_splits(tmp_path, monkeypatch):
    import pandas as pd

    closes = {
        "NEW": pd.DataFrame({"date": ["2026-01-02", "2026-01-05", "2026-01-08"],
                             "close": [100, 100, 105], "dividends": [5, 1, 0]}),
        "SPY": pd.DataFrame({"date": ["2026-01-02", "2026-01-08", "2026-01-09"],
                             "close": [400, 420, 440], "dividends": [0, 4, 0]}),
    }
    monkeypatch.setattr(TR, "_lookup_prices_local", lambda tickers, _: {t: closes[t] for t in tickers if t in closes})
    with connect(tmp_path / "t.db") as conn:
        cik = "0000910521"
        _seed_analysis(conn, cik=cik, ticker="OLD", cutoff="2026-01-04", projections=[])
        conn.execute("INSERT INTO deep_selection (fast_run_id, cik) SELECT fast_run_id, cik FROM analysis")
        conn.executemany("INSERT INTO security_symbol VALUES (?,?,?)",
                         [("2026-01-02", cik, "OLD"), ("2026-01-05", cik, "NEW")])
        conn.execute("INSERT INTO corporate_split (cik, ticker, split_date, ratio, source, created_at) "
                     "VALUES (?, 'NEW', '2026-01-12', 2, 'manual', '2026-01-12')", (cik,))
        item = TR.load_forward_registry(conn, cutoff="2026-01-09")["items"][0]
        assert item["entry_date"] == "2026-01-02" and item["price_date"] == "2026-01-08"
        assert item["return_pct"] == pytest.approx(105 / 100 * 1.01 - 1)
        assert item["spy_return_pct"] == pytest.approx(424 / 400 - 1)
        closes["SPY"] = closes["SPY"].drop(index=1)
        assert TR.load_forward_registry(conn, cutoff="2026-01-09")["items"][0]["excess_spy_pct"] is None
        conn.execute("INSERT INTO security_symbol VALUES ('2026-01-08', '0000000002', 'NEW')")
        assert TR.load_forward_registry(conn, cutoff="2026-01-09")["items"][0]["current_price"] is None


def test_registry_separates_flagged_controls_and_deduplicates_reruns(tmp_path, monkeypatch):
    monkeypatch.setattr(TR, "_lookup_prices_local", lambda *_: {})
    with connect(tmp_path / "t.db") as conn:
        for index in range(3):
            _seed_analysis(conn, cik="0000910521", ticker="DECK", projections=[])
            conn.execute("UPDATE fast_run SET run_dir=?, is_control=? WHERE id=(SELECT max(id) FROM fast_run)",
                         (f"runs/test{index}", int(index == 2)))
        conn.execute("INSERT INTO deep_selection (fast_run_id, cik) SELECT fast_run_id, cik FROM analysis")
        ordinary = TR.load_forward_registry(conn, cutoff="2026-12-01")
        assert ordinary["control_count"] == 1
        assert [r["fast_run_id"] for r in ordinary["items"]] == [2]
        all_rows = TR.load_forward_registry(conn, cutoff="2026-12-01", include_controls=True)
        assert sorted(r["is_control"] for r in all_rows["items"]) == [False, True]


def test_summary_retains_automatic_comparison_without_trade_or_curve_payload():
    entry = {"cik": "0000910521", "ticker": "DECK", "entry_date": "2018-12-31", "entry_combined": 87}
    policy = {"threshold": 85, "automatic_threshold": 90, "mean_positions": 4, "mean_exposure": 0.4,
              "cash_only_weeks": 3, "manual_entries": [{**entry, "cash": 9000}],
              "trades": [entry], "a1_nav": [100, 109], "a1": {"cagr": 0.09}, "a2": {"cagr": 0.11}}
    summary = TR._lean_strategy({"policy_by_threshold": {"85": policy}})["policy_by_threshold"]["85"]
    assert summary["manual_entries"] == [entry] and summary["a2"] == {"cagr": 0.11}
    assert "trades" not in summary and "a1_nav" not in summary


def test_three_quarters_and_early_close_do_not_count_before_maturity_or_publication(tmp_path, monkeypatch):
    cik = "0000910521"
    dates = ["2026-09-30", "2026-12-31", "2027-03-31", "2027-06-30"]
    cf = _mk_cf(cik, [(d, 260e6) for d in dates])
    monkeypatch.setattr(fstore, "load", lambda *_: cf)
    with connect(tmp_path / "t.db") as conn:
        _seed_analysis(conn, cik=cik, ticker="DECK", projections=[(1, "2027-09-30", 0.1, 1100e6, 0.2)])
        view = TR.load_projection_calibration(conn, cutoff="2027-08-10")
        assert view["pending_y1"][0]["interim"]["quarters_elapsed"] == 3
        assert not view["closed"]
        cf.annual["revenue"] = {"2027-09-26": Fact(end="2027-09-26", filed="2027-10-25", val=1110e6, form="10-K")}
        for cutoff in ("2027-09-26", "2027-09-30", "2027-10-24"):
            assert not TR.load_projection_calibration(conn, cutoff=cutoff)["closed"]
        assert TR.load_projection_calibration(conn, cutoff="2027-10-25")["closed"][0]["actual_rev"] == 1110e6


def test_calibration_selects_the_analysis_available_at_the_cutoff(tmp_path):
    with connect(tmp_path / "t.db") as conn:
        company = {"cik": "0000910521", "ticker": "DECK"}
        first = _seed_analysis(conn, **company, cutoff="2026-11-22",
                               projections=[(1, "2027-09-30", 0.1, 1100e6, 0.20)])
        later = _seed_analysis(conn, **company, cutoff="2026-12-05",
                               projections=[(1, "2027-09-30", 0.2, 1200e6, 0.20)])

        def pending_ids(cutoff):
            view = TR.load_projection_calibration(conn, cutoff=cutoff, include_xbrl=False)
            return [row["analysis_id"] for row in view["pending_y1"]]

        assert pending_ids("2026-11-21") == []
        assert pending_ids("2026-11-22") == [first]
        # The analysis of 5/12 predicts the same period: the original prediction of 22/11 is the one scored.
        assert pending_ids("2026-12-05") == [first]
        assert later not in pending_ids("2026-12-05")


def test_revision_of_53_week_close_does_not_double_score_the_same_annual_report(tmp_path, monkeypatch):
    cik = "0000089439"
    company = {"cik": cik, "ticker": "MLI"}
    cf = _mk_cf(cik, [], annual_rev={"2027-10-02": 1110e6, "2026-09-26": 1000e6})
    monkeypatch.setattr(fstore, "load", lambda *_: cf)
    with connect(tmp_path / "t.db") as conn:
        first = _seed_analysis(conn, **company, cutoff="2026-11-22",
                               projections=[(1, "2027-09-26", 0.10, 1100e6, 0.20)])
        _seed_analysis(conn, **company, cutoff="2027-03-02",
                       projections=[(1, "2027-10-02", 0.25, 1250e6, 0.20)])
        another = _seed_analysis(conn, **company, cutoff="2027-03-02", strategy_id="MID_LARGE_COMPOUNDER",
                                 projections=[(1, "2027-10-02", 0.15, 1150e6, 0.20)])
        view = TR.load_projection_calibration(conn, cutoff="2027-12-01")
        assert sorted(row["analysis_id"] for row in view["closed"]) == [first, another]
        assert view["pathway_scorecard"][0]["count"] == 2


def test_non_december_fiscal_close_interim_then_closed(tmp_path: Path, monkeypatch):
    """March-31 fiscal year (DECK/DOCS): 10-K in May surfaces as 2/4 T interim progress without
    contaminating closed stats; full rolling A1 closes only when Q2 (Sep-30) is published."""
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")

    # Initial 4 quarters to 2026-09-30 sum to 1,000M; then Q3 (Dec-26) + Q4/10-K (Mar-27) arrive -> TTM 1,080M
    cf_may27 = _mk_cf(
        "0000910521",
        quarters_rev=[
            ("2027-03-31", 270e6), ("2026-12-31", 310e6),
            ("2026-09-30", 260e6), ("2026-06-30", 240e6),
            ("2026-03-31", 250e6), ("2025-12-31", 250e6),
        ],
        quarters_ocf=[
            ("2027-03-31", 70e6), ("2026-12-31", 80e6),
            ("2026-09-30", 65e6), ("2026-06-30", 60e6),
        ],
        # Omit Q4 quarterly capex on purpose to verify audited 10-K annual FCF-SBC is used at FY close
        quarters_capex=[("2026-12-31", 10e6), ("2026-09-30", 10e6), ("2026-06-30", 10e6)],
        quarters_sbc=[("2027-03-31", 5e6), ("2026-12-31", 5e6), ("2026-09-30", 5e6), ("2026-06-30", 5e6)],
        annual_rev={"2027-03-31": 1080e6, "2026-03-31": 990e6, "2025-03-31": 900e6},
        annual_ocf={"2027-03-31": 275e6},
        annual_capex={"2027-03-31": 40e6},
        annual_sbc={"2027-03-31": 19e6},  # exact annual FCF-SBC = 216M -> 20.0% margin
    )

    with connect(tmp_path / "t.db") as conn:
        _seed_analysis(
            conn,
            cik="0000910521",
            ticker="DECK",
            facts_as_of="2026-09-30",
            start_rev=1000e6,
            projections=[(1, "2027-09-30", 0.05, 1050e6, 0.18)],
        )

        monkeypatch.setattr(fstore, "load", lambda cik, cutoff: cf_may27)
        cal_may = TR.load_projection_calibration(conn, cutoff="2027-05-15")
        assert cal_may["summary"]["closed_count"] == 0
        assert cal_may["summary"]["interim_y1_count"] == 1
        y1 = cal_may["pending_y1"][0]
        assert y1["fiscal_year_end_label"] == "31 mar"
        assert y1["aligns_fiscal_year"] is False
        itm = y1["interim"]
        assert itm is not None
        assert itm["quarters_elapsed"] == 2
        assert itm["is_fiscal_close"] is True
        assert itm["latest_end"] == "2027-03-31"
        assert itm["ttm_rev"] == pytest.approx(1080e6)
        assert itm["ttm_margin"] == pytest.approx(216e6 / 1080e6)  # exact 10-K margin = 20.0%
        assert itm["cum_growth_vs_start"] == pytest.approx(0.08)
        assert itm["gap_vs_base_y1"] == pytest.approx(0.03)

        # Now Q1+Q2 FY2028 arrive (2027-06-30 & 2027-09-30) -> A1 closes officially via TTM
        cf_nov27 = _mk_cf(
            "0000910521",
            quarters_rev=[
                ("2027-09-30", 290e6), ("2027-06-30", 260e6),
                ("2027-03-31", 270e6), ("2026-12-31", 310e6),
            ],
            quarters_ocf=[
                ("2027-09-30", 80e6), ("2027-06-30", 70e6),
                ("2027-03-31", 70e6), ("2026-12-31", 80e6),
            ],
            quarters_capex=[
                ("2027-09-30", 10e6), ("2027-06-30", 10e6),
                ("2027-03-31", 10e6), ("2026-12-31", 10e6),
            ],
            quarters_sbc=[
                ("2027-09-30", 5e6), ("2027-06-30", 5e6),
                ("2027-03-31", 5e6), ("2026-12-31", 5e6),
            ],
            annual_rev={"2027-03-31": 1080e6, "2026-03-31": 990e6},
        )
        monkeypatch.setattr(fstore, "load", lambda cik, cutoff: cf_nov27)
        cal_nov = TR.load_projection_calibration(conn, cutoff="2027-11-15")
        assert cal_nov["summary"]["closed_count"] == 1
        row = cal_nov["closed"][0]
        assert row["actual_source"] == "TTM"
        assert row["actual_end"] == "2027-09-30"
        assert row["actual_rev"] == pytest.approx(1130e6)
        assert row["actual_margin"] == pytest.approx((300e6 - 40e6 - 20e6) / 1130e6)
        assert row["bias"] == "conservative"


def test_52_53_week_calendar_matching_and_tight_tolerance(tmp_path: Path, monkeypatch):
    """52/53-week calendar (MLI): matches ±6-day calendar drift cleanly, detects calendar label,
    and rejects a 35-day shifted period that the old 45-day tolerance would wrongly accept."""
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")

    cf_mli = _mk_cf(
        "0000089439",
        quarters_rev=[
            ("2027-10-02", 1450e6),  # +6 days from 2027-09-26 (53-week drift)
            ("2027-07-03", 1400e6),
            ("2027-04-03", 1250e6),
            ("2026-12-26", 1100e6),
        ],
        quarters_ocf=[("2027-10-02", 220e6), ("2027-07-03", 210e6), ("2027-04-03", 190e6), ("2026-12-26", 180e6)],
        quarters_capex=[("2027-10-02", 20e6), ("2027-07-03", 20e6), ("2027-04-03", 20e6), ("2026-12-26", 20e6)],
        quarters_sbc=[("2027-10-02", 5e6), ("2027-07-03", 5e6), ("2027-04-03", 5e6), ("2026-12-26", 5e6)],
        annual_rev={"2026-12-26": 5100e6, "2025-12-27": 4800e6, "2024-12-28": 4400e6},
    )

    fcal = TR._detect_fiscal_calendar(cf_mli)
    assert fcal["is_52_53_week"] is True
    assert fcal["label"] == "52/53 sem (dic)"

    rev, margin, matched_end, src = TR._match_actual_period(cf_mli, "2027-09-26")
    assert src == "TTM"
    assert matched_end == "2027-10-02"
    assert rev == pytest.approx(5200e6)
    assert margin == pytest.approx(700e6 / 5200e6)

    # 35 days away MUST NOT match under the new 21-day default tolerance
    rev_far, _, _, _ = TR._match_actual_period(cf_mli, "2027-08-28")
    assert rev_far is None


def test_annual_10k_fallback_when_quarterly_tags_missing():
    """Audited 10-K data matches fiscal year-ends even if quarterly revenue or capex tags are missing."""
    cf = _mk_cf(
        "0001516513",
        quarters_rev=[("2026-12-31", 180e6), ("2026-09-30", 170e6), ("2026-06-30", 160e6)],  # Q4 2027-03-31 missing!
        annual_rev={"2027-03-31": 700e6, "2026-03-31": 640e6},
        annual_ocf={"2027-03-31": 210e6},
        annual_capex={"2027-03-31": 20e6},
        annual_sbc={"2027-03-31": 50e6},
    )
    rev, margin, matched_end, src = TR._match_actual_period(cf, "2027-03-31")
    assert src == "10-K"
    assert matched_end == "2027-03-31"
    assert rev == pytest.approx(700e6)
    assert margin == pytest.approx(140e6 / 700e6)


def test_three_way_growth_contrast_horizon_matched_and_no_legacy_top_down(tmp_path: Path, monkeypatch):
    """Compares actual annualized growth against V1, V2 (calibrated_model only), V3 and DEEP Base
    on the exact same horizon (A1 and A2), computing MAE/bias/wins without mixing old top_down."""
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")

    # Company A: new calibrated_model, both A1 (2026-12-31: +12%) and A2 (2027-12-31: 1254.4M -> 12% CAGR) closed
    cf_a = _mk_cf(
        "0001111111",
        quarters_rev=[],
        annual_rev={"2027-12-31": 1254.4e6, "2026-12-31": 1120e6, "2025-12-31": 1000e6},
        annual_ocf={"2027-12-31": 310e6, "2026-12-31": 280e6},
        annual_capex={"2027-12-31": 30e6, "2026-12-31": 28e6},
        annual_sbc={"2027-12-31": 20e6, "2026-12-31": 18e6},
    )
    # Company B: pre-Bloque-3 analysis with only old `top_down` -> V2 must stay None
    cf_b = _mk_cf(
        "0002222222",
        quarters_rev=[],
        annual_rev={"2026-12-31": 1060e6, "2025-12-31": 1000e6},
        annual_ocf={"2026-12-31": 220e6},
        annual_capex={"2026-12-31": 20e6},
        annual_sbc={"2026-12-31": 10e6},
    )

    tri_new = {
        "bottom_up": {"y1": 0.18, "y2": 0.16, "cagr_2y": 0.16995},
        "calibrated_model": {
            "cagr_2y": 0.125,
            "cagr_5y_p50": 0.10,
            "path_a1_a5": [0.13, 0.12, 0.10, 0.08, 0.07],
            "margin_5y_p50": 0.21,
        },
        "historical": {
            "y1_p50": 0.08,
            "y2_p50": 0.075,
            "cagr_5y_p50": 0.06,
            "curve5": [0.08, 0.07, 0.06, 0.05, 0.04],
        },
    }
    tri_old_only = {
        "bottom_up": {"y1": 0.10, "y2": 0.09, "cagr_2y": 0.095},
        "top_down": {"cagr_5y_base": 0.14},
        "historical": {"y1_p50": 0.05, "y2_p50": 0.05, "cagr_5y_p50": 0.05},
    }

    with connect(tmp_path / "t.db") as conn:
        _seed_analysis(
            conn,
            cik="0001111111",
            ticker="CALB",
            cutoff="2026-02-01",
            facts_as_of="2025-12-31",
            start_rev=1000e6,
            projections=[
                (1, "2026-12-31", 0.15, 1150e6, 0.20),
                (2, "2027-12-31", 0.13, 1299.5e6, 0.205),
                (3, "2028-12-31", 0.11, 1442.4e6, 0.21),
            ],
            tri=tri_new,
        )
        _seed_analysis(
            conn,
            cik="0002222222",
            ticker="OLDT",
            cutoff="2026-02-01",
            facts_as_of="2025-12-31",
            start_rev=1000e6,
            projections=[(1, "2026-12-31", 0.08, 1080e6, 0.18)],
            tri=tri_old_only,
        )

        monkeypatch.setattr(fstore, "load", lambda cik, cutoff: cf_a if cik == "0001111111" else cf_b)
        cal = TR.load_projection_calibration(conn, cutoff="2028-03-01")
        assert cal["summary"]["closed_count"] == 3

        by_key = {(r["ticker"], r["year"]): r for r in cal["closed"]}
        a1 = by_key[("CALB", 1)]
        assert a1["actual_cagr"] == pytest.approx(0.12)
        assert a1["v1_cagr"] == pytest.approx(0.18)
        assert a1["v2_cagr"] == pytest.approx(0.13)
        assert a1["v3_cagr"] == pytest.approx(0.08)
        assert a1["base_cagr"] == pytest.approx(0.15)
        assert a1["closest_pathway"] == "v2"  # |0.12 - 0.13| = 1 pt beats Base (3 pts), V3 (4 pts), V1 (6 pts)

        a2 = by_key[("CALB", 2)]
        assert a2["actual_cagr"] == pytest.approx(0.12)
        assert a2["v1_cagr"] == pytest.approx(0.16995)
        assert a2["v2_cagr"] == pytest.approx(0.125)
        assert a2["v3_cagr"] == pytest.approx(0.075)
        assert a2["base_cagr"] == pytest.approx((1299.5 / 1000.0) ** 0.5 - 1.0)
        assert a2["closest_pathway"] == "v2"

        # Old top_down is ignored cleanly: v2_cagr is None
        b1 = by_key[("OLDT", 1)]
        assert b1["v2_cagr"] is None
        assert b1["v1_cagr"] == pytest.approx(0.10)
        assert b1["v3_cagr"] == pytest.approx(0.05)
        assert b1["closest_pathway"] == "v3"  # |0.06 - 0.05| = 1 pt beats Base (2 pts) and V1 (4 pts)

        # Scorecard reflects exact counts and wins (V2 only counted on calibrated_model rows!)
        sc = {x["key"]: x for x in cal["pathway_scorecard"]}
        assert sc["v2"]["count"] == 2
        assert sc["v2"]["wins"] == 2
        assert sc["v2"]["mae"] == pytest.approx((0.01 + 0.005) / 2.0)
        assert sc["v3"]["count"] == 3
        assert sc["v3"]["wins"] == 1
        assert sc["v1"]["count"] == 3
        assert sc["base"]["count"] == 3

        # Pending A3 has V1=None (V1 is strictly 1-2y), V2 and V3 compounded over 3y
        p3 = [r for r in cal["pending"] if r["ticker"] == "CALB" and r["year"] == 3][0]
        assert p3["v1_cagr"] is None
        assert p3["v2_cagr"] == pytest.approx(((1.13 * 1.12 * 1.10) ** (1.0 / 3.0)) - 1.0)
        assert p3["v3_cagr"] == pytest.approx(((1.08 * 1.07 * 1.06) ** (1.0 / 3.0)) - 1.0)


def test_forward_registry_takes_the_deep_price_to_todays_share_basis(tmp_path, monkeypatch):
    """A 2:1 split after the DEEP analysis must not read as a 45 % loss: the DEEP price is halved,
    and SPY is measured from the same date as the entry price."""
    import pandas as pd

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    closes = {
        "DECK": pd.DataFrame({"date": ["2026-01-02", "2026-01-05", "2026-06-01"], "close": [49.0, 50.0, 55.0]}),
        "SPY": pd.DataFrame({"date": ["2026-01-02", "2026-01-05", "2026-06-01"], "close": [390.0, 400.0, 420.0]}),
    }
    monkeypatch.setattr(TR, "_lookup_prices_local", lambda *_: closes)
    with connect(tmp_path / "t.db") as conn:
        _seed_analysis(conn, cik="0000910521", ticker="DECK", cutoff="2026-01-05", projections=[])
        conn.execute("UPDATE fast_run SET data_cutoff='2026-01-02'")
        conn.execute("INSERT INTO deep_selection (fast_run_id, cik) SELECT fast_run_id, cik FROM analysis")
        conn.execute(
            "INSERT INTO corporate_split (cik, ticker, split_date, ratio, source, created_at) "
            "VALUES ('0000910521', 'DECK', '2026-03-02', 2.0, 'manual', '2026-03-02T00:00:00Z')"
        )
        item = TR.load_forward_registry(conn, cutoff="2026-06-01")["items"][0]

    assert item["entry_price"] == pytest.approx(50.0)
    assert item["entry_date"] == "2026-01-05"
    assert item["return_pct"] == pytest.approx(0.10)
    assert item["spy_return_pct"] == pytest.approx(0.05)
    assert item["excess_spy_pct"] == pytest.approx(0.05)


def test_a_later_deep_review_never_replaces_the_original_prediction(tmp_path, monkeypatch):
    """Approved 18/12/2026: the scorecard keeps the first prediction of each company, strategy and period.
    A review in March 2027 must not push the September 2027 prediction out, and retention keeps it."""
    from src import state

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    with connect(tmp_path / "t.db") as conn:
        def seed(cutoff, projections, facts_as_of="2026-09-30"):
            aid = _seed_analysis(conn, cik="0000910521", ticker="DECK", strategy_id="MID_LARGE_COMPOUNDER",
                                 cutoff=cutoff, facts_as_of=facts_as_of, projections=projections)
            conn.execute("UPDATE analysis SET inputs_key = ? WHERE id = ?", (f"k{aid}", aid))
            return aid

        first = seed("2026-12-05", [(1, "2027-09-30", 0.08, 5400e6, 0.18), (2, "2028-09-30", 0.08, 5830e6, 0.18)])
        rerun = seed("2026-12-05", [(1, "2027-09-30", 0.07, 5350e6, 0.18), (2, "2028-09-30", 0.07, 5720e6, 0.18)])
        review = seed("2027-03-01", [(1, "2028-09-30", 0.05, 5700e6, 0.17), (2, "2029-09-30", 0.05, 5990e6, 0.17)],
                      facts_as_of="2026-12-31")
        conn.commit()
        cal = TR.load_projection_calibration(conn, cutoff="2027-10-15", include_xbrl=False)
        rows = sorted((r["period_end"], r["analysis_id"], r["year"], r["revised"]) for r in cal["pending"])
        # The re-run on the same cutoff replaced the first run; its predictions are the originals, the review only
        # adds the period nobody had predicted before.
        assert rows == [("2027-09-30", rerun, 1, True), ("2028-09-30", rerun, 2, True), ("2029-09-30", review, 2, False)]
        assert cal["total_analyses"] == 1 and cal["scored_analyses"] == 2

        # Retention 45+ days later: DECK is not tracked, yet the original prediction survives; the replaced run goes.
        state.cleanup_retention(conn, as_of="2027-06-01")
        left = {r[0] for r in conn.execute("SELECT id FROM analysis").fetchall()}
        assert {rerun, review} <= left and first not in left
