"""Deterministic behavioral unit tests for `src/technical/` (zero network, zero repo writes)."""
from datetime import date, timedelta
import json

import numpy as np
import pandas as pd
import pytest

from src.db import connect
from src.technical import bridge, config as tech_cfg, explain, planner, profile as tech_profile, report


def _synth_ohlcv(n=650, start_price=100.0, drift=0.0004, seed=42, vol_scale=0.015, end_date="2026-11-27"):
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(end=end_date, periods=n)
    rets = drift + vol_scale * rng.standard_normal(n)
    closes = start_price * np.exp(np.cumsum(rets))
    opens = closes * (1.0 + 0.002 * rng.standard_normal(n))
    highs = np.maximum(opens, closes) * (1.0 + np.abs(0.006 * rng.standard_normal(n)))
    lows = np.minimum(opens, closes) * (1.0 - np.abs(0.006 * rng.standard_normal(n)))
    vols = rng.integers(500_000, 2_500_000, size=n).astype(float)
    return pd.DataFrame({
        "datetime": dates,
        "open": opens,
        "high": highs,
        "low": lows,
        "close": closes,
        "volume": vols,
    })


def _deep_ctx(price=80.0, bear_mid=60.0, base_low=100.0, base_high=135.0, weighted=115.0,
              thesis_state="intacta", alert_level=0, alert_label="Tesis intacta", events=None):
    max_p = min(base_low, weighted)
    return {
        "analysis_id": 1,
        "cik": "0000910521",
        "ticker": "TEST",
        "company_name": "Test Corp",
        "strategy_id": "VALUE_INVESTING",
        "strategy_version": "2.0.0",
        "deep_cutoff": "2026-11-22",
        "deep_price_at_analysis": price,
        "valuation": {
            "bear_mid": bear_mid,
            "base_low": base_low,
            "base_mid": (base_low + base_high) / 2,
            "base_high": base_high,
            "bull_mid": base_high * 1.2,
            "weighted_value": weighted,
            "weighted_return": 0.125,
            "current_fair_value_range": {"low": base_low, "high": base_high},
            "attractive_price_range": {"low": bear_mid, "high": round(min(max_p, weighted * 0.80), 2)},
            "maximum_acceptable_price": max_p,
        },
        "review": {
            "thesis_state": thesis_state,
            "alert_level": alert_level,
            "alert_label": alert_label,
            "alert_cause": "",
            "review_cutoff": "2026-11-27",
            "path_closest": "base",
            "triggered_invalidations": 0,
            "milestones_total": 4,
            "milestones_met": 2 if thesis_state == "reforzada" else 0,
        },
        "invalidation_conditions": [{"description": "Margen bruto < 40 % durante 2 trimestres", "status": "OK"}],
        "upcoming_events": events or [],
    }


def _macro(vix=18.0, vix_state="normal", alert_level=0, hy_wide=False):
    return {
        "vix": vix,
        "vix_state": vix_state,
        "vix_backwardation": False,
        "spy_above_sma200": True,
        "spy_drawdown_52w": -0.02,
        "credit_state": "normal",
        "hy_sharp_widening": hy_wide,
        "alert_level": alert_level,
        "alert_label": {0: None, 1: "Vigilancia", 2: "Tensión", 3: "Pánico"}[alert_level],
        "stressed_tranches": alert_level >= 2,
    }


def test_profile_populates_all_six_sections_and_real_spy_beta():
    cfg = tech_cfg.load()
    spy = _synth_ohlcv(n=650, start_price=450.0, drift=0.0003, seed=10, vol_scale=0.009)
    # Stock with true beta ~ 1.4 relative to SPY + idiosyncratic noise
    rng = np.random.default_rng(77)
    spy_ret = np.log(spy["close"] / spy["close"].shift(1)).fillna(0.0).values
    stock_ret = 0.0002 + 1.4 * spy_ret + 0.012 * rng.standard_normal(len(spy))
    closes = 100.0 * np.exp(np.cumsum(stock_ret))
    stock = pd.DataFrame({
        "datetime": spy["datetime"],
        "open": closes * 0.998,
        "high": closes * 1.01,
        "low": closes * 0.99,
        "close": closes,
        "volume": np.full(len(spy), 1_500_000.0),
    })

    prof = tech_profile.build_technical_profile(
        ticker="TEST",
        df_daily_raw=stock,
        spy_daily_raw=spy,
        analysis_date="2026-11-27",
        provider="TWELVE_DATA",
        spy_provider="TWELVE_DATA",
        cfg=cfg,
    )
    # All 6 previously-empty sections must be populated with real values
    assert prof["trend"]["sma200"] is not None
    assert prof["momentum"]["rsi14"] is not None
    assert prof["momentum"]["adx14"] is not None
    assert prof["volatility"]["atr14"] is not None
    assert prof["volatility"]["realized_volatility_20d"] is not None
    assert prof["volume"]["dollar_volume_median20"] is not None
    assert prof["gap_risk"]["gap_abs_p95_252d"] is not None
    assert prof["relative_strength"]["status"] == "VALID"
    assert prof["relative_strength"]["excess_return_63d"] is not None
    assert prof["latest_complete_week"] is not None

    # Real beta should be near 1.4 (strictly NOT 1.0!) and correlation < 0.99
    ms = prof["market_sensitivity"]
    assert ms["status"] == "VALID"
    assert 1.05 < ms["beta_2y_weekly"] < 1.85
    assert 0.30 < ms["market_correlation_2y"] < 0.95


def test_fundamental_alert_blocks_entry_and_prohibits_averaging_down():
    cfg = tech_cfg.load()
    spy = _synth_ohlcv(n=300, seed=1)
    stock = _synth_ohlcv(n=300, start_price=75.0, drift=-0.0001, seed=2)
    prof = tech_profile.build_technical_profile("TEST", stock, spy, "2026-11-27", cfg=cfg)
    price = prof["current_price"]["close"]

    # Alert level 2 (debilitada) -> hard block even though price << max_acceptable_price
    ctx = _deep_ctx(price=price, base_low=price * 1.4, weighted=price * 1.5,
                    thesis_state="debilitada", alert_level=2, alert_label="Salida posible")
    plan = planner.build_position_plan(ctx, prof, _macro(), current_position_pct=0.4, cfg=cfg)
    assert plan["plan_status"] == "REQUIRE_FUNDAMENTAL_REVIEW"
    assert plan["allow_average_down"] is False
    assert plan["allow_pyramiding"] is False
    assert all(t["status"] == "BLOCKED" for t in plan["tranches"])

    md = report.render_markdown(prof, plan)
    assert "REVISIÓN OBLIGATORIA" in md
    assert "comprar" not in md.lower() and "vender" not in md.lower()


