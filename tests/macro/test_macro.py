"""Behavioral unit tests for src/macro/ (100% deterministic, zero network)."""
from datetime import date, timedelta

from src.macro import config as macro_cfg, engine, explain, report


def _make_series(values, end_date="2026-11-27"):
    d0 = date.fromisoformat(end_date)
    n = len(values)
    return [((d0 - timedelta(days=n - 1 - i)).isoformat(), float(v)) for i, v in enumerate(values)]


def _complete(series):
    # Reports need every decisive source, even in tests targeting only one signal.
    inputs = {k: _make_series([v] * 260) for k, v in
              dict(qqq=400, iwm=200, spy=500, vix=18, vix3m=19, ccc_oas=7).items()}
    return {**inputs, **series}


def test_panic_and_credit_stress_triggers_watchlist_and_reduces_small_caps():
    cfg = macro_cfg.load()
    n = 260
    # High real rates (2.5%), credit stress (HY 6.5% jumping +1.5 pts in 1m), VIX 34 in backwardation, SPY -14% drawdown
    hy_vals = [4.5] * (n - 25) + [5.0 + 1.5 * i / 24 for i in range(25)]
    spy_vals = [500.0] * (n - 30) + [500.0 - 70.0 * i / 29 for i in range(30)]
    series = {
        "us10y": _make_series([4.7] * n),
        "us10y_real": _make_series([2.5] * n),
        "curve_10y_2y": _make_series([-0.3] * 200 + [0.2] * 60),
        "hy_oas": _make_series(hy_vals),
        "bbb_oas": _make_series([2.4] * n),
        "vix": _make_series([18.0] * (n - 5) + [34.0] * 5),
        "vix3m": _make_series([20.0] * (n - 5) + [30.0] * 5),
        "spy": _make_series(spy_vals),
    }
    snap = engine.evaluate(_complete(series), "2026-11-27", internal={}, cfg=cfg)
    assert snap["rates"]["level"] == "altos"
    assert snap["credit"]["state"] == "estres"
    assert snap["credit"]["sharp_widening_1m"] is True
    assert snap["curve"]["state"] == "empinandose_tras_inversion"
    assert snap["tactical"]["vix_state"] == "panico"
    assert snap["tactical"]["vix_backwardation"] is True
    assert snap["tactical"]["spy_state"] == "correccion"
    assert snap["tactical"]["alert_level"] == 2          # VIX >= 28 and backwardation: Tensión
    assert snap["technical_contract"]["stressed_tranches"] is True

    # Soft allocation shifts toward Value and away from Small Caps, always bounded and summing to 1.0
    w = snap["allocation"]["suggested_weights"]
    assert abs(sum(w.values()) - 1.0) < 1e-6
    assert w["VALUE_INVESTING"] > cfg["allocation"]["base_weights"]["VALUE_INVESTING"]
    assert w["SMALL_CAP_ASYMMETRY"] < cfg["allocation"]["base_weights"]["SMALL_CAP_ASYMMETRY"]
    assert w["SMALL_CAP_ASYMMETRY"] >= cfg["allocation"]["min_weight"]

    md = report.render_markdown(snap)
    assert "Aviso Macro nivel 2 — Tensión" in md
    assert "No es asesoramiento financiero" in md
    assert "comprar" not in md.lower() and "vender" not in md.lower()


