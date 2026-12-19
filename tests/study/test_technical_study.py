"""Unit tests for pure-numpy ML helpers and causal indicators in `src/study/technical_study.py`."""
from __future__ import annotations

import numpy as np
import pandas as pd

from src.study import technical_study as TS
from src.technical import config as tech_cfg


def test_pure_numpy_models_separate_linear_and_nonlinear_signal():
    rng = np.random.default_rng(42)
    n_tr, n_te = 400, 200
    X_tr = rng.normal(0.0, 1.0, size=(n_tr, 4))
    X_te = rng.normal(0.0, 1.0, size=(n_te, 4))
    # Clear signal on features 0 and 1, pure noise on 2 and 3
    p_tr = 1.0 / (1.0 + np.exp(-(1.8 * X_tr[:, 0] - 1.4 * X_tr[:, 1])))
    p_te = 1.0 / (1.0 + np.exp(-(1.8 * X_te[:, 0] - 1.4 * X_te[:, 1])))
    y_tr = (rng.random(n_tr) < p_tr).astype(np.float64)
    y_te = (rng.random(n_te) < p_te).astype(np.float64)

    b, w = TS._fit_logistic_l2(X_tr, y_tr, reg=2.0)
    auc_log = TS._auc_score(y_te, TS._predict_logistic(X_te, b, w))
    assert auc_log > 0.80

    tree = TS._fit_cart(X_tr, y_tr, max_depth=2, min_leaf=20)
    auc_cart = TS._auc_score(y_te, TS._predict_cart(tree, X_te))
    assert auc_cart > 0.72

    f0, trees, lr = TS._fit_gbdt_clf(X_tr, y_tr, n_trees=20, lr=0.1, max_depth=2, min_leaf=20)
    pred_gbdt = lambda X: TS._predict_gbdt_clf(X, f0, trees, lr)
    auc_gbdt = TS._auc_score(y_te, pred_gbdt(X_te))
    assert auc_gbdt > 0.80

    base_auc, imp_list = TS._permutation_importance_auc(pred_gbdt, X_te, y_te, ["f0", "f1", "noise1", "noise2"], repeats=10)
    assert base_auc > 0.80
    imp = dict(imp_list)
    assert imp["f0"] > 0.08
    assert imp["f1"] > 0.04
    assert abs(imp["noise1"]) < 0.03


def test_causal_indicators_have_zero_lookahead():
    dates = pd.bdate_range("2022-01-03", periods=320)
    rng = np.random.default_rng(7)
    close = 100.0 * np.exp(np.cumsum(0.0005 + 0.015 * rng.standard_normal(len(dates))))
    df = pd.DataFrame({
        "date": dates,
        "open": close * 0.998,
        "high": close * 1.012,
        "low": close * 0.988,
        "close": close,
        "adj": close,
        "volume": np.full(len(dates), 1_000_000.0),
    })
    spy_c = 400.0 * np.exp(np.cumsum(0.0003 + 0.009 * rng.standard_normal(len(dates))))
    spy = pd.DataFrame({
        "close": spy_c,
        "adj": spy_c,
        "sma200": pd.Series(spy_c).rolling(200, min_periods=200).mean().values,
    }, index=dates)
    vix_s = pd.Series(18.0, index=dates)
    tcfg = tech_cfg.load()

    full_ind = TS._build_ticker_frame(df, spy, vix_s, tcfg)
    trunc_ind = TS._build_ticker_frame(df.iloc[:250].copy(), spy.iloc[:250].copy(), vix_s.iloc[:250], tcfg)

    # Future shock after day 250 must NOT alter any day <= 249 indicator
    df_shock = df.copy()
    df_shock.loc[250:, ["open", "high", "low", "close", "adj"]] *= 0.2
    shock_ind = TS._build_ticker_frame(df_shock, spy, vix_s, tcfg)

    for col in ("sma20", "sma50", "sma200", "rsi14", "atr14_pct", "dd_52w", "sma_20w", "sma_30w", "sma_40w", "sma_50w"):
        v_trunc = trunc_ind[col].iloc[249]
        v_shock = shock_ind[col].iloc[249]
        v_full = full_ind[col].iloc[249]
        if pd.notna(v_trunc):
            assert np.isclose(v_trunc, v_full, rtol=1e-9, atol=1e-9), f"Lookahead detected in {col}"
            assert np.isclose(v_shock, v_full, rtol=1e-9, atol=1e-9), f"Future shock leaked into {col}"

    # A missing ordinary Friday is not replaced with Thursday or skipped inside the SMA.
    gap = pd.Timestamp("2022-11-11")
    missing = TS._build_ticker_frame(df[df.date != gap], spy, vix_s, tcfg)
    assert pd.isna(missing.loc["2022-11-14", "wk_close"])
    assert pd.isna(missing.loc["2022-11-18", "sma_20w"])


def test_weekly_fixed_and_atr_use_the_same_cross_after_missing_session_and_trim_only_once():
    dates = pd.bdate_range("2025-01-02", "2026-05-29")
    fridays = pd.date_range("2026-01-09", "2026-05-29", freq="W-FRI").strftime("%Y-%m-%d").tolist()
    n = len(fridays)
    sd = {"combined": np.full((1, n), 90.), "quality": np.full((1, n), 80.),
          "valuation_profitable": np.full((1, n), 20.), "flags": np.full((1, n), 3), "filings": {}}
    ws = {"tickers": ["TEST"], "ciks": ["0000000001"], "strategies": {"mid-large": sd}}
    dates = dates.drop(pd.Timestamp(fridays[1]))
    frame = pd.DataFrame(index=dates)
    for column in ("adj", "close", "low", "wk_close", "sma_30w", "sma_50w"):
        frame[column] = 100.
    frame.loc[fridays[0]:, "sma_30w"] = 101.
    frame.loc[fridays[3], "sma_30w"] = 99.
    frame.loc[fridays[-1], "sma_50w"] = 101.
    frame["atr14_pct"] = .045
    frame["causal_sup1"] = 75.
    frame["adj"] = 100.
    frame.loc[fridays[-1], "adj"] = 110.
    frames = {"TEST": frame}
    benchmark = pd.Series(1., index=dates)
    packed = TS._pack_arrays(frames, benchmark, benchmark)
    for variant, share in [("SMA_FIXED", .50), ("SMA_ATR", .60)]:
        sim = TS._simulate_tech_portfolio("mid-large", ws, fridays, lambda *_: True, None, frames,
                                          packed, np.ones(n), np.ones(n), entry_mode="P0_LUMP100",
                                          exit_2step=variant, use_spy_idle=False)
        assert sim["s1_trims"] == 1 and sim["sells"] == 1
        assert sim["trims"][0]["fraction"] == share
        assert sim["trims"][0]["date"] == fridays[2]
        assert np.isclose(sim["nav"][-1], .9 + .1 * (1 - .0015) ** 2 * (share + 1.1 * (1 - share)))