def test_valuation_ceiling_and_stressed_macro_25pct_tranche_and_pyramiding_gates():
    cfg = tech_cfg.load()
    spy = _synth_ohlcv(n=350, seed=3)
    stock = _synth_ohlcv(n=350, start_price=80.0, drift=0.0005, seed=4, vol_scale=0.01)
    prof = tech_profile.build_technical_profile("TEST", stock, spy, "2026-11-27", cfg=cfg)
    price = prof["current_price"]["close"]
    # Ensure normal extension for clean testing
    prof["extension"]["extension_status"] = "NORMAL"
    prof["regime"]["value"] = "UPTREND"
    prof["nearest_support_zones"] = [
        {"lower_bound": round(price * 0.90, 2), "upper_bound": round(price * 0.93, 2), "strength": "STRONG", "pivot_count": 3, "confirmed_reactions": 2},
        {"lower_bound": round(price * 0.80, 2), "upper_bound": round(price * 0.84, 2), "strength": "MEDIUM", "pivot_count": 2, "confirmed_reactions": 1},
    ]
    prof["nearest_resistance_zones"] = [
        {"lower_bound": round(price * 1.05, 2), "upper_bound": round(price * 1.08, 2), "strength": "MEDIUM", "pivot_count": 2, "confirmed_reactions": 1},
    ]

    # Case 1: Price ABOVE maximum_acceptable_price -> NEVER opens initial tranche
    ctx_expensive = _deep_ctx(price=price, bear_mid=price * 0.6, base_low=price * 0.94, weighted=price * 0.96)
    plan_exp = planner.build_position_plan(ctx_expensive, prof, _macro(), cfg=cfg)
    assert plan_exp["plan_status"] == "WAIT_FOR_PULLBACK"
    assert not any(t["type"] == "INITIAL" for t in plan_exp["tranches"])
    for t in plan_exp["tranches"]:
        if t.get("zone"):
            assert t["zone"]["upper_bound"] <= ctx_expensive["valuation"]["maximum_acceptable_price"]

    # Case 2: Macro alert «Tensión» + intact thesis -> prudent 3-tranche 34/33/33 (first one 34 %)
    ctx_cheap = _deep_ctx(price=price, bear_mid=price * 0.75, base_low=price * 1.30, weighted=price * 1.40,
                          thesis_state="intacta", alert_level=0)
    plan_stress = planner.build_position_plan(ctx_cheap, prof, _macro(vix=31.0, vix_state="panico", alert_level=2), cfg=cfg)
    assert plan_stress["plan_status"] == "ENTER_INITIAL"
    assert plan_stress["stressed_regime"] is True
    assert plan_stress["tranches"][0]["allocation_pct_of_target"] == 0.34
    assert plan_stress["allow_average_down"] is True
    # Pyramiding MUST still be blocked because thesis is only 'intacta', not 'reforzada'
    assert plan_stress["allow_pyramiding"] is False
    assert plan_stress["pyramiding_plan"]["gates"]["fundamental_confirmed"] is False

    # Case 3: Reinforced thesis + uptrend + resistance below max_price -> pyramiding UNLOCKED + 2-tranche 50/50
    ctx_reinf = _deep_ctx(price=price, bear_mid=price * 0.75, base_low=price * 1.30, weighted=price * 1.40,
                          thesis_state="reforzada", alert_level=0)
    plan_calm = planner.build_position_plan(ctx_reinf, prof, _macro(vix=17.0, vix_state="normal", alert_level=0), cfg=cfg)
    assert plan_calm["stressed_regime"] is False
    # «Vigilancia» (level 1) is only a soft notice: tranches stay the usual ones (50/50)
    plan_watch = planner.build_position_plan(ctx_reinf, prof, _macro(vix=24.0, vix_state="cautela", alert_level=1), cfg=cfg)
    assert plan_watch["stressed_regime"] is False
    assert plan_calm["tranches"][0]["allocation_pct_of_target"] == 0.50
    assert plan_calm["allow_pyramiding"] is True
    assert plan_calm["pyramiding_plan"]["status"] == "PENDING"
    assert plan_calm["pyramiding_plan"]["level"] <= ctx_reinf["valuation"]["maximum_acceptable_price"]


def test_explain_validator_and_sqlite_bridge(tmp_path):
    cfg = tech_cfg.load()
    db_file = tmp_path / "test_federales.db"
    conn = connect(db_file)
    # Verify SCHEMA_6 created technical_plan table
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert "technical_plan" in tables

    # Seed minimal DEEP analysis and verify Option A valuation bridge
    conn.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0000910521','DECK','Deckers','3140','Apparel')")
    conn.execute("INSERT INTO fast_run (id, run_dir, strategy_id, strategy_version, data_cutoff) VALUES (1,'r','VALUE_INVESTING','2.0.0','2026-11-22')")
    conn.execute("INSERT INTO analysis (id, cik, fast_run_id, strategy_id, cutoff, stage, price) VALUES (1,'0000910521',1,'VALUE_INVESTING','2026-11-22','done',77.94)")
    conn.execute("INSERT INTO scenario (analysis_id, name, probability, value_low, value_mid, value_high) VALUES (1,'bear',0.25,57.36,62.78,69.72)")
    conn.execute("INSERT INTO scenario (analysis_id, name, probability, value_low, value_mid, value_high) VALUES (1,'base',0.50,106.84,121.68,141.82)")
    conn.execute("INSERT INTO scenario (analysis_id, name, probability, value_low, value_mid, value_high) VALUES (1,'bull',0.25,140.34,162.86,194.44)")
    conn.execute("INSERT INTO result VALUES (1,'numbers',?)", (json.dumps({"weighted_return": 0.127, "comparison": {"weighted_value": 117.25}}),))
    conn.commit()

    ctx = bridge.load_deep_context(conn, 1, "2026-11-28", cfg=cfg)
    assert ctx["valuation"]["maximum_acceptable_price"] == 106.84
    assert ctx["valuation"]["attractive_price_range"] == {"low": 62.78, "high": 93.8}

    spy = _synth_ohlcv(n=500, seed=9)
    stock = _synth_ohlcv(n=500, start_price=78.0, drift=0.0, seed=11)
    prof = tech_profile.build_technical_profile("DECK", stock, spy, "2026-11-28", cfg=cfg)
    prof["current_price"]["close"] = 78.0
    prof["extension"]["extension_status"] = "NORMAL"
    plan = planner.build_position_plan(ctx, prof, _macro(), cfg=cfg)
    vals = explain.markers(prof, plan)

    good = {
        "executive_summary": (
            "DECK cotiza en {T:price}, por debajo de su precio máximo aceptable ({T:max_price}) y con tesis intacta. "
            "La volatilidad diaria (ATR-14 en {T:atr14_pct}) y el VIX ({T:vix}) permiten planificar una entrada escalonada."
        ),
        "execution_guidance": [
            "Abrir el tramo 1 ({T:tranche1_pct}) respetando siempre el techo de {T:max_price}.",
            "Vigilar la invalidación técnica en {T:tech_inv} sin confundirla con una ruptura fundamental.",
        ],
        "main_risk_to_watch": "Vigilar la evolución de la beta ({T:beta}) y las alertas de resultados en DEEP.",
    }
    assert explain.validate_explanation(good, vals, cfg) == []
    filled = explain.fill_explanation(good, vals)
    assert "106,84 $" in filled["executive_summary"]
    assert "{" not in filled["executive_summary"]

    bad = {
        "executive_summary": "Conviene comprar hoy a 77,94 $ ({T:no_existe}).",
        "execution_guidance": ["Solo uno"],
        "main_risk_to_watch": "Nada.",
    }
    errs = " | ".join(explain.validate_explanation(bad, vals, cfg))
    assert "comprar" in errs
    assert "cifras escritas a mano" in errs
    assert "no existe" in errs
    assert "2 a 4 pasos" in errs