def test_complacency_low_rates_relaxed_credit_tilts_toward_growth_and_small():
    cfg = macro_cfg.load()
    n = 260
    series = {
        "us10y": _make_series([3.0] * (n - 70) + [3.0 - 0.6 * i / 69 for i in range(70)]),
        "us10y_real": _make_series([0.3] * n),
        "curve_10y_2y": _make_series([0.8] * n),
        "hy_oas": _make_series([3.0] * n),
        "bbb_oas": _make_series([1.1] * n),
        "vix": _make_series([12.5] * n),
        "vix3m": _make_series([15.5] * n),
        "spy": _make_series([400.0 + i * 0.5 for i in range(n)]),
    }
    internal = {
        "VALUE_INVESTING": {"strategy_version": "2.0.0", "data_cutoff": "2026-11-22", "survivors": 546,
                            "selected_valuation_median": 95.4, "deep_analysed": 3, "deep_weighted_return_median": 0.127},
    }
    snap = engine.evaluate(_complete(series), "2026-11-27", internal=internal, cfg=cfg)
    assert snap["rates"]["level"] == "bajos"
    assert snap["rates"]["trend_3m"] == "bajando"
    assert snap["credit"]["state"] == "relajado"
    assert snap["curve"]["state"] == "normal"
    assert snap["tactical"]["vix_state"] == "complacencia"
    assert snap["tactical"]["spy_state"] == "alcista"
    assert snap["tactical"]["alert_level"] == 0

    w = snap["allocation"]["suggested_weights"]
    assert abs(sum(w.values()) - 1.0) < 1e-6
    assert w["MID_LARGE_COMPOUNDER"] > cfg["allocation"]["base_weights"]["MID_LARGE_COMPOUNDER"]
    assert w["SMALL_CAP_ASYMMETRY"] > cfg["allocation"]["base_weights"]["SMALL_CAP_ASYMMETRY"]
    assert snap["technical_contract"]["alert_level"] == 0
    assert "VALUE_INVESTING" in report.render_markdown(snap)


def test_empty_series_does_not_crash():
    snap = engine.evaluate({}, "2026-11-27", internal={})
    assert snap["rates"]["level"] == "sin_dato"
    assert snap["credit"]["state"] == "sin_dato"
    assert snap["tactical"]["alert_level"] == 0
    assert abs(sum(snap["allocation"]["suggested_weights"].values()) - 1.0) < 1e-6
    assert "Lectura incompleta" in report.render_markdown(snap)
    assert "Aviso Macro nivel" not in report.render_markdown(snap)


def test_credit_3m_jump_triggers_alert_and_watchlist_even_in_normal_level():
    cfg = macro_cfg.load()
    n = 260
    # HY OAS stays below hy_tense (4.75%) at 3.80%, flat over 1m, but jumped +1.15 pts over 3m (63 days)
    hy_vals = [2.65] * (n - 64) + [2.65 + 1.15 * min(1.0, i / 40.0) for i in range(64)]
    series = {
        "us10y": _make_series([4.0] * n),
        "us10y_real": _make_series([1.5] * n),
        "curve_10y_2y": _make_series([0.4] * n),
        "hy_oas": _make_series(hy_vals),
        "bbb_oas": _make_series([1.2] * n),
        "vix": _make_series([18.0] * n),
        "vix3m": _make_series([20.0] * n),
        "spy": _make_series([500.0] * n),
    }
    snap = engine.evaluate(_complete(series), "2026-11-27", internal={}, cfg=cfg)
    assert snap["credit"]["state"] == "normal"
    assert snap["credit"]["sharp_widening_1m"] is False
    assert snap["credit"]["sharp_widening_3m"] is True
    assert snap["credit"]["sharp_widening"] is True
    assert snap["tactical"]["alert_level"] == 1          # credit widening alone: Vigilancia
    assert snap["technical_contract"]["hy_sharp_widening_3m"] is True
    assert snap["technical_contract"]["stressed_tranches"] is False
    md = report.render_markdown(snap)
    assert "salto rápido 3m" in md
    assert "Aviso Macro nivel 1 — Vigilancia" in md


