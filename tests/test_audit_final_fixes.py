"""Regression & contract tests for the Fase 6.5 final logic audit fixes."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from src import state
from src.db import connect
from src.monitoring.triggers import evaluate_overextension_state, evaluate_triggers, record_event
from src.portfolio.metrics import evaluate_watchlist
from src.strategy import load as load_strategy
from src.technical.planner import compute_exit_steps, evaluate_thesis_entry_gate
from src.technical.profile import build_technical_profile
from src.ui.app import _fmt_term_es


def _synthetic_uptrend_ohlcv(n_days: int = 360, break_at_end: bool = False) -> pd.DataFrame:
    dates = pd.bdate_range("2025-07-01", periods=n_days)
    # Steady smooth uptrend that stays above 20w/30w/40w MAs, optionally breaking down in the last 10 sessions
    prices = np.linspace(100.0, 220.0, n_days)
    if break_at_end:
        prices[-12:] = np.linspace(215.0, 155.0, 12)
    return pd.DataFrame({
        "date": [d.strftime("%Y-%m-%d") for d in dates],
        "open": prices * 0.995,
        "high": prices * 1.012,
        "low": prices * 0.988,
        "close": prices,
        "volume": np.full(n_days, 1_500_000.0),
    })


def test_thesis_entry_gate_level1_debilitada_blocks_intacta_allows():
    # Approved rule: Level 1 + debilitada blocks; Level 1 + intacta allows in caution mode
    g_l1_deb = evaluate_thesis_entry_gate("debilitada", 1, "tesis", pending_review=False)
    assert g_l1_deb["fundamental_blocked"] is True

    g_l1_int = evaluate_thesis_entry_gate("intacta", 1, "tesis", pending_review=False)
    assert g_l1_int["fundamental_blocked"] is False
    assert g_l1_int["fundamental_caution"] is True

    # Level 2 caused purely by price drop (tesis intacta) is not blocked
    g_l2_px = evaluate_thesis_entry_gate("intacta", 2, "precio", pending_review=False)
    assert g_l2_px["fundamental_blocked"] is False

    # Level 2 caused by thesis blocks
    g_l2_th = evaluate_thesis_entry_gate("intacta", 2, "tesis", pending_review=False)
    assert g_l2_th["fundamental_blocked"] is True


def test_two_step_exit_strategy_base_splits_and_volatility_adaptation():
    te_dummy = {
        "status": "INTACT",
        "step1_level": 195.0,
        "step1_reference": "SMA 10 semanas",
        "step1_triggered": False,
        "step2_level": 175.0,
        "step2_reference": "SMA 20 semanas",
        "step2_triggered": False,
        "strategy_sma_weeks": 50,
        "strategy_sma_level": 160.0,
    }
    # Normal volatility uses exact strategy base splits: Compounders 50/50, Small Caps 60/40
    cmp_norm = compute_exit_steps(te_dummy, "MID_LARGE_COMPOUNDER", atr_pct=0.03)
    sml_norm = compute_exit_steps(te_dummy, "SMALL_CAP_ASYMMETRY", atr_pct=0.03)
    assert cmp_norm["split"] == [0.50, 0.50]
    assert sml_norm["split"] == [0.60, 0.40]

    # High volatility shifts weight forward to Step 1; low volatility lets more run to Step 2
    sml_hi = compute_exit_steps(te_dummy, "SMALL_CAP_ASYMMETRY", atr_pct=0.06)
    cmp_lo = compute_exit_steps(te_dummy, "MID_LARGE_COMPOUNDER", atr_pct=0.015)
    assert sml_hi["split"][0] > 0.60 and pytest.approx(sum(sml_hi["split"])) == 1.0
    assert cmp_lo["split"][0] < 0.50 and pytest.approx(sum(cmp_lo["split"])) == 1.0


def test_respected_uptrend_ma_detection_and_shared_overextension_evaluator():
    df_up = _synthetic_uptrend_ohlcv(n_days=340, break_at_end=False)
    df_brk = _synthetic_uptrend_ohlcv(n_days=340, break_at_end=True)
    cutoff = df_up["date"].iloc[-1]
    cmp_cfg = load_strategy("mid_large")

    # Respected MA detected on smooth uptrend
    df_prof = df_up.rename(columns={"date": "datetime"})
    df_prof["datetime"] = pd.to_datetime(df_prof["datetime"])
    prof = build_technical_profile("TST", df_prof, pd.DataFrame(), cutoff, strategy_id="MID_LARGE_COMPOUNDER")
    te = prof["trend_exit"]
    assert te["respected_trend_signal"] is not None
    assert te["step2_level"] is not None
    assert te["step1_level"] is not None

    # Shared evaluator: demanding vProf (< 35) in intact uptrend -> watch + recommends_technical
    ov_watch = evaluate_overextension_state("TST", "MID_LARGE_COMPOUNDER", 25.0, df_up, cutoff, cmp_cfg)
    assert ov_watch["status"] == "watch"
    assert ov_watch["recommends_technical"] is True
    assert len(ov_watch["exit_steps"]) == 2

    # Demanding vProf (< 35) after breaking respected trend signal -> exit_step2
    ov_brk = evaluate_overextension_state("TST", "MID_LARGE_COMPOUNDER", 25.0, df_brk, cutoff, cmp_cfg)
    assert ov_brk["status"] == "exit_step2"
    assert ov_brk["color"] == "red"

    # Non-demanding vProf (>= 35) -> ok
    ov_ok = evaluate_overextension_state("TST", "MID_LARGE_COMPOUNDER", 55.0, df_brk, cutoff, cmp_cfg)
    assert ov_ok["status"] == "ok"


def test_schema_14_deep_version_staleness_independent_of_fast_version(tmp_path: Path):
    conn = connect(tmp_path / "s14.db")
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] >= 14
        vers = state.active_versions()
        assert "deep_profiles" in vers
        assert vers["deep_profiles"]["SMALL_CAP_ASYMMETRY"]

        state.ensure_company(conn, "0000777777", "SMLT", "Small Test Corp", "3571", "Software")
        # Seed FAST run with an OLDER FAST strategy version (4.1.0 vs active 4.4.0)
        fr_id = conn.execute(
            "INSERT INTO fast_run (run_dir, run_name, strategy_id, strategy_key, strategy_version, data_cutoff, is_latest, is_control) "
            "VALUES ('/tmp/r', '2026-12-01_small', 'SMALL_CAP_ASYMMETRY', 'small-cap', '4.1.0', '2026-12-01', 1, 0)"
        ).lastrowid
        conn.execute(
            "INSERT INTO fast_company_result (fast_run_id, cik, ticker, name, rank, passed_filter, gate, selected, quality, valuation, vprof, combined) "
            "VALUES (?, '0000777777', 'SMLT', 'Small Test Corp', 1, 1, 'auto', 1, 82, 85, 80, 83)",
            (fr_id,),
        )
        # DEEP analysis created with CURRENT deep_config_version & deep_profile_version
        aid = conn.execute(
            "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, "
            "deep_config_version, deep_profile_version, inputs_key) "
            "VALUES ('0000777777', ?, 'SMALL_CAP_ASYMMETRY', '2026-12-01', '2026-09-30', 'done', 'llm', ?, ?, 'k1')",
            (fr_id, vers["deep"], vers["deep_profiles"]["SMALL_CAP_ASYMMETRY"]),
        ).lastrowid
        conn.commit()

        state.sync_pair_state(conn, "0000777777", "SMALL_CAP_ASYMMETRY", as_of="2026-12-06", commit=True)
        st = state.get_pair_state(conn, "0000777777", "SMALL_CAP_ASYMMETRY", as_of="2026-12-06")
        # FAST is outdated, but DEEP must NOT be marked outdated because its own config + profile versions match!
        assert st["freshness"]["fast_version_outdated"] is True
        assert st["freshness"]["deep_version_outdated"] is False

        # Bumping DEEP profile version in analysis to an older minor (2.1.0 vs 2.2.0) DOES mark DEEP outdated
        conn.execute("UPDATE analysis SET deep_profile_version = '2.1.0' WHERE id = ?", (aid,))
        conn.commit()
        state.sync_pair_state(conn, "0000777777", "SMALL_CAP_ASYMMETRY", as_of="2026-12-06", commit=True)
        st2 = state.get_pair_state(conn, "0000777777", "SMALL_CAP_ASYMMETRY", as_of="2026-12-06")
        assert st2["freshness"]["deep_version_outdated"] is True
        assert st2["can_rerun_deep"] == 1
    finally:
        conn.close()


def test_overextension_watch_surfaces_technical_exit_recommended_task(tmp_path: Path):
    conn = connect(tmp_path / "ovtask.db")
    try:
        state.ensure_company(conn, "0000888888", "OVEX", "Overext Inc", "3571", "Software")
        fr_id = conn.execute(
            "INSERT INTO fast_run (run_dir, run_name, strategy_id, strategy_key, strategy_version, data_cutoff, is_latest, is_control) "
            "VALUES ('/tmp/ov', '2026-12-05_mid', 'MID_LARGE_COMPOUNDER', 'mid-large', '4.2.0', '2026-12-05', 1, 0)"
        ).lastrowid
        conn.execute(
            "INSERT INTO fast_company_result (fast_run_id, cik, ticker, name, rank, passed_filter, gate, selected, quality, valuation, vprof, combined) "
            "VALUES (?, '0000888888', 'OVEX', 'Overext Inc', 1, 1, 'auto', 1, 84, 25, 22, 68)",
            (fr_id,),
        )
        conn.execute(
            "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, inputs_key) "
            "VALUES ('0000888888', ?, 'MID_LARGE_COMPOUNDER', '2026-11-01', '2026-09-30', 'done', 'llm', 'kov')",
            (fr_id,),
        )
        conn.execute(
            "INSERT INTO portfolio_position (cik, ticker, name, strategy_id, status, opened_at) "
            "VALUES ('0000888888', 'OVEX', 'Overext Inc', 'MID_LARGE_COMPOUNDER', 'open', '2026-11-02')"
        )
        record_event(conn, {
            "cik": "0000888888",
            "strategy_id": "MID_LARGE_COMPOUNDER",
            "ticker": "OVEX",
            "event_type": "overextension_watch",
            "severity": "context",
            "source": "market",
            "event_date": "2026-12-05",
            "dedup_key": "ov:1",
            "title": "OVEX: valoración exigente",
            "detail": "vProf < 35",
            "payload": {"vprof": 22.0, "vprof_threshold": 35.0, "fast_cutoff": "2026-12-05", "recommends_technical": True},
            "recommends_deep": False,
        })
        conn.commit()
        state.sync_all_states(conn, as_of="2026-12-06")

        tasks = state.recommended_tasks(conn, as_of="2026-12-06")
        ov_tasks = [t for t in tasks if t["kind"] == "run_technical_exit" and t.get("ticker") == "OVEX"]
        assert len(ov_tasks) == 1
        assert "/technical?ticker=OVEX&strategy=MID_LARGE_COMPOUNDER" in ov_tasks[0]["url"]
    finally:
        conn.close()


def test_watchlist_canonical_name_multi_strategy_and_deep_stage_spanish(tmp_path: Path):
    conn = connect(tmp_path / "wl.db")
    try:
        state.ensure_company(conn, "0001326801", "META", "Meta Platforms, Inc.", "7370", "Software")
        for idx, sid in enumerate(("MID_LARGE_COMPOUNDER", "VALUE_INVESTING"), start=1):
            fr = conn.execute(
                "INSERT INTO fast_run (run_dir, run_name, strategy_id, strategy_key, strategy_version, data_cutoff, is_latest, is_control) "
                "VALUES (?, ?, ?, 'k', '2.2.0', '2026-12-05', 1, 0)",
                (f"/tmp/r{idx}", f"r{idx}", sid),
            ).lastrowid
            conn.execute(
                "INSERT INTO fast_company_result (fast_run_id, cik, ticker, name, rank, passed_filter, gate, selected, quality, valuation, vprof, combined) "
                "VALUES (?, '0001326801', 'META', 'Meta Platforms, Inc.', 1, 1, 'auto', 1, 88, 86, 86, 87)",
                (fr,),
            )
            conn.execute(
                "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, inputs_key) "
                "VALUES ('0001326801', ?, ?, '2026-12-05', '2026-09-30', 'done', 'llm', ?)",
                (fr, sid, f"k{idx}"),
            )
        conn.execute(
            "INSERT INTO watchlist_item (cik, ticker, name, strategy_id, status, added_at) "
            "VALUES ('0001326801', 'META', 'META PLATFORMS, INC.', 'VALUE_INVESTING', 'active', '2026-12-05')"
        )
        conn.execute(
            "INSERT INTO watchlist_item (cik, ticker, name, strategy_id, status, added_at) "
            "VALUES ('0001326801', 'META', 'Meta Platforms, Inc.', 'MID_LARGE_COMPOUNDER', 'active', '2026-12-05')"
        )
        conn.commit()

        wl = evaluate_watchlist(conn, market_data={}, fx_df=pd.DataFrame(), as_of="2026-12-06")
        assert len(wl["active"]) == 2
        assert wl["unique_companies_count"] == 1
        assert {it["name"] for it in wl["active"]} == {"Meta Platforms, Inc."}

        # Spanish translation of DEEP stages used in /track-record?tab=forward
        assert _fmt_term_es("antithesis") == "Construyendo antítesis"
        assert _fmt_term_es("growth_bottom_up") == "Estimando crecimiento (abajo arriba)"
    finally:
        conn.close()


def test_data_quality_renders_gray_in_tracking_not_mandate_failed(tmp_path: Path):
    from src.ui.data import _build_company_tracking

    conn = connect(tmp_path / "dq.db")
    try:
        state.ensure_company(conn, "0000999999", "DQCO", "Data Quality Corp", "3571", "Software")
        fr = conn.execute(
            "INSERT INTO fast_run (run_dir, run_name, strategy_id, strategy_key, strategy_version, data_cutoff, is_latest, is_control) "
            "VALUES ('/tmp/dq', '2026-12-05_mid', 'MID_LARGE_COMPOUNDER', 'mid-large', '4.2.0', '2026-12-05', 1, 0)"
        ).lastrowid
        conn.execute(
            "INSERT INTO fast_company_result (fast_run_id, cik, ticker, name, rank, passed_filter, failure_type, failure_reasons, gate, selected) "
            "VALUES (?, '0000999999', 'DQCO', 'Data Quality Corp', NULL, 0, 'DATA_QUALITY', 'sin dato operativo', 'blocked', 0)",
            (fr,),
        )
        conn.commit()
        tr = _build_company_tracking(conn, "0000999999", "MID_LARGE_COMPOUNDER", None, None, as_of="2026-12-06", ticker="DQCO")
        det = next(ec for ec in tr["exit_criteria"] if ec["key"] == "deterioration")
        assert det["color"] == "none"
        assert det["status_label"] == "Dato no disponible"
    finally:
        conn.close()