def test_phase5_alert_level1_caution_price_alert_pending_review_and_target_weight():
    cfg = tech_cfg.load()
    spy = _synth_ohlcv(n=350, seed=5)
    stock = _synth_ohlcv(n=350, start_price=80.0, drift=0.0003, seed=6, vol_scale=0.01)
    prof = tech_profile.build_technical_profile("TEST", stock, spy, "2026-11-27", cfg=cfg)
    price = prof["current_price"]["close"]
    prof["extension"]["extension_status"] = "NORMAL"
    prof["regime"]["value"] = "UPTREND"
    prof["nearest_support_zones"] = [
        {"lower_bound": round(price * 0.88, 2), "upper_bound": round(price * 0.92, 2), "strength": "STRONG"},
    ]

    # 1a. Level 1 amber alert (intact thesis, like DECK): once any initial entry exists (12.5% held) and price
    # has NOT reached the next support zone (0.88-0.92 * price), waits for pullback instead of advertising ENTER_PARTIAL
    ctx_l1 = _deep_ctx(price=price, base_low=price * 1.3, weighted=price * 1.4, thesis_state="intacta", alert_level=1, alert_label="Signos de debilidad")
    ctx_l1["review"]["alert_cause"] = "tesis"
    p_l1_part = planner.build_position_plan(ctx_l1, prof, _macro(), portfolio_weight=0.015, target_position_weight=0.12, cfg=cfg)
    assert p_l1_part["plan_status"] == "WAIT_FOR_PULLBACK"
    assert p_l1_part["allow_average_down"] is True
    assert p_l1_part["stressed_regime"] is True
    assert p_l1_part["current_position_pct"] == pytest.approx(0.125)
    assert p_l1_part["remaining_capacity_pct"] == pytest.approx(0.875)
    assert p_l1_part["tranches"][0]["status"] == "FILLED"

    # 1a-hit. When position is already open AND price hits the recommended support zone -> ENTER_PARTIAL
    prof_hit = dict(prof)
    prof_hit["nearest_support_zones"] = [
        {"lower_bound": round(price * 0.99, 2), "upper_bound": round(price * 1.01, 2), "strength": "STRONG"},
    ]
    p_l1_hit = planner.build_position_plan(ctx_l1, prof_hit, _macro(), portfolio_weight=0.015, target_position_weight=0.12, cfg=cfg)
    assert p_l1_hit["plan_status"] == "ENTER_PARTIAL"

    # 1b. When Tramo 1 is already covered (50% held >= 25% * 0.80), marks Tramo 1 FILLED and waits for pullback to support
    p_l1 = planner.build_position_plan(ctx_l1, prof, _macro(), portfolio_weight=0.06, target_position_weight=0.12, cfg=cfg)
    assert p_l1["plan_status"] == "WAIT_FOR_PULLBACK"
    assert p_l1["allow_average_down"] is True
    assert p_l1["stressed_regime"] is True
    assert p_l1["current_position_pct"] == pytest.approx(0.50)
    assert p_l1["remaining_capacity_pct"] == pytest.approx(0.50)
    assert p_l1["tranches"][0]["status"] == "FILLED"
    assert p_l1["tranches"][0]["allocation_pct_of_target"] == pytest.approx(0.0)
    assert sum(t["allocation_pct_of_target"] for t in p_l1["tranches"][1:]) == pytest.approx(0.50)

    # 2. Pure price alert (alert_cause='precio', intact thesis) does NOT block when price is now below max_p
    ctx_px = _deep_ctx(price=price, base_low=price * 1.3, weighted=price * 1.4, thesis_state="intacta", alert_level=2, alert_label="Salida posible")
    ctx_px["review"]["alert_cause"] = "precio"
    p_px = planner.build_position_plan(ctx_px, prof, _macro(), cfg=cfg)
    assert p_px["plan_status"] == "ENTER_INITIAL"
    assert p_px["allow_average_down"] is True

    # 3. Unresolved monitoring trigger ("A la espera de revisión DEEP") MUST block cleanly
    ctx_pend = _deep_ctx(price=price, base_low=price * 1.3, weighted=price * 1.4, thesis_state="intacta", alert_level=0)
    ctx_pend["review"]["pending_deep_review"] = True
    ctx_pend["review"]["pending_review_triggers"] = ["NVDA: dimisión del CEO (8-K 5.02)"]
    p_pend = planner.build_position_plan(ctx_pend, prof, _macro(), cfg=cfg)
    assert p_pend["plan_status"] == "REQUIRE_FUNDAMENTAL_REVIEW"
    assert p_pend["pending_deep_review"] is True
    assert p_pend["allow_average_down"] is False
    assert any("A la espera de revisión DEEP" in r for r in p_pend["required_reviews"])