def test_explain_validator_and_filler_enforce_grounding_and_citations():
    cfg = macro_cfg.load()
    n = 260
    series = {
        "us10y": _make_series([4.85] * n),
        "us10y_real": _make_series([2.70] * n),
        "curve_10y_2y": _make_series([0.25] * n),
        "hy_oas": _make_series([2.65] * (n - 64) + [3.80] * 64),
        "bbb_oas": _make_series([1.25] * n),
        "vix": _make_series([23.8] * n),
        "vix3m": _make_series([23.8] * n),
        "spy": _make_series([730.0] * n),
    }
    snap = engine.evaluate(_complete(series), "2026-11-27", internal={}, cfg=cfg)
    vals = explain.markers(snap, cfg)
    headlines = [
        {"id": "N1", "date": "2026-11-27", "source": "Reuters", "headline": "Oil rises on geopolitical talks", "summary": "..."},
        {"id": "N2", "date": "2026-11-27", "source": "CNBC", "headline": "Treasury yields hold near highs", "summary": "..."},
    ]
    valid_ids = {"N1", "N2"}

    good = {
        "plain_reading": (
            "Los tipos reales siguen altos en {M:us10y_real} y el diferencial High Yield ha subido {M:hy_chg_3m} "
            "en 3 meses hasta {M:hy_oas}, con el VIX en {M:vix}. "
            "Para dinero nuevo, el reparto orientativo prioriza Value ({M:w_value}) sobre Growth ({M:w_growth}) y Small ({M:w_small})."
        ),
        "events_and_risks": [
            {
                "event": "Repunte energético por tensiones geopolíticas",
                "why_it_matters": "Un petróleo más caro puede mantener los tipos altos más tiempo; contexto informativo, no señal definitiva.",
                "evidence": ["N1", "N2"],
            }
        ],
        "scenario_triggers": [
            "Deterioro adicional si el High Yield supera {M:th_hy_tense} o el VIX alcanza {M:th_vix_panic}.",
            "Alivio si el tipo real a 10 años cae por debajo de {M:th_real_high} y el S&P 500 supera la media de 200 sesiones.",
        ],
    }
    assert explain.validate_explanation(good, vals, valid_ids, cfg) == []
    filled = explain.fill_explanation(good, vals, headlines)
    assert "{" not in filled["plain_reading"]
    assert "2,70 %" in filled["plain_reading"]
    assert "4,75 %" in filled["scenario_triggers"][0]
    assert len(filled["events_and_risks"][0]["sources"]) == 2

    snap["llm_commentary"] = filled
    snap["news_count"] = 2
    md = report.render_markdown(snap)
    assert "## 5. Lectura integrada y contexto de actualidad (LLM)" in md
    assert "Reuters" in md

    # Rejects stray numbers, bad marker, bad news ID, and forbidden advice words
    bad = {
        "plain_reading": "Los tipos están al 4,85 % y conviene comprar acciones baratas ({M:no_existe}).",
        "events_and_risks": [
            {"event": "Riesgo inventado", "why_it_matters": "Impacto fuerte.", "evidence": ["N99"]}
        ],
        "scenario_triggers": ["Solo uno"],
    }
    errs = explain.validate_explanation(bad, vals, valid_ids, cfg)
    joined = " | ".join(errs)
    assert "no existe" in joined
    assert "cifras escritas a mano" in joined
    assert "comprar" in joined
    assert "N99" in joined
    assert "entre 2 y 4" in joined