def test_bridge_load_deep_context_uses_unified_split_registry(tmp_path, monkeypatch):
    from src import db as fdb
    from src.financials import splits as fin_splits
    from src.technical import bridge

    reg_path = tmp_path / "splits.json"
    reg_path.write_text(
        json.dumps({
            "version": 1,
            "complete": True,
            "by_cik": {
                "0009990042": {
                    "events": [
                        {"effective_date": "2026-06-15", "ratio": 2.0, "event_type": "split", "source": "yahoo"},
                    ],
                    "ipo_date": None,
                    "discrepancies": [],
                }
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("FEDERALES_SPLITS_PATH", str(reg_path))
    fin_splits.clear_cache()

    conn = fdb.connect(tmp_path / "test.db")
    try:
        conn.execute("INSERT INTO company (cik, ticker, name) VALUES (?, ?, ?)", ("0009990042", "SPLT", "Split Co"))
        cur = conn.execute(
            "INSERT INTO fast_run (data_cutoff, strategy_id, strategy_version, run_dir) VALUES (?, ?, ?, ?)",
            ("2026-01-15", "VALUE_INVESTING", "3.0.0", str(tmp_path)),
        )
        fr_id = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO analysis (cik, fast_run_id, cutoff, price, stage, deep_config_version) VALUES (?, ?, ?, ?, 'done', '1.4.0')",
            ("0009990042", fr_id, "2026-01-15", 100.0),
        )
        aid = cur.lastrowid
        conn.execute(
            "INSERT INTO scenario (analysis_id, name, probability, value_low, value_mid, value_high) VALUES (?, 'bear', 0.25, 70.0, 80.0, 90.0)",
            (aid,),
        )
        conn.execute(
            "INSERT INTO scenario (analysis_id, name, probability, value_low, value_mid, value_high) VALUES (?, 'base', 0.50, 110.0, 120.0, 140.0)",
            (aid,),
        )
        conn.execute(
            "INSERT INTO scenario (analysis_id, name, probability, value_low, value_mid, value_high) VALUES (?, 'bull', 0.25, 150.0, 160.0, 180.0)",
            (aid,),
        )
        conn.execute(
            "INSERT INTO result (analysis_id, name, content) VALUES (?, 'numbers', ?)",
            (aid, json.dumps({"comparison": {"weighted_value": 120.0}, "weighted_return": 0.14})),
        )
        conn.commit()

        # Registry-only 2:1 split on 2026-06-15 halves all per-share DEEP values at cutoff 2026-11-27
        ctx = bridge.load_deep_context(conn, aid, "2026-11-27")
        assert ctx["deep_price_at_analysis"] == pytest.approx(50.0)
        assert ctx["valuation"]["bear_mid"] == pytest.approx(40.0)
        assert ctx["valuation"]["base_low"] == pytest.approx(55.0)
        assert ctx["valuation"]["base_mid"] == pytest.approx(60.0)
        assert ctx["valuation"]["bull_mid"] == pytest.approx(80.0)
        assert ctx["valuation"]["weighted_value"] == pytest.approx(60.0)
        assert ctx["valuation"]["maximum_acceptable_price"] == pytest.approx(55.0)

        # Manual override in corporate_split wins over registry on the same date
        conn.execute(
            "INSERT INTO corporate_split (cik, ticker, split_date, ratio, source, created_at) VALUES (?, ?, ?, ?, 'manual', '2026-07-01')",
            ("0009990042", "SPLT", "2026-06-15", 4.0),
        )
        conn.commit()
        ctx_override = bridge.load_deep_context(conn, aid, "2026-11-27")
        assert ctx_override["valuation"]["base_mid"] == pytest.approx(30.0)
        assert ctx_override["valuation"]["maximum_acceptable_price"] == pytest.approx(27.5)
    finally:
        conn.close()
        fin_splits.clear_cache()


def test_trend_exit_detects_intact_vs_broken_trend_and_option2_plan():
    from src.technical import report as tech_report

    cfg = tech_cfg.load()
    dates = pd.bdate_range("2024-06-01", periods=360)
    # 1. Clean uptrend -> INTACT with structural support & weekly SMA 40w/50w populated
    up_close = 50.0 * np.exp(0.0022 * np.arange(len(dates)) + 0.03 * np.sin(np.arange(len(dates)) / 10.0))
    df_up = pd.DataFrame({
        "datetime": dates,
        "open": up_close * 0.998,
        "high": up_close * 1.012,
        "low": up_close * 0.988,
        "close": up_close,
        "volume": np.full(len(dates), 1_000_000.0),
    })
    spy = _synth_ohlcv(n=360, seed=9)
    cutoff = dates[-1].strftime("%Y-%m-%d")
    prof_up = tech_profile.build_technical_profile("UPCO", df_up, spy, cutoff, cfg=cfg)
    te_up = prof_up["trend_exit"]
    assert te_up["status"] == "INTACT"
    assert te_up["sma_40w"] is not None and te_up["sma_50w"] is not None
    assert te_up["below_sma_40w"] is False
    assert te_up["structural_support_level"] is not None

    ctx_sc = _deep_ctx(price=float(up_close[-1]), base_low=float(up_close[-1]) * 0.9, weighted=float(up_close[-1]))
    ctx_sc["strategy_id"] = "SMALL_CAP_ASYMMETRY"
    plan_up = planner.build_position_plan(ctx_sc, prof_up, _macro(), cfg=cfg)
    assert plan_up["exit_monitoring_plan"]["strategy_sma_weeks"] == 40
    assert plan_up["exit_monitoring_plan"]["trend_exit_status"] == "INTACT"
    md = tech_report.render_markdown(prof_up, plan_up)
    assert "Referencias técnicas de salida y fin de tendencia (Opción 2)" in md

    # 2. Rally followed by sharp breakdown with heavy down-volume -> TREND_BROKEN
    dn_close = up_close.copy()
    dn_close[-85:] = dn_close[-86] * np.exp(-0.0065 * np.arange(1, 86))
    vol = np.full(len(dates), 1_000_000.0)
    vol[-40:] = 2_500_000.0
    df_dn = pd.DataFrame({
        "datetime": dates,
        "open": dn_close * 1.005,
        "high": dn_close * 1.015,
        "low": dn_close * 0.985,
        "close": dn_close,
        "volume": vol,
    })
    prof_dn = tech_profile.build_technical_profile("DNCO", df_dn, spy, cutoff, cfg=cfg)
    te_dn = prof_dn["trend_exit"]
    assert te_dn["status"] == "TREND_BROKEN"
    assert te_dn["below_sma_40w"] is True
    assert te_dn["pillars_triggered"] >= 2
    from src.monitoring.triggers import _technical_exit_snapshot
    from src.portfolio.market import _normalize_market_df

    market_bars = _normalize_market_df(df_dn.rename(columns={"datetime": "date"}))
    monitored = _technical_exit_snapshot("DNCO", market_bars, cutoff, "SMALL_CAP_ASYMMETRY")
    assert monitored["status"] == te_dn["status"]
    assert monitored["structural_support_level"] == te_dn["structural_support_level"]



def test_technical_command_exits_with_error_when_a_company_fails(monkeypatch, capsys):
    """A background task reads the exit code: a company without a plan must not look finished."""
    from src import cli
    from src.deep import agent
    from src.technical import engine as tech_engine

    monkeypatch.setattr(agent, "run_until_answered", lambda step: step())
    monkeypatch.setattr(tech_engine, "run", lambda **kw: [{"status": "error", "ticker": "HRMY", "error": "sin escenarios"}])
    assert cli.main(["technical", "--offline"]) == 1
    assert "HRMY" in capsys.readouterr().out
    monkeypatch.setattr(tech_engine, "run", lambda **kw: [])
    assert cli.main(["technical", "--offline"]) == 0


def test_trend_exit_uses_the_weekly_window_the_strategy_asks_for():
    from src.technical import config as tcfg
    from src.technical.profile import calculate_trend_exit

    closes = [float(x) for x in range(1, 61)]                 # 60 weekly closes 1..60
    weekly = pd.DataFrame({"close": closes})
    feat = pd.DataFrame([{"close": 60.0, "sma50": 55.0, "sma50_slope_20d_ann": 0.1, "adx14": 25.0,
                          "adx14_plus_di": 30.0, "adx14_minus_di": 10.0, "up_down_volume_ratio_20d": 1.2}])
    for weeks in (40, 45, 50):
        out = calculate_trend_exit(feat, weekly, [], [], [], 1.0, tcfg.load()["rules"], sma_weeks=weeks)
        assert out["strategy_sma_weeks"] == weeks
        assert out["strategy_sma_level"] == pytest.approx(sum(closes[-weeks:]) / weeks, abs=0.01)


def test_an_entry_veto_is_not_a_failure_of_the_command(monkeypatch):
    from src import cli
    from src.deep import agent
    from src.technical import engine as tech_engine

    monkeypatch.setattr(agent, "run_until_answered", lambda step: step())
    monkeypatch.setattr(tech_engine, "run", lambda **kw: [{"status": "vetoed", "ticker": "HRMY",
                                                          "error": "Veto de entrada FAST: margen bruto cayendo"}])
    assert cli.main(["technical", "--offline"]) == 0


def test_calibrated_two_tranche_expiry_extension_gate_and_falling_knife():
    cfg = tech_cfg.load()
    spy = _synth_ohlcv(n=350, seed=11)
    stock = _synth_ohlcv(n=350, start_price=90.0, drift=0.0004, seed=12, vol_scale=0.01)
    prof = tech_profile.build_technical_profile("TEST", stock, spy, "2026-11-27", cfg=cfg)
    price = prof["current_price"]["close"]
    prof["regime"]["value"] = "UPTREND"
    prof["drawdowns"]["drawdown_from_52w_high"] = -0.10
    prof["volatility"]["atr14_pct"] = 0.015
    prof["nearest_support_zones"] = [
        {"lower_bound": round(price * 0.90, 2), "upper_bound": round(price * 0.93, 2), "strength": "STRONG", "pivot_count": 3, "confirmed_reactions": 2},
        {"lower_bound": round(price * 0.80, 2), "upper_bound": round(price * 0.84, 2), "strength": "MEDIUM", "pivot_count": 2, "confirmed_reactions": 1},
    ]

    # 1. Strategy-specific expiry: Compounders = 4w (28d), Value & Small Caps = 8w (56d)
    prof["extension"]["extension_status"] = "NORMAL"
    ctx_ml = _deep_ctx(price=price, bear_mid=price * 0.75, base_low=price * 1.30, weighted=price * 1.40)
    ctx_ml["strategy_id"] = "MID_LARGE_COMPOUNDER"
    plan_ml = planner.build_position_plan(ctx_ml, prof, _macro(), cfg=cfg)
    assert len(plan_ml["tranches"]) == 2
    assert [t["allocation_pct_of_target"] for t in plan_ml["tranches"]] == [0.5, 0.5]
    assert plan_ml["tranches"][0]["expiry_date"] is None
    assert plan_ml["tranches"][1]["expiry_weeks"] == 4
    assert plan_ml["tranches"][1]["expiry_date"] == "2026-12-25"

    ctx_val = _deep_ctx(price=price, bear_mid=price * 0.75, base_low=price * 1.30, weighted=price * 1.40)
    ctx_val["strategy_id"] = "VALUE_INVESTING"
    plan_val = planner.build_position_plan(ctx_val, prof, _macro(), cfg=cfg)
    assert plan_val["tranches"][1]["expiry_weeks"] == 8
    assert plan_val["tranches"][1]["expiry_date"] == "2027-01-22"

    # 2. Extension gate: EXTENDED enters Tranche 1 with caution; HIGHLY_EXTENDED waits for pullback
    prof["extension"]["extension_status"] = "EXTENDED"
    plan_ext = planner.build_position_plan(ctx_ml, prof, _macro(), cfg=cfg)
    assert plan_ext["plan_status"] == "ENTER_INITIAL"
    assert any("extendida" in w.lower() for w in plan_ext["material_warnings"])

    prof["extension"]["extension_status"] = "HIGHLY_EXTENDED"
    plan_hi = planner.build_position_plan(ctx_ml, prof, _macro(), cfg=cfg)
    assert plan_hi["plan_status"] == "WAIT_FOR_PULLBACK"
    assert plan_hi["tranches"][0]["expiry_date"] == "2026-12-25"

    # 3. Falling knife (dd_52w <= -30% & ATR >= 2.7%) -> 3 prudent tranches 34/33/33 (4w & 8w), never blocks
    prof["extension"]["extension_status"] = "NORMAL"
    prof["drawdowns"]["drawdown_from_52w_high"] = -0.35
    prof["volatility"]["atr14_pct"] = 0.032
    plan_knife = planner.build_position_plan(ctx_val, prof, _macro(), cfg=cfg)
    assert plan_knife["plan_status"] == "ENTER_INITIAL"
    assert plan_knife["falling_knife_risk"] is True
    assert plan_knife["stressed_regime"] is True
    assert [t["allocation_pct_of_target"] for t in plan_knife["tranches"]] == [0.34, 0.33, 0.33]
    assert plan_knife["tranches"][1]["expiry_weeks"] == 4
    assert plan_knife["tranches"][2]["expiry_weeks"] == 8
    assert any("caída acumulada" in w.lower() for w in plan_knife["material_warnings"])


def test_two_step_weekly_sma_overextension_exit_small_cap_and_compounder():
    from src.technical.profile import calculate_trend_exit

    c = tech_cfg.load()
    assert tech_cfg.exit_step1_sma_weeks(c, "SMALL_CAP_ASYMMETRY") == 20
    assert tech_cfg.exit_sma_weeks(c, "SMALL_CAP_ASYMMETRY") == 40
    assert tech_cfg.exit_step1_sma_weeks(c, "MID_LARGE_COMPOUNDER") == 30
    assert tech_cfg.exit_sma_weeks(c, "MID_LARGE_COMPOUNDER") == 50

    # Construct 55 weekly closes: steady uptrend from 50 -> 103, then mild pullback to 88.5
    # (below SMA 20w ~ 93.8 and below SMA 30w ~ 89.0, but STILL above SMA 40w ~ 84.1 and SMA 50w ~ 79.2)
    wk_closes = [50.0 + i for i in range(54)] + [88.5]
    weekly = pd.DataFrame({"close": wk_closes})
    feat = pd.DataFrame([{"close": 88.5, "sma50": 98.0, "sma50_slope_20d_ann": -0.05, "adx14": 22.0,
                          "adx14_plus_di": 18.0, "adx14_minus_di": 21.0, "up_down_volume_ratio_20d": 0.9}])

    te_sc = calculate_trend_exit(feat, weekly, [], [], [], 2.0, c["rules"], sma_weeks=40, step1_sma_weeks=20)
    assert te_sc["step1_sma_weeks"] == 20
    assert te_sc["below_step1_sma"] is True
    assert te_sc["below_strategy_sma"] is False
    assert te_sc["step1_triggered"] is True
    assert te_sc["step2_triggered"] is False
    assert te_sc["status"] == "EARLY_WARNING"

    te_ml = calculate_trend_exit(feat, weekly, [], [], [], 2.0, c["rules"], sma_weeks=50, step1_sma_weeks=30)
    assert te_ml["step1_sma_weeks"] == 30
    assert te_ml["below_step1_sma"] is True
    assert te_ml["below_strategy_sma"] is False
    assert te_ml["status"] == "EARLY_WARNING"

    # Now drop weekly close to 80 (below SMA 40w and SMA 50w too) -> Step 2 TREND_BROKEN
    wk_broken = [50.0 + i for i in range(54)] + [80.0]
    te_sc_b = calculate_trend_exit(feat, pd.DataFrame({"close": wk_broken}), [], [], [], 2.0, c["rules"], sma_weeks=40, step1_sma_weeks=20)
    assert te_sc_b["step2_triggered"] is True
    assert te_sc_b["status"] == "TREND_BROKEN"


def test_chart_and_offline_plan_recover_the_same_validated_portfolio_bars(tmp_path, monkeypatch):
    from src.technical import fetch
    from src.ui.data import load_technical_chart_data
    monkeypatch.setattr(fetch.settings, "CACHE_DIR", tmp_path)
    (tmp_path / "portfolio").mkdir()
    df = _synth_ohlcv(220)
    df = pd.concat([df, df.iloc[[-1]].assign(close=90, low=89, high=130)])
    df.rename(columns={"datetime": "date"}).to_csv(tmp_path / "portfolio/BRK-B_market.csv", index=False)
    (fetch.cache_dir() / "BRK-B_daily.csv").write_text("bad csv")
    cut = "2026-11-27"
    bars, source, status, warnings = fetch.fetch_daily_ohlcv("BRK.B", cut, online=False)
    assert source == "PORTFOLIO" and len(bars) == 220
    assert bars.iloc[-1].close == 90
    chart = load_technical_chart_data("BRK.B", cut)
    assert chart["candles"][-1]["close"] == 90
    assert chart["sma200"][-1]["value"] == round(bars.close.tail(200).mean(), 2)


def test_weekly_cutoff_holiday_and_missing_friday():
    from src.technical.indicators import resample_weekly
    from src.monitoring.triggers import _weekly_sma_check
    bars = _synth_ohlcv(60, end_date="2026-04-10")
    bars = bars[bars.datetime != "2026-04-03"]
    assert resample_weekly(bars, "2026-04-01").iloc[-1].datetime == pd.Timestamp("2026-03-27")
    short = bars.iloc[:-1]
    assert resample_weekly(short, "2026-04-10").iloc[-1].close == bars.loc[bars.datetime == "2026-04-02", "close"].item()
    market = short.rename(columns={"datetime": "date"})
    market["date"] = market.date.astype(str)
    assert _weekly_sma_check(market, "2026-04-09", 2)["date"] == "2026-04-03"


def test_beta_does_not_mix_one_week_with_multiple_weeks():
    from src.technical.indicators import calculate_market_sensitivity
    wk = _synth_ohlcv(600).iloc[::5].reset_index(drop=True)
    stats = calculate_market_sensitivity(wk.drop(index=90), wk, tech_cfg.load()["rules"]["market_sensitivity"])
    assert stats["beta_2y_weekly"] == 1 and stats["market_correlation_2y"] == 1


def test_provider_without_cutoff_coverage_does_not_mask_fallback(tmp_path, monkeypatch):
    from src.technical import fetch
    monkeypatch.setattr(fetch.settings, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(fetch, "_fetch_twelvedata", lambda *args: _synth_ohlcv(3, end_date="2026-12-10"))
    monkeypatch.setattr(fetch, "_fetch_yfinance", lambda *args: _synth_ohlcv(30))
    df, provider, *_ = fetch.fetch_daily_ohlcv("TEST", "2026-11-27")
    assert provider == "YFINANCE" and len(df) == 30


def test_chart_snapshot_survives_cache_loss_and_close_revision(tmp_path, monkeypatch):
    from src.technical import fetch
    from src.ui.data import _build_technical_panel_payload
    monkeypatch.setattr(fetch.settings, "CACHE_DIR", tmp_path)
    bars = _synth_ohlcv(500)
    prof = tech_profile.build_technical_profile("TEST", bars, pd.DataFrame(), "2026-11-27", include_chart=True)
    plan = planner.build_position_plan(_deep_ctx(), prof, _macro())
    def chart():
        return _build_technical_panel_payload("TEST", "2026-11-27", prof, plan)["chart"]
    before = chart()
    assert len(before["candles"]) == 380
    assert before["sma200"][-1]["value"] == prof["trend"]["sma200"]
    bars.assign(close=200).to_csv(fetch.cache_dir() / "TEST_daily.csv", index=False)
    assert chart() == before


def test_pending_session_never_becomes_a_cached_close(tmp_path, monkeypatch):
    from src.fetch import market_data
    from src.technical import fetch
    from src.macro import fetch as macro_fetch
    from src.portfolio import market
    monkeypatch.setattr(fetch.settings, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(market_data, "_now_new_york", lambda: pd.Timestamp("2026-11-24 13:15", tz="America/New_York"))
    bars = _synth_ohlcv(20, end_date="2026-11-24")
    bars.to_csv(fetch.cache_dir() / "TEST_daily.csv", index=False)
    cut = "2026-11-24"
    assert fetch.fetch_daily_ohlcv("TEST", cut, False)[0].datetime.iloc[-1] == pd.Timestamp("2026-11-23")
    df = market.fetch_market_batch(["TEST"], cut, False)["TEST"]
    assert df.date.iloc[-1] == "2026-11-23" and (df.adj_close == df.close).all()
    (macro_fetch.cache_dir() / "yahoo_VIX.csv").write_text("date,value\n2026-11-23,19\n2026-11-24,45\n")
    assert macro_fetch.fetch_yahoo("^VIX", cut, False) == [("2026-11-23", 19)]


def _entry_profile(price=90):
    return {"ticker": "TEST", "analysis_date": "2026-11-20", "current_price": {"close": price},
            "regime": {"value": "UPTREND"}, "extension": {"extension_status": "NORMAL"},
            "volatility": {"atr14": 2, "atr14_pct": 0.025},
            "nearest_support_zones": [{"lower_bound": 85, "upper_bound": 89}]}


@pytest.mark.parametrize("event_date,paused", [("2026-11-20", True), ("2026-11-30", True), ("2026-12-01", False)])
def test_pause_counts_sessions_including_thanksgiving_week(event_date, paused):
    days = (date.fromisoformat(event_date) - date(2026, 11, 20)).days
    ctx = _deep_ctx(thesis_state="strengthened", events=[{"date": event_date, "days_away": days, "description": "EPS"}])
    plan = planner.build_position_plan(ctx, _entry_profile(), _macro())
    assert (plan["plan_status"] == "PAUSE_FOR_EVENT") is paused
    assert plan["allow_pyramiding"] is not paused
    assert plan["allow_average_down"] is not paused


def test_ceiling_and_full_position_override_every_permission():
    for state, level, blocked in [("intact", 0, False), ("strengthened", 0, False), ("intact", 1, False),
                                  ("weakened", 1, True), ("broken", 3, True), ("intact", 2, True)]:
        for px in (99.99, 100, 100.01):
            plan = planner.build_position_plan(_deep_ctx(thesis_state=state, alert_level=level), _entry_profile(px), _macro())
            enabled = not blocked and px <= 100
            assert (plan["plan_status"] == "ENTER_INITIAL") is enabled
            assert plan["allow_average_down"] is enabled
            assert plan["allow_pyramiding"] is (enabled and state == "strengthened")
    full = planner.build_position_plan(_deep_ctx(thesis_state="strengthened"), _entry_profile(), _macro(), 1)
    assert not full["allow_average_down"] and not full["allow_pyramiding"]


def test_reserves_keep_distinct_deadlines_and_held_shares_are_not_offered_twice():
    p = _entry_profile()
    p["nearest_support_zones"] = []
    for held in (0, 0.125, 0.3401, 0.67):
        plan = planner.build_position_plan(_deep_ctx(), p, _macro(alert_level=3), held)
        tail = [t for t in plan["tranches"] if t["status"] == "PENDING"]
        assert [t["expiry_weeks"] for t in tail] == ([4, 8] if held < 0.67 else [8])
        assert sum(t["allocation_pct_of_target"] for t in plan["tranches"]) == pytest.approx(1 - held)
    assert tail[0]["allocation_pct_of_target"] == 0.33


def test_value_has_no_two_step_exit_and_other_profiles_use_their_own_threshold():
    assert not planner.build_position_plan(_deep_ctx(), _entry_profile(), _macro())["exit_monitoring_plan"]
    for sid, vprof in [("MID_LARGE_COMPOUNDER", 35), ("SMALL_CAP_ASYMMETRY", 50)]:
        ctx = dict(_deep_ctx(), strategy_id=sid)
        plan = planner.build_position_plan(ctx, _entry_profile(), _macro())
        assert plan["exit_monitoring_plan"]["vprof_below"] == vprof


@pytest.mark.parametrize("sid,threshold,base", [
    ("MID_LARGE_COMPOUNDER", 35, .50), ("SMALL_CAP_ASYMMETRY", 50, .60),
])
def test_weekly_steps_cross_recover_and_break_together(sid, threshold, base):
    from src.monitoring.triggers import evaluate_overextension_state
    from src.strategy import load
    from src.labels import strategy_cli_key

    strategy = load(strategy_cli_key(sid))
    weekly = np.r_[np.arange(50, 104), 88.5, 108, 70]
    df = _synth_ohlcv(5 * len(weekly)).rename(columns={"datetime": "date"})
    df.date = df.date.dt.strftime("%Y-%m-%d")
    for col, factor in [("open", 1), ("high", 1.01), ("low", .99), ("close", 1)]:
        df[col] = np.repeat(weekly, 5) * factor
    for offset, expected in [(-11, "exit_step1"), (-6, "watch"), (-1, "exit_step2")]:
        result = evaluate_overextension_state("TEST", sid, threshold - .01, df, df.date.iloc[offset], strategy)
        assert result["status"] == expected
        for above in [threshold, threshold + .01]:
            assert evaluate_overextension_state("TEST", sid, above, df, df.date.iloc[offset], strategy)["status"] == "ok"
    for atr, expected in [(.02, base - .1), (.03, base), (.045, base + .1)]:
        split = planner.compute_exit_steps({}, sid, atr)["split"]
        assert split == pytest.approx([expected, 1 - expected])


def test_daily_labels_across_dst_keep_exchange_day():
    from src.technical.fetch import validate_ohlcv

    bars = _synth_ohlcv(2)
    bars["datetime"] = ["2026-03-06 00:00:00-05:00", "2026-03-09 00:00:00-04:00"]
    _, _, clean = validate_ohlcv(bars)
    assert clean.datetime.dt.strftime("%Y-%m-%d").tolist() == ["2026-03-06", "2026-03-09"]


def test_short_weekly_history_never_substitutes_support_or_daily_signals():
    from src.monitoring.triggers import _weekly_sma_check, evaluate_overextension_state
    from src.strategy import load

    bars = _synth_ohlcv(100)
    bars.loc[bars.index[-5:], ["open", "high", "low", "close"]] *= .4
    ctx = _deep_ctx()
    ctx["strategy_id"] = "MID_LARGE_COMPOUNDER"
    prof = tech_profile.build_technical_profile("TEST", bars, pd.DataFrame(), "2026-11-27", strategy_id=ctx["strategy_id"])
    te = prof["trend_exit"]
    assert te["structural_support_level"] and te["status"] == "INSUFFICIENT_DATA"
    assert not (te["step1_triggered"] or te["step2_triggered"])
    plan = planner.build_position_plan(ctx, prof, _macro())["exit_monitoring_plan"]
    assert "sin confirmación semanal" in plan["guidance"].lower()
    market = bars.rename(columns={"datetime": "date"})
    assert _weekly_sma_check(market, "2026-12-04", 10) is None
    assert _weekly_sma_check(market.drop(index=89), "2026-11-27", 10) is None
    assert _weekly_sma_check(market.rename(columns={"close": "adj_close"}), "2026-11-27", 10) is None
    state = evaluate_overextension_state("TEST", ctx["strategy_id"], 30, market, "2026-11-27", load("mid-large"))
    assert "sin confirmación semanal" in state["label"].lower()
    assert state["suggested_fraction"] is None


def test_direct_valuation_exit_is_idempotent_without_technical_data(tmp_path):
    from src.i18n import language_context
    from src.monitoring.triggers import _evaluate_fast_and_overextension_exit, record_event

    cfg = {"exit_monitoring": {"deterioration_mode": "none", "overextension_vprof_below": 35}}
    target = {"in_portfolio": True, "cik": "0000000001", "ticker": "AA", "strategy_id": "CUSTOM"}
    for score, expected in [(35.01, 0), (35, 0), (34.99, 1), (np.nan, 0)]:
        snap = {"cutoff": "2026-01-09", "run_name": "r", "filter": {}, "scored": {
            target["cik"]: {"quality": {"score": 85}, "selection": {"combined": 85},
                            "valuation": {"profitable_score": score}}}}
        events = _evaluate_fast_and_overextension_exit(target, "2026-01-10", None, cfg, snap)
        exits = [e for e in events if e["event_type"] == "overextension_exit"]
        assert len(exits) == expected
        if exits:
            event = exits[0]
            assert event["source"] == "fast" and event["event_date"] == snap["cutoff"]
            assert "SMA" not in event["detail"] and not event["payload"]["exit_steps"]
            with language_context("en"):
                english = _evaluate_fast_and_overextension_exit(target, "2026-01-10", None, cfg, snap)[-1]
            assert "direct exit" in english["title"] and "34.99 < 35.00" in english["detail"]
            with connect(tmp_path / "direct.db") as conn:
                assert record_event(conn, event)
                assert not record_event(conn, event)
            conn.close()


def test_available_first_average_does_not_confirm_a_missing_second_average():
    from src.monitoring.triggers import evaluate_overextension_state

    market = _synth_ohlcv(100).rename(columns={"datetime": "date"})
    market.loc[market.index[-5:], ["open", "high", "low", "close"]] *= .4
    cfg = {"exit_monitoring": {"overextension_vprof_below": 40, "overextension_step1_sma_weeks": 10,
                               "overextension_sma_weeks": 30, "overextension_exit_split": [.55, .45]}}
    state = evaluate_overextension_state("TEST", "CUSTOM", 30, market, "2026-11-27", cfg)
    assert state["status"] == "exit_step1" and state["suggested_fraction"] == .65
    assert state["sma_info"] is None and "sin confirmación semanal" in state["label"].lower()
    assert not state["exit_steps"][1]["triggered"]


def test_partial_week_cannot_change_the_suggested_fraction():
    from src.monitoring.triggers import evaluate_overextension_state
    from src.strategy import load

    market = _synth_ohlcv(320, end_date="2026-12-04").rename(columns={"datetime": "date"})
    market.loc[market.index[-5:-1], "high"] *= 5
    args = ("AA", "MID_LARGE_COMPOUNDER", 25, market)
    cfg = load("mid-large")
    friday = evaluate_overextension_state(*args, "2026-11-27", cfg)
    thursday = evaluate_overextension_state(*args, "2026-12-03", cfg)
    assert thursday["atr_pct"] == friday["atr_pct"] > 0
    assert thursday["sma_info"] == friday["sma_info"]
    assert thursday["exit_split"] == friday["exit_split"]


def test_step_memory_tracks_active_sales_not_alerts_or_rebalancing(tmp_path):
    from src.monitoring.triggers import _evaluate_fast_and_overextension_exit, evaluate_overextension_state, record_event
    from src.portfolio.journal import validate_exit_reason
    from src.portfolio.store import void_trade
    from src.strategy import load

    sid, cik = "MID_LARGE_COMPOUNDER", "0000000001"
    cfg = load("mid-large")
    dates = pd.bdate_range(end="2026-12-11", periods=5 * 61)
    closes = np.repeat(np.r_[np.arange(50, 104), 88.5, 88, 88, 88, 108, 88, 70], 5)
    market = pd.DataFrame({"date": dates, "open": closes, "close": closes, "high": closes * 1.01,
                           "low": closes * .99, "volume": 1000})
    target = {"in_portfolio": True, "cik": cik, "ticker": "AA", "strategy_id": sid, "since": "2026-01-01"}
    snap = {"cutoff": "2026-10-01", "run_name": "r", "filter": {}, "scored": {
        cik: {"quality": {"score": 85}, "selection": {"combined": 85}, "valuation": {"profitable_score": 25}}}}
    conn = connect(tmp_path / "test.db")
    conn.execute("INSERT INTO company (cik,ticker,name) VALUES (?, 'AA','AA')", (cik,))
    conn.execute("INSERT INTO portfolio_position (cik,ticker,name,strategy_id,status,opened_at) "
                 "VALUES (?, 'AA','AA',?,'open','2026-01-01')", (cik, sid))

    def trade(kind, when, qty, reason=""):
        return conn.execute(
            "INSERT INTO portfolio_trade (position_id,cik,ticker,trade_type,trade_date,shares,price_usd,"
            "fx_eurusd,created_at,exit_reason) VALUES (1,?,'AA',?,?,?,100,1,?,?)",
            (cik, kind, when, qty, when, reason)).lastrowid

    def signal(when):
        return evaluate_overextension_state("AA", sid, 25, market, when, cfg, conn=conn, cik=cik)

    trade("BUY", "2026-01-01", 100)
    early, later, recovery, again, both = [dates[i].date().isoformat() for i in [-31, -16, -11, -6, -1]]
    for when in (early, later):
        for event in _evaluate_fast_and_overextension_exit(target, when, market, cfg, snap, conn):
            record_event(conn, event)
    assert conn.execute("SELECT count(*) FROM monitoring_event WHERE event_type='overextension_step1'").fetchone()[0] == 1
    assert signal(later)["executed_fraction"] == 0
    assert signal(early)["cross_date"] == signal(later)["cross_date"]
    assert signal(recovery)["status"] == "watch" and signal(again)["cross_date"] == again
    assert signal(both)["suggested_fraction"] == 1
    trade("SELL", later, 10, "rebalanceo_peso")
    assert signal(later)["status"] == "exit_step1" and not signal(later)["executed_fraction"]
    sell = trade("SELL", later, 45, validate_exit_reason("overextension_step1"))
    conn.commit()
    conn.close()
    conn = connect(tmp_path / "test.db")
    assert not signal(early)["executed_fraction"]
    assert signal(later)["executed_fraction"] == pytest.approx(.50)
    assert signal(again)["suggested_fraction"] is None
    assert signal(both)["status"] == "exit_step2"
    void_trade(conn, sell)
    assert signal(again)["status"] == "exit_step1" and not signal(again)["executed_fraction"]
    conn.close()


def test_fractional_capacity_and_exact_knife_boundary():
    for dd, atr, stressed in [(-.30, .027, True), (-.29999, .027, False), (-.30, .02699, False)]:
        prof = _entry_profile()
        prof["drawdowns"] = {"drawdown_from_52w_high": dd}
        prof["volatility"]["atr14_pct"] = atr
        plan = planner.build_position_plan(_deep_ctx(), prof, _macro(), .123449)
        assert plan["stressed_regime"] is stressed
        assert sum(t["allocation_pct_of_target"] for t in plan["tranches"]) <= 1 - .123449


def test_personal_ceiling_also_limits_zones_and_breakout_levels():
    prof = _entry_profile(90)
    prof["nearest_resistance_zones"] = [{"lower_bound": 94, "upper_bound": 98}]
    ctx = dict(_deep_ctx(thesis_state="strengthened"), personal_limit=92)
    plan = planner.build_position_plan(ctx, prof, _macro())
    assert plan["pyramiding_plan"]["candidate_resistance"] is None
    ctx["upcoming_events"] = [{"days_away": 1, "date": "2026-11-21", "description": "EPS"}]
    ctx["personal_limit"] = 90
    plan = planner.build_position_plan(ctx, prof, _macro())
    assert plan["tranches"][0]["zone"]["upper_bound"] <= 90


def test_plan_texts_follow_the_english_interface():
    """Conditions, reviews and scenarios of every plan branch are written in the active language."""
    import re

    from src import i18n

    spanish = re.compile(r"[áéíóúñ]|\b(Tesis|Esperar|Mantener|Retroceso|Reserva|Bloqueado|Cierre|Precio|espera)\b")
    pending = _deep_ctx(thesis_state="intact")
    pending["review"]["pending_deep_review"] = True
    pending["review"]["pending_review_triggers"] = ["8-K 5.02"]
    resist = dict(_entry_profile(), nearest_resistance_zones=[{"lower_bound": 92, "upper_bound": 95}])
    cases = [
        (_deep_ctx(thesis_state="strengthened"), resist),  # entry window + pyramiding
        (_deep_ctx(thesis_state="intact", events=[{"date": "2026-11-24", "days_away": 4, "description": "EPS"}]),
         _entry_profile()),  # event pause
        (_deep_ctx(thesis_state="weakened", alert_level=2, alert_label="Possible exit"), _entry_profile()),  # fundamental block
        (pending, _entry_profile()),  # pending review
        (_deep_ctx(thesis_state="intact"), _entry_profile(110)),  # above the ceiling, waiting for supports
    ]
    with i18n.language_context("en"):
        for ctx, prof in cases:
            plan = planner.build_position_plan(ctx, prof, _macro())
            texts = [c for t in plan["tranches"] for c in t["conditions"]] + plan["required_reviews"]
            texts += plan["pyramiding_plan"]["conditions"]
            texts += [v for sc in plan["scenarios"] for v in sc.values()]
            leaks = [t for t in texts if spanish.search(t)]
            assert not leaks, (plan["plan_status"], leaks)