def test_credit_direction_short_rates_iwm_qqq_pullback_and_internal_thermometer():
    cfg = macro_cfg.load()
    n = 260
    # 1. Tense HY easing (-1.0 pt over 3m) + 2Y falling + IWM -14% pullback (SPY flat) -> Small Caps boosted & Macro alert
    hy_easing = [6.2] * (n - 64) + [6.2 - 1.0 * i / 63 for i in range(64)]  # ends at 5.2% (tenso, estrechandose)
    us2y_falling = [4.5] * (n - 64) + [4.5 - 0.7 * i / 63 for i in range(64)]
    iwm_pull = [220.0] * (n - 30) + [220.0 - 31.0 * i / 29 for i in range(30)]  # -14.1% drawdown
    qqq_pull = [500.0] * (n - 30) + [500.0 - 85.0 * i / 29 for i in range(30)]  # -17.0% drawdown
    series = {
        "us2y": _make_series(us2y_falling),
        "us10y": _make_series([4.0] * n),
        "us10y_real": _make_series([1.4] * n),
        "curve_10y_2y": _make_series([0.2] * n),
        "hy_oas": _make_series(hy_easing),
        "bbb_oas": _make_series([1.5] * n),
        "ccc_oas": _make_series([10.5] * (n - 64) + [10.5 - 1.2 * i / 63 for i in range(64)]),
        "nfci": _make_series([-0.2] * n),
        "vix": _make_series([19.0] * n),
        "vix3m": _make_series([21.0] * n),
        "spy": _make_series([500.0] * n),
        "qqq": _make_series(qqq_pull),
        "iwm": _make_series(iwm_pull),
    }
    snap = engine.evaluate(series, "2026-11-27", internal={}, cfg=cfg)
    assert snap["rates"]["us2y_trend_3m"] == "bajando"
    assert snap["credit"]["state"] == "tenso"
    assert snap["credit"]["direction"] == "estrechandose"
    assert snap["tactical"]["spy_state"] == "alcista"
    assert snap["tactical"]["iwm_state"] == "correccion"
    assert snap["tactical"]["qqq_state"] == "correccion"
    assert snap["tactical"]["alert_level"] == 1          # index pullbacks without credit stress: Vigilancia
    assert snap["allocation"]["suggested_weights"]["SMALL_CAP_ASYMMETRY"] > cfg["allocation"]["base_weights"]["SMALL_CAP_ASYMMETRY"]

    # 2. Internal thermometer: attractive DEEP return in Small (+16% vs 11% hurdle) & stretched Value (+7.5% vs 9%)
    neutral_series = {
        "us2y": _make_series([3.5] * n),
        "us10y": _make_series([4.0] * n),
        "us10y_real": _make_series([1.4] * n),
        "curve_10y_2y": _make_series([0.5] * n),
        "hy_oas": _make_series([4.0] * n),
        "bbb_oas": _make_series([1.3] * n),
        "ccc_oas": _make_series([8.0] * n),
        "nfci": _make_series([-0.3] * n),
        "vix": _make_series([17.0] * n),
        "vix3m": _make_series([19.0] * n),
        "spy": _make_series([500.0] * n),
        "qqq": _make_series([500.0] * n),
        "iwm": _make_series([220.0] * n),
    }
    internal = {
        "VALUE_INVESTING": {"strategy_version": "2.2.0", "data_cutoff": "2026-11-22", "survivors": 600,
                            "selected_count": 2, "manual_eligible_count": 5, "deep_analysed": 3, "deep_weighted_return_median": 0.075},
        "MID_LARGE_COMPOUNDER": {"strategy_version": "4.0.0", "data_cutoff": "2026-11-22", "survivors": 300,
                                 "selected_count": 0, "manual_eligible_count": 0, "deep_analysed": 0, "deep_weighted_return_median": None},
        "SMALL_CAP_ASYMMETRY": {"strategy_version": "4.0.0", "data_cutoff": "2026-11-22", "survivors": 145,
                                "selected_count": 1, "manual_eligible_count": 4, "deep_analysed": 2, "deep_weighted_return_median": 0.16,
                                "deep_asymmetry_median": 0.55},
    }
    # By default (v2.3.0+), internal thermometer is disabled so allocation depends purely on market signals
    snap_default = engine.evaluate(neutral_series, "2026-11-27", internal=internal, cfg=cfg)
    assert snap_default["allocation"]["suggested_weights"] == cfg["allocation"]["base_weights"]
    assert not any("Termómetro interno" in r for r in snap_default["allocation"]["reasons"])

    # When explicitly enabled in config, internal thermometer adjusts weights as configured
    import copy
    cfg_on = copy.deepcopy(cfg)
    cfg_on["allocation"]["internal_thermometer"]["enabled"] = True
    snap_int = engine.evaluate(neutral_series, "2026-11-27", internal=internal, cfg=cfg_on)
    w_int = snap_int["allocation"]["suggested_weights"]
    assert w_int["SMALL_CAP_ASYMMETRY"] > cfg["allocation"]["base_weights"]["SMALL_CAP_ASYMMETRY"]
    assert w_int["VALUE_INVESTING"] < cfg["allocation"]["base_weights"]["VALUE_INVESTING"]
    assert any("Termómetro interno" in r for r in snap_int["allocation"]["reasons"])
    md = report.render_markdown(snap_int)
    assert "+55 %" in md and "Bono EE. UU. 2 años" in md and "Russell 2000 (IWM" in md


def test_fetch_csv_merge_preserves_history_and_short_history_is_flagged(tmp_path):
    from src.macro import fetch

    p = tmp_path / "fred_BAMLH0A0HYM2.csv"
    fetch._write_csv(p, [("2021-06-30", 3.10), ("2022-06-30", 5.87), ("2024-01-02", 3.40)])
    # Vendor returns only rolling 3y window (missing 2021/2022), with updated 2024 value
    fetch._write_csv(p, [("2024-01-02", 3.45), ("2026-12-02", 3.50)])
    pts = fetch._parse_csv(p, "2026-12-04")
    by_d = dict(pts)
    assert by_d["2021-06-30"] == 3.10 and by_d["2022-06-30"] == 5.87
    assert by_d["2024-01-02"] == 3.45 and by_d["2026-12-02"] == 3.50

    # Short history (<5y) gets marked with (3a*) in report so rolling vendor percentiles never mislead
    short_hy = _make_series([3.0 + (i % 10) * 0.05 for i in range(400)], end_date="2026-11-27")
    snap = engine.evaluate(_complete({"hy_oas": short_hy}), "2026-11-27", internal={})
    assert snap["credit"]["hy_oas"]["short_history"] is True
    assert "a*)" in report.render_markdown(snap)


def test_mid_large_compounders_no_high_real_rate_penalty_but_react_to_rate_velocity_qqq_and_fast_valuation():
    cfg = macro_cfg.load()
    n = 260
    base_neutral = {
        "us2y": _make_series([4.0] * n),
        "us10y": _make_series([4.6] * n),
        "us10y_real": _make_series([2.3] * n),   # high real rates, stable (no fast jump)
        "curve_10y_2y": _make_series([0.6] * n),
        "hy_oas": _make_series([4.0] * n),
        "bbb_oas": _make_series([1.3] * n),
        "ccc_oas": _make_series([8.0] * n),
        "nfci": _make_series([-0.3] * n),
        "vix": _make_series([17.0] * n),
        "vix3m": _make_series([19.0] * n),
        "spy": _make_series([500.0] * n),
        "qqq": _make_series([500.0] * n),
        "iwm": _make_series([220.0] * n),
    }
    # 1. Stable high real rates do NOT penalize MID_LARGE_COMPOUNDER
    snap_hi = engine.evaluate(base_neutral, "2026-11-27", internal={}, cfg=cfg)
    assert snap_hi["rates"]["level"] == "altos"
    assert snap_hi["rates"]["real_trend_3m"] == "estables"
    assert snap_hi["allocation"]["suggested_weights"]["MID_LARGE_COMPOUNDER"] == cfg["allocation"]["base_weights"]["MID_LARGE_COMPOUNDER"]

    # 2. Fast-rising real rates (+0.60 pts in 3m) DO pressure compounders & small caps
    fast_real = dict(base_neutral)
    fast_real["us10y_real"] = _make_series([1.7] * (n - 64) + [1.7 + 0.6 * i / 63 for i in range(64)])
    snap_vel = engine.evaluate(fast_real, "2026-11-27", internal={}, cfg=cfg)
    assert snap_vel["rates"]["real_trend_3m"] == "subiendo"
    assert snap_vel["allocation"]["suggested_weights"]["MID_LARGE_COMPOUNDER"] < cfg["allocation"]["base_weights"]["MID_LARGE_COMPOUNDER"]

    # 3. QQQ -18% pullback boosts compounders from market alone; internal FAST valuation only acts when enabled
    qqq_dip = dict(base_neutral)
    qqq_dip["us10y_real"] = _make_series([1.2] * n)
    qqq_dip["qqq"] = _make_series([500.0] * (n - 30) + [500.0 - 90.0 * i / 29 for i in range(30)])
    int_att = {"MID_LARGE_COMPOUNDER": {"strategy_version": "4.0.0", "data_cutoff": "2026-11-22", "survivors": 300,
                                        "selected_count": 2, "manual_eligible_count": 10, "selected_valuation_median": 88.0,
                                        "deep_analysed": 0, "deep_weighted_return_median": None}}
    snap_dip_mkt = engine.evaluate(qqq_dip, "2026-11-27", internal=int_att, cfg=cfg)
    assert snap_dip_mkt["tactical"]["qqq_state"] == "correccion"
    assert snap_dip_mkt["allocation"]["suggested_weights"]["MID_LARGE_COMPOUNDER"] > cfg["allocation"]["base_weights"]["MID_LARGE_COMPOUNDER"]

    import copy
    cfg_on = copy.deepcopy(cfg)
    cfg_on["allocation"]["internal_thermometer"]["enabled"] = True
    snap_dip = engine.evaluate(qqq_dip, "2026-11-27", internal=int_att, cfg=cfg_on)
    assert snap_dip["allocation"]["suggested_weights"]["MID_LARGE_COMPOUNDER"] >= 0.48

    int_str = {"MID_LARGE_COMPOUNDER": {"strategy_version": "4.0.0", "data_cutoff": "2026-11-22", "survivors": 300,
                                        "selected_count": 0, "manual_eligible_count": 5, "selected_valuation_median": 48.0,
                                        "deep_analysed": 0, "deep_weighted_return_median": None}}
    snap_str = engine.evaluate({**base_neutral, "us10y_real": _make_series([1.2] * n)}, "2026-11-27", internal=int_str, cfg=cfg_on)
    assert snap_str["allocation"]["suggested_weights"]["MID_LARGE_COMPOUNDER"] < cfg["allocation"]["base_weights"]["MID_LARGE_COMPOUNDER"]


def _alert_series(vix, spy_drop=0.0, hy_jump=0.0, n=260):
    return {
        "hy_oas": _make_series([3.5] * (n - 25) + [3.5 + hy_jump * i / 24 for i in range(25)]),
        "vix": _make_series([18.0] * (n - 5) + [vix] * 5),
        "vix3m": _make_series([50.0] * n),
        "spy": _make_series([500.0] * (n - 30) + [500.0 * (1 - spy_drop * i / 29) for i in range(30)]),
    }


def test_macro_alert_has_three_levels():
    cfg = macro_cfg.load()
    lv = lambda **kw: engine.evaluate(_alert_series(**kw), "2026-11-27", internal={}, cfg=cfg)["tactical"]
    assert lv(vix=18.0)["alert_level"] == 0
    assert lv(vix=24.0)["alert_level"] == 1                       # VIX 22-28: Vigilancia
    assert lv(vix=18.0, spy_drop=0.12)["alert_level"] == 1        # S&P 500 -12 %: Vigilancia
    assert lv(vix=18.0, hy_jump=1.5)["alert_level"] == 1          # credit widening alone
    assert lv(vix=18.0, spy_drop=0.12, hy_jump=1.5)["alert_level"] == 2   # credit + index fall: Tensión
    assert lv(vix=30.0)["alert_level"] == 2                       # VIX >= 28
    assert lv(vix=30.0, spy_drop=0.22)["alert_level"] == 3        # S&P 500 -22 % with VIX >= 28: Pánico
    top = lv(vix=45.0)
    assert top["alert_level"] == 3 and top["alert_label"] == "Pánico"
    assert "disciplina" in top["note"]


def test_bbb_spread_alone_can_put_credit_in_stress():
    cfg = macro_cfg.load()
    th = cfg["thresholds"]["credit"]
    calm_hy = {"value": th["hy_relaxed"] - 0.5}
    none = {"value": None}
    stressed = engine._evaluate_credit(calm_hy, {"value": th["bbb_stress"]}, none, none, cfg)
    tense = engine._evaluate_credit(calm_hy, {"value": th["bbb_tense"]}, none, none, cfg)
    assert stressed["state"] == "estres"
    assert tense["state"] == "tenso"


def test_macro_snapshot_uses_only_comparable_observations_and_unrounded_thresholds():
    day = "2026-11-27"
    raw = {"vix": [(day, 20.399), ("2026-11-30", 45)], "vix3m": [(day, 20)],
           "spy": [("2026-11-26", 100), (day, 90.001)]}
    snap = engine.evaluate(raw, day, internal={})
    assert snap["technical_contract"]["alert_level"] == 0
    raw["vix"].append((day, 20.4))
    assert engine.evaluate(raw, day, internal={})["technical_contract"]["alert_level"] == 2
    raw["vix3m"] = [("2026-11-20", 15)]
    assert engine.evaluate(raw, day, internal={})["technical_contract"]["alert_level"] == 0
    assert engine._relative_return([("a", 100), ("b", 200), ("c", 110)], [("a", 50), ("c", 55)], 1) == 0


def test_alert_transitions_and_disabled_thermometer():
    for value, expected in [(21.99, 0), (22, 1), (27.99, 1), (28, 2), (39.99, 2), (40, 3), (18, 0)]:
        data = {"vix": _make_series([value])}
        base = engine.evaluate(data, "2026-11-27", internal={})
        extreme = engine.evaluate(data, "2026-11-27", internal={
            "VALUE_INVESTING": {"deep_analysed": 100, "deep_weighted_return_median": 1.0}})
        assert base["allocation"] == extreme["allocation"]
        assert base["technical_contract"]["alert_level"] == expected
        assert base["technical_contract"]["stressed_tranches"] == (expected >= 2)


def test_credit_reason_identifies_ccc_when_hy_is_flat():
    data = {"ccc_oas": _make_series([8] * 64 + [9.5], "2026-11-25"), "hy_oas": _make_series([4] * 65, "2026-11-25")}
    tactical = engine.evaluate(data, "2026-11-27", internal={})["tactical"]
    assert tactical["alert_level"] == 1 and "CCC" in tactical["note"]


def test_english_alert_identifies_credit_and_index():
    from src import i18n

    with i18n.language_context("en"):
        raw = _alert_series(18., spy_drop=.12, hy_jump=1.5)
        note = engine.evaluate(raw, "2026-11-27", internal={})["tactical"]["note"]
        assert "S&P 500" in note and "widening" in note and "corrección" not in note


def test_update_without_reading_keeps_the_days_llm_reading_only_while_its_figures_hold(tmp_path, monkeypatch):
    """Home's update (no LLM) or an assistant without answer must not erase the day's published reading,
    and must not keep it once the figures it was written on change."""
    from src import db, state

    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "federales.db")
    cfg = macro_cfg.load()
    n = 260

    def snap_with(vix):
        series = {
            "us10y": _make_series([4.85] * n), "us10y_real": _make_series([2.70] * n),
            "curve_10y_2y": _make_series([0.25] * n), "hy_oas": _make_series([3.0] * n),
            "bbb_oas": _make_series([1.25] * n), "vix": _make_series([vix] * n),
            "vix3m": _make_series([vix + 1] * n), "spy": _make_series([730.0] * n),
        }
        return engine.evaluate(series, "2026-11-27", internal={}, cfg=cfg)

    first = snap_with(18.0)
    reading = {"plain_reading": "Calm market.", "events_and_risks": [], "scenario_triggers": []}
    first.update(explain_status="done", llm_commentary=reading, explain_llm_key="k1", explain_basis=explain.basis(first))
    conn = db.connect()
    state.save_macro_snapshot(conn, first, charts={})
    conn.close()

    same = snap_with(18.0)
    same["explain_status"] = "off"
    engine._keep_same_day_reading(same)
    assert same["llm_commentary"] == reading and same["explain_status"] == "done"

    moved = snap_with(31.0)
    moved["explain_status"] = "waiting"
    engine._keep_same_day_reading(moved)
    assert "llm_commentary" not in moved and moved["explain_status"] == "waiting"


def test_reading_markers_use_the_number_format_of_the_reading_language():
    from src import i18n

    cfg = macro_cfg.load()
    n = 260
    series = {
        "us10y": _make_series([4.0] * 200 + [4.9] * 60), "us10y_real": _make_series([2.8] * n),
        "curve_10y_2y": _make_series([0.2] * n), "hy_oas": _make_series([2.7] * 196 + [3.7] * 64),
        "bbb_oas": _make_series([1.2] * n), "vix": _make_series([20.4] * n), "vix3m": _make_series([22.0] * n),
        "spy": _make_series([719.1] * n),
    }
    snap = engine.evaluate(series, "2026-11-27", internal={}, cfg=cfg)
    with i18n.language_context("es"):
        es = explain.markers(snap, cfg)
    with i18n.language_context("en"):
        en = explain.markers(snap, cfg)
    import re

    assert re.fullmatch(r"[+-]\d+,\d\d puntos", es["M:hy_chg_3m"]) and es["M:spy"] == "719,10 $"
    assert re.fullmatch(r"[+-]\d+\.\d\d pts", en["M:hy_chg_3m"]) and en["M:spy"] == "$719.10"
    assert es["M:vix_pctl"].startswith("percentil ") and en["M:vix_pctl"].startswith("percentile ")
    assert not any("," in v or "puntos" in v or v.endswith(" $") for v in en.values())
