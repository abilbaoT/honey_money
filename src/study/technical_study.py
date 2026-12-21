"""Empirical point-in-time study of the technical engine (Task 3C — Option B).

Uses the weekly FAST and DEEP pipeline and daily Yahoo Finance OHLCV (zero Twelve Data calls).
The historical split is `2012-2018` discovery and `2019-2026` temporal validation:

1. **Block 1 — Bottom / base-building detection** (especially Small Caps & downtrends):
   tests weekly SMAs (`20w / 30w / 40w [=200d] / 50w / 200w`), flat/rising slope, and
   range consolidation above the moving average vs immediate entry and skipping downtrends.
2. **Block 2 — Interpretable pattern discovery (pure `numpy`, zero external ML deps):**
   standardized L2 Logistic Regression, shallow CART decision trees (`max_depth=2..3`),
   lightweight GBDT (`depth=2`) and OOS permutation importance trained strictly on
   `2012-2018` and evaluated out-of-sample on `2019-2026` for:
   - useful pullback (`>= 5 %` / `>= 8 %` within 60d before rallying `+10 %`),
   - falling-knife risk (`max drawdown <= -20 %` in 6m),
   - 12-month SPY-relative return & risk-adjusted asymmetry.
3. **Block 3 — Entry plan simulation (episode-level + 10-slot portfolio with BIL A1 / SPY A2):**
   `100 %` immediate vs historical planner (`40/30/30`, `25/37.5/37.5` stressed, pause when
   extended, causal pivot supports) vs tranches with time expiry (`4w/8w/12w`), pure short DCA,
   bottom-filter entries, and OOS adaptive plans.
4. **Block 4 — 2-step technical overextension exit (`trend_exit`):**
   `100 %` on weekly SMA break vs 2-step splits (`50/50`, `60/40`, `40/60`, with/without ATR shift)
   and Step-1 triggers (causal structural support `-0.5 ATR`, `SMA 20w`, respected uptrend SMA,
   distribution volume + falling SMA50).
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import math
from pathlib import Path
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from src.screening.config.settings import settings
from src.screening.parallel import worker_count
from src.study import exit_study as ES, growth_study, panel, weekly
from src.technical.config import exit_policy, exit_split_base, load as load_tech_cfg
from src.technical.indicators import add_all_indicators, resample_weekly, week_end_session
from src.technical.planner import adjusted_step1_share

logger = logging.getLogger(__name__)

TRAIN_END = "2018-12-31"
OOS_START = "2019-01-01"

FEATURE_COLS: Tuple[str, ...] = (
    "close_vs_sma20",
    "close_vs_sma50",
    "close_vs_sma200",
    "dist_sma20_atr",
    "dist_sma50_atr",
    "rsi14",
    "adx14",
    "di_diff",
    "sma50_slope",
    "sma200_slope",
    "atr14_pct",
    "atr_comp_ratio",
    "rv20",
    "dd_52w",
    "rs_63d",
    "rs_252d",
    "ud_vol_20d",
    "gap_p95",
    "vix",
    "spy_above_200",
    "below_sma40w",
    "consolidating_8w",
)


def _out_dir() -> Path:
    d = settings.DATA_DIR / "studies" / "technical_study"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _sf(x: Any) -> Optional[float]:
    if x is None:
        return None
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# 1. OHLCV cache via Yahoo Finance (zero Twelve Data calls)
# ---------------------------------------------------------------------------

def _collect_candidate_universe(ws: Dict[str, Any]) -> List[str]:
    tickers = ws["tickers"]
    want: set = {"SPY", "BIL", "^VIX"}
    for sk, spec in ES.STRATEGY_SPECS.items():
        sd = ws["strategies"][sk]
        comb = sd["combined"]
        qual = sd["quality"]
        mask = np.isfinite(comb) & (comb >= spec["threshold"]) & np.isfinite(qual) & (qual >= spec["min_quality"])
        for i in range(mask.shape[0]):
            if mask[i, :].any() and tickers[i]:
                want.add(str(tickers[i]).upper())
    return sorted(want)


def load_or_fetch_ohlcv(
    symbols: Sequence[str],
    tag: str,
    start: str = "2008-01-01",
    offline: bool = False,
    chunk: int = 50,
) -> pd.DataFrame:
    """Download/cache split-adjusted daily OHLCV + Adj Close for candidate tickers via yfinance."""
    cache_path = settings.CACHE_DIR / "study" / f"ohlcv_technical_{tag}.parquet"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    if offline and not cache_path.is_file():
        # The OHLCV is a raw input, independent of the weekly scoring code and profile.
        sources = list(cache_path.parent.glob("ohlcv_technical_*.parquet"))
        if len(sources) != 1:
            raise FileNotFoundError(f"No unique offline OHLCV source for {cache_path.name}")
        cache_path = sources[0]
        logger.info("Using archived raw OHLCV: %s", cache_path.name)
    have = pd.read_parquet(cache_path) if cache_path.is_file() else pd.DataFrame(
        columns=["date", "ticker", "open", "high", "low", "close", "adj", "volume"]
    )
    have_syms = set(have["ticker"].unique()) if not have.empty else set()
    missing = [s for s in symbols if s not in have_syms]
    if missing and not offline:
        import yfinance as yf

        logger.info("Downloading daily OHLCV via yfinance for %d symbols (from %s)...", len(missing), start)
        parts: List[pd.DataFrame] = []
        for i in range(0, len(missing), chunk):
            batch = missing[i : i + chunk]
            try:
                df = yf.download(
                    batch if len(batch) > 1 else batch[0],
                    start=start,
                    interval="1d",
                    auto_adjust=False,
                    actions=False,
                    group_by="ticker",
                    progress=False,
                    threads=True,
                )
            except Exception as exc:
                logger.warning("OHLCV batch %d failed: %s", i // chunk + 1, exc)
                continue
            for sym in batch:
                if isinstance(df.columns, pd.MultiIndex):
                    if sym not in df.columns.get_level_values(0):
                        continue
                    sub = df[sym]
                else:
                    sub = df if len(batch) == 1 else None
                if sub is None or "Close" not in sub or sub["Close"].dropna().empty:
                    continue
                sub = sub.dropna(subset=["Close"]).copy()
                adj_col = sub["Adj Close"] if "Adj Close" in sub.columns else sub["Close"]
                out = pd.DataFrame({
                    "date": pd.to_datetime(sub.index).tz_localize(None),
                    "ticker": sym,
                    "open": pd.to_numeric(sub.get("Open", sub["Close"]), errors="coerce"),
                    "high": pd.to_numeric(sub.get("High", sub["Close"]), errors="coerce"),
                    "low": pd.to_numeric(sub.get("Low", sub["Close"]), errors="coerce"),
                    "close": pd.to_numeric(sub["Close"], errors="coerce"),
                    "adj": pd.to_numeric(adj_col, errors="coerce"),
                    "volume": pd.to_numeric(sub.get("Volume", 0.0), errors="coerce").fillna(0.0),
                })
                out["open"] = out["open"].fillna(out["close"])
                out["high"] = out["high"].fillna(out["close"])
                out["low"] = out["low"].fillna(out["close"])
                out["adj"] = out["adj"].fillna(out["close"])
                out = out[out["close"] > 0]
                if not out.empty:
                    parts.append(out)
            time.sleep(0.25)
        if parts:
            add_df = pd.concat(parts, ignore_index=True)
            have = pd.concat([have, add_df], ignore_index=True) if not have.empty else add_df
            have = have.drop_duplicates(subset=["ticker", "date"], keep="last").sort_values(["ticker", "date"]).reset_index(drop=True)
            have.to_parquet(cache_path, index=False)
            logger.info("Cached OHLCV for %d tickers (%d rows) at %s", have["ticker"].nunique(), len(have), cache_path)
    have = have.loc[have.ticker.isin(symbols) & (have.date >= pd.Timestamp(start))].copy()
    have.attrs["source"] = cache_path.name
    return have


# ---------------------------------------------------------------------------
# 2. Causal daily & weekly feature engine (reuses src/technical/indicators.py)
# ---------------------------------------------------------------------------

def _build_ticker_frame(
    df_t: pd.DataFrame,
    spy_df: pd.DataFrame,
    vix_s: pd.Series,
    tcfg: Dict[str, Any],
) -> pd.DataFrame:
    """Strictly causal daily indicators + mapped completed weekly SMAs + causal pivot supports."""
    d = df_t.sort_values("date").drop_duplicates(subset=["date"]).reset_index(drop=True)
    d = d.rename(columns={"date": "datetime"})
    feat = add_all_indicators(d, tcfg)
    feat["date"] = pd.to_datetime(feat["datetime"])
    feat = feat.set_index("date", drop=False)

    c = feat["close"]
    atr = feat["atr14"].replace(0.0, np.nan)
    feat["dist_sma20_atr"] = (c - feat["sma20"]) / atr
    feat["dist_sma50_atr"] = (c - feat["sma50"]) / atr
    feat["di_diff"] = feat["adx14_plus_di"] - feat["adx14_minus_di"]
    feat["sma50_slope"] = feat["sma50_slope_20d_ann"]
    feat["sma200_slope"] = feat["sma200_slope_63d_ann"]
    feat["rv20"] = feat["realized_volatility_20d"]
    feat["ud_vol_20d"] = feat["up_down_volume_ratio_20d"]
    feat["gap_p95"] = feat["gap_abs_p95_252d"]

    m20 = feat["atr14_pct"].rolling(20, min_periods=20).mean()
    m60 = feat["atr14_pct"].rolling(60, min_periods=60).mean()
    feat["atr_comp_ratio"] = m20 / m60.replace(0.0, np.nan)

    # 52-week drawdown
    roll_hi252 = feat["high"].rolling(252, min_periods=60).max()
    feat["dd_52w"] = c / roll_hi252 - 1.0

    # Relative strength vs SPY (63d and 252d)
    spy_c = spy_df["adj"].reindex(feat.index).ffill()
    spy_sma200 = spy_df["sma200"].reindex(feat.index).ffill()
    spy_raw = spy_df["close"].reindex(feat.index).ffill()
    feat["rs_63d"] = (feat["adj"] / feat["adj"].shift(63) - 1.0) - (spy_c / spy_c.shift(63) - 1.0)
    feat["rs_252d"] = (feat["adj"] / feat["adj"].shift(252) - 1.0) - (spy_c / spy_c.shift(252) - 1.0)
    feat["spy_above_200"] = (spy_raw > spy_sma200).astype(float)
    feat["vix"] = vix_s.reindex(feat.index).ffill()

    # Preserve missing weeks as gaps, including a trailing week with no Friday print.
    labels = pd.date_range(feat.index[0], feat.index[-1] + pd.offsets.Week(weekday=4), freq="W-FRI")
    wk = resample_weekly(d, labels[-1].date().isoformat()).set_index("datetime").reindex(labels)
    wc = wk["close"]
    for w in (10, 20, 30, 40, 50, 200):
        wk[f"sma_{w}w"] = wc.rolling(w, min_periods=w).mean()
        # Annualized slope over 8 weeks (or 12w for 200w)
        sw = 12 if w == 200 else 8
        wk[f"sma_{w}w_slope"] = (wk[f"sma_{w}w"] / wk[f"sma_{w}w"].shift(sw) - 1.0) * (52.0 / sw)
        above = (wc > wk[f"sma_{w}w"]).astype(int)
        # Consecutive weeks above SMA
        streak = np.zeros(len(above), dtype=int)
        cur = 0
        for idx, val in enumerate(above.values):
            cur = cur + 1 if val == 1 else 0
            streak[idx] = cur
        wk[f"above_{w}w_streak"] = streak

    # 8-week range width & 12-week higher-low check (strictly causal on completed weeks)
    wk["range_8w_pct"] = (wk["high"].rolling(8, min_periods=6).max() / wk["low"].rolling(8, min_periods=6).min().replace(0.0, np.nan)) - 1.0
    wk["low_4w"] = wk["low"].rolling(4, min_periods=4).min()
    wk["low_prev_8w"] = wk["low"].shift(4).rolling(8, min_periods=6).min()
    wk["higher_low_12w"] = (wk["low_4w"] > wk["low_prev_8w"]).astype(float)

    # Map each completed week's Friday stats forward to subsequent daily bars (causal: week ending Fri t is known at Fri t close)
    wk_cols = [
        "close", "range_8w_pct", "higher_low_12w",
        *[f"sma_{w}w" for w in (10, 20, 30, 40, 50, 200)],
        *[f"sma_{w}w_slope" for w in (20, 30, 40, 50, 200)],
        *[f"above_{w}w_streak" for w in (20, 30, 40, 50, 200)],
    ]
    wk_renamed = wk[wk_cols].rename(columns={"close": "wk_close"})
    # A Friday holiday closes the week on its preceding exchange session.
    wk_renamed.index = pd.to_datetime([week_end_session(d.date()) for d in wk.index])
    mapped = wk_renamed.reindex(feat.index, method="ffill")
    for col in mapped.columns:
        feat[col] = mapped[col]

    feat["below_sma40w"] = (feat["close"] < feat["sma_40w"]).astype(float)
    feat["consolidating_8w"] = (
        (feat["above_40w_streak"] >= 4)
        & (feat["range_8w_pct"] <= 0.25)
        & (feat["higher_low_12w"] == 1.0)
    ).astype(float)

    # Causal pivot low supports (confirmed ONLY after `r=3` bars to guarantee zero lookahead!)
    lows = feat["low"].values
    n = len(lows)
    l_w = int(tcfg["rules"]["structure"]["pivot_left_window"])
    r_w = int(tcfg["rules"]["structure"]["pivot_right_window"])
    sup1 = np.full(n, np.nan)
    sup2 = np.full(n, np.nan)
    recent_pivots: List[float] = []
    close_arr = feat["close"].values
    atr_arr = feat["atr14"].values
    for i in range(l_w + r_w, n):
        p = i - r_w  # pivot candidate confirmed on bar i
        win = lows[p - l_w : p + r_w + 1]
        if lows[p] == np.min(win) and np.isfinite(lows[p]):
            recent_pivots.append(float(lows[p]))
            if len(recent_pivots) > 20:
                recent_pivots.pop(0)
        px = close_arr[i]
        av = atr_arr[i] if np.isfinite(atr_arr[i]) and atr_arr[i] > 0 else px * 0.02
        # Distinct causal support levels at least 0.35 ATR below current price
        below_lvls = sorted({round(v, 4) for v in recent_pivots if v <= px - 0.35 * av}, reverse=True)
        # Cluster nearby pivots within 0.5 ATR
        clustered: List[float] = []
        for lv in below_lvls:
            if not clustered or (clustered[-1] - lv) >= 0.5 * av:
                clustered.append(lv)
        if clustered:
            sup1[i] = clustered[0]
        if len(clustered) >= 2:
            sup2[i] = clustered[1]
    feat["causal_sup1"] = sup1
    feat["causal_sup2"] = sup2

    # Extension status matching `profile.py::calculate_extension`
    er = tcfg["rules"]["extension"]
    d20 = feat["dist_sma20_atr"]
    d50 = feat["dist_sma50_atr"]
    rsi = feat["rsi14"]
    hi_ext = (d20 >= er["highly_extended_sma20_atr"]).astype(int) + (d50 >= er["highly_extended_sma50_atr"]).astype(int) + (rsi >= er["highly_extended_rsi"]).astype(int)
    ext = (d20 >= er["extended_sma20_atr"]).astype(int) + (d50 >= er["extended_sma50_atr"]).astype(int) + (rsi >= er["extended_rsi"]).astype(int)
    feat["is_extended"] = ((hi_ext >= 3) | (ext >= 2)).astype(int)
    feat["is_highly_extended"] = (hi_ext >= 3).astype(int)

    # Downtrend flag (close < SMA200 OR close < SMA40w with falling slope)
    feat["in_downtrend"] = (
        (feat["close"] < feat["sma200"])
        | ((feat["close"] < feat["sma_40w"]) & (feat["sma_40w_slope"] < -0.02))
    ).astype(int)

    return feat


# ---------------------------------------------------------------------------
# 3. Pure-numpy interpretable ML models (zero external ML deps)
# ---------------------------------------------------------------------------

def _auc_score(y_true: np.ndarray, y_score: np.ndarray) -> float:
    mask = np.isfinite(y_true) & np.isfinite(y_score)
    y = y_true[mask]
    s = y_score[mask]
    n_pos = int(np.sum(y == 1))
    n_neg = int(np.sum(y == 0))
    if n_pos == 0 or n_neg == 0:
        return 0.5
    order = np.argsort(s)
    ranks = np.empty_like(order, dtype=float)
    ranks[order] = np.arange(1, len(s) + 1, dtype=float)
    # Handle ties with average rank
    s_sorted = s[order]
    i = 0
    while i < len(s_sorted):
        j = i
        while j + 1 < len(s_sorted) and s_sorted[j + 1] == s_sorted[i]:
            j += 1
        if j > i:
            avg_r = 0.5 * (i + j) + 1.0
            ranks[order[i : j + 1]] = avg_r
        i = j + 1
    sum_pos = float(np.sum(ranks[y == 1]))
    return (sum_pos - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg)


def _prep_xy(df: pd.DataFrame, cols: Sequence[str], target: str) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    X = df[list(cols)].to_numpy(dtype=float)
    y = df[target].to_numpy(dtype=float)
    med = np.nanmedian(X, axis=0)
    med = np.where(np.isfinite(med), med, 0.0)
    inds = np.where(~np.isfinite(X))
    X = X.copy()
    X[inds] = np.take(med, inds[1])
    mu = X.mean(axis=0)
    sd = X.std(axis=0)
    sd = np.where(sd > 1e-9, sd, 1.0)
    return X, y, mu, sd


def _fit_logistic_l2(X_std: np.ndarray, y: np.ndarray, reg: float = 5.0, max_iter: int = 25) -> Tuple[float, np.ndarray]:
    """Exact IRLS (Newton-Raphson) L2-regularized logistic regression in pure numpy."""
    n, p = X_std.shape
    Xa = np.hstack([np.ones((n, 1)), X_std])
    w = np.zeros(p + 1, dtype=float)
    pen = np.eye(p + 1) * reg
    pen[0, 0] = 1e-6
    for _ in range(max_iter):
        z = np.clip(Xa @ w, -25.0, 25.0)
        pr = 1.0 / (1.0 + np.exp(-z))
        W = np.clip(pr * (1.0 - pr), 1e-6, 0.25)
        grad = Xa.T @ (pr - y) + pen @ w
        H = (Xa.T * W) @ Xa + pen
        try:
            step = np.linalg.solve(H, grad)
        except np.linalg.LinAlgError:
            break
        w -= step
        if float(np.max(np.abs(step))) < 1e-6:
            break
    return float(w[0]), w[1:]


def _predict_logistic(X_std: np.ndarray, b: float, w: np.ndarray) -> np.ndarray:
    z = np.clip(b + X_std @ w, -25.0, 25.0)
    return 1.0 / (1.0 + np.exp(-z))


def _fit_ridge(X_std: np.ndarray, y: np.ndarray, reg: float = 20.0) -> Tuple[float, np.ndarray]:
    n, p = X_std.shape
    Xa = np.hstack([np.ones((n, 1)), X_std])
    pen = np.eye(p + 1) * reg
    pen[0, 0] = 1e-6
    w = np.linalg.solve(Xa.T @ Xa + pen, Xa.T @ y)
    return float(w[0]), w[1:]


def _fit_cart(
    X: np.ndarray,
    y: np.ndarray,
    max_depth: int = 2,
    min_leaf: int = 40,
    is_clf: bool = True,
) -> Dict[str, Any]:
    """Exact shallow CART tree in pure numpy (Gini for binary clf, MSE for regression)."""
    def _imp(yv: np.ndarray) -> float:
        if len(yv) == 0:
            return 0.0
        if is_clf:
            p = float(np.mean(yv))
            return 2.0 * p * (1.0 - p)
        return float(np.var(yv))

    def _build(idx: np.ndarray, depth: int) -> Dict[str, Any]:
        yv = y[idx]
        node_val = float(np.mean(yv)) if len(yv) else 0.0
        node = {"leaf": True, "val": node_val, "n": int(len(idx))}
        if depth >= max_depth or len(idx) < 2 * min_leaf or _imp(yv) < 1e-8:
            return node
        base_imp = _imp(yv)
        best_gain = 1e-5
        best_split = None
        n_cur = len(idx)
        for f in range(X.shape[1]):
            col = X[idx, f]
            qs = np.unique(np.quantile(col, np.linspace(0.15, 0.85, 11)))
            for th in qs:
                left_m = col <= th
                n_l = int(np.sum(left_m))
                n_r = n_cur - n_l
                if n_l < min_leaf or n_r < min_leaf:
                    continue
                gain = base_imp - (n_l / n_cur) * _imp(yv[left_m]) - (n_r / n_cur) * _imp(yv[~left_m])
                if gain > best_gain:
                    best_gain = gain
                    best_split = (f, float(th), idx[left_m], idx[~left_m])
        if best_split is None:
            return node
        f, th, l_idx, r_idx = best_split
        return {
            "leaf": False,
            "feat": f,
            "thresh": th,
            "val": node_val,
            "n": int(n_cur),
            "left": _build(l_idx, depth + 1),
            "right": _build(r_idx, depth + 1),
        }

    return _build(np.arange(len(y)), 0)


def _predict_cart(tree: Dict[str, Any], X: np.ndarray) -> np.ndarray:
    out = np.empty(len(X), dtype=float)
    for i in range(len(X)):
        node = tree
        while not node["leaf"]:
            node = node["left"] if X[i, node["feat"]] <= node["thresh"] else node["right"]
        out[i] = node["val"]
    return out


def _describe_cart_leaves(
    tree: Dict[str, Any],
    cols: Sequence[str],
    X_tr: np.ndarray,
    y_tr: np.ndarray,
    X_te: np.ndarray,
    y_te: np.ndarray,
    ex_tr: np.ndarray,
    ex_te: np.ndarray,
) -> List[Dict[str, Any]]:
    leaves: List[Dict[str, Any]] = []

    def _walk(node: Dict[str, Any], conds: List[str], m_tr: np.ndarray, m_te: np.ndarray) -> None:
        if node["leaf"]:
            leaves.append({
                "rule": " AND ".join(conds) if conds else "ALL",
                "n_train": int(np.sum(m_tr)),
                "rate_train": float(np.mean(y_tr[m_tr])) if np.any(m_tr) else None,
                "ex12_train": float(np.nanmedian(ex_tr[m_tr])) if np.any(m_tr) else None,
                "n_oos": int(np.sum(m_te)),
                "rate_oos": float(np.mean(y_te[m_te])) if np.any(m_te) else None,
                "ex12_oos": float(np.nanmedian(ex_te[m_te])) if np.any(m_te) else None,
            })
            return
        fname = cols[node["feat"]]
        th = node["thresh"]
        l_tr = m_tr & (X_tr[:, node["feat"]] <= th)
        l_te = m_te & (X_te[:, node["feat"]] <= th)
        _walk(node["left"], conds + [f"{fname} <= {th:.3f}"], l_tr, l_te)
        _walk(node["right"], conds + [f"{fname} > {th:.3f}"], m_tr & (~l_tr), m_te & (~l_te))

    _walk(tree, [], np.ones(len(X_tr), dtype=bool), np.ones(len(X_te), dtype=bool))
    return leaves


def _fit_gbdt_clf(
    X: np.ndarray,
    y: np.ndarray,
    n_trees: int = 50,
    lr: float = 0.06,
    max_depth: int = 2,
    min_leaf: int = 35,
) -> Tuple[float, List[Dict[str, Any]], float]:
    """Lightweight logistic Gradient Boosted Trees in pure numpy."""
    p0 = float(np.clip(np.mean(y), 1e-4, 1.0 - 1e-4))
    f0 = math.log(p0 / (1.0 - p0))
    F = np.full(len(y), f0, dtype=float)
    trees: List[Dict[str, Any]] = []
    for _ in range(n_trees):
        pr = 1.0 / (1.0 + np.exp(-np.clip(F, -20.0, 20.0)))
        resid = y - pr  # negative gradient of log-loss
        tree = _fit_cart(X, resid, max_depth=max_depth, min_leaf=min_leaf, is_clf=False)
        pred = _predict_cart(tree, X)
        F += lr * pred * 4.0  # Newton-approx scaling (1 / (p*(1-p)) ~ 4)
        trees.append(tree)
    return f0, trees, lr


def _predict_gbdt_clf(X: np.ndarray, f0: float, trees: List[Dict[str, Any]], lr: float) -> np.ndarray:
    F = np.full(len(X), f0, dtype=float)
    for t in trees:
        F += lr * _predict_cart(t, X) * 4.0
    return 1.0 / (1.0 + np.exp(-np.clip(F, -20.0, 20.0)))


def _permutation_importance_auc(
    predict_fn,
    X_te: np.ndarray,
    y_te: np.ndarray,
    cols: Sequence[str],
    seed: int = 42,
    repeats: int = 5,
) -> Tuple[float, List[Tuple[str, float]]]:
    rng = np.random.default_rng(seed)
    base_auc = _auc_score(y_te, predict_fn(X_te))
    imps: List[Tuple[str, float]] = []
    for j, cname in enumerate(cols):
        drops = []
        for _ in range(repeats):
            Xp = X_te.copy()
            rng.shuffle(Xp[:, j])
            drops.append(base_auc - _auc_score(y_te, predict_fn(Xp)))
        imps.append((cname, float(np.mean(drops))))
    imps.sort(key=lambda x: x[1], reverse=True)
    return base_auc, imps


# ---------------------------------------------------------------------------
# 4. Episode builder (strictly point-in-time across all 3 strategies)
# ---------------------------------------------------------------------------

def _entry_verdict(dataset):
    """Evaluate only actual candidates, never silently pass an absent or stale DEEP verdict."""
    dataset["evaluate"] = weekly.deep_for_week(dataset)

    def passes(sk, i, w):
        return ES._passes_entry_veto(dataset, sk, i, w)

    return passes


def build_episodes(
    ws: Dict[str, Any],
    fridays: List[str],
    passes_entry,
    frames: Dict[str, pd.DataFrame],
    spy_df: pd.DataFrame,
    bil_df: pd.DataFrame,
) -> pd.DataFrame:
    """Build signal-level episode panel with day-0 features + forward outcomes (2012-2026)."""
    tickers = ws["tickers"]
    ciks = ws["ciks"]
    spy_adj = spy_df["adj"]
    bil_adj = bil_df["adj"]
    rows: List[Dict[str, Any]] = []

    for sk, spec in ES.STRATEGY_SPECS.items():
        sd = ws["strategies"][sk]
        comb = sd["combined"]
        qual = sd["quality"]
        vprof = sd.get("valuation_profitable")
        mask = np.isfinite(comb) & (comb >= spec["threshold"]) & np.isfinite(qual) & (qual >= spec["min_quality"])

        for i in range(mask.shape[0]):
            tk = str(tickers[i] or "").upper()
            if tk not in frames:
                continue
            df_t = frames[tk]
            idx_dates = df_t.index
            ws_idx = np.flatnonzero(mask[i, :])
            if len(ws_idx) == 0:
                continue
            last_w = -999
            for w in ws_idx:
                if w - last_w < 13:
                    continue
                fri = fridays[w]
                # Find first trading day strictly on or after signal Friday (signal known at Friday close -> execute next trading day!)
                pos = int(idx_dates.searchsorted(pd.Timestamp(fri), side="right"))
                if pos <= 0 or pos >= len(df_t):
                    continue
                sig_pos = pos - 1  # Friday (or last bar <= Friday) — zero lookahead!
                if idx_dates[sig_pos].date() != week_end_session(pd.Timestamp(fri).date()):
                    continue
                row_sig = df_t.iloc[sig_pos]
                if pd.isna(row_sig.get("sma50")) or pd.isna(row_sig.get("atr14")):
                    continue
                if not passes_entry(sk, i, int(w)):
                    continue

                entry_dt = idx_dates[pos]
                entry_c = float(df_t["close"].iloc[pos])
                entry_adj = float(df_t["adj"].iloc[pos])
                if not (entry_c > 0 and entry_adj > 0):
                    continue

                # Forward windows from pos (strictly for target labels)
                fwd_60 = df_t.iloc[pos + 1 : min(len(df_t), pos + 61)]
                fwd_126 = df_t.iloc[pos + 1 : min(len(df_t), pos + 127)]
                fwd_252 = df_t.iloc[pos + 1 : min(len(df_t), pos + 253)]

                # Useful pullback: drops >= 5% or >= 8% BEFORE rallying +10%
                pb5 = pb8 = 0
                if len(fwd_60) == 60:
                    lows_r = fwd_60["low"].values / entry_c - 1.0
                    highs_r = fwd_60["high"].values / entry_c - 1.0
                    ran_away = False
                    for lo_r, hi_r in zip(lows_r, highs_r):
                        if lo_r <= -0.05 and not ran_away:
                            pb5 = 1
                        if lo_r <= -0.08 and not ran_away:
                            pb8 = 1
                        if hi_r >= 0.10:
                            ran_away = True
                            break

                else:
                    pb5 = pb8 = np.nan
                dd_6m = float(fwd_126["low"].min() / entry_c - 1.0) if len(fwd_126) == 126 else np.nan
                knife_6m = int(dd_6m <= -0.20) if np.isfinite(dd_6m) else np.nan

                # 6m & 12m total return vs SPY
                spy_e = spy_adj.asof(entry_dt)
                ret_6m = ex_6m = ret_12m = ex_12m = dd_12m = np.nan
                if len(fwd_126) == 126 and pd.notna(spy_e) and spy_e > 0:
                    end6_dt = fwd_126.index[-1]
                    spy_6 = spy_adj.asof(end6_dt)
                    ret_6m = float(fwd_126["adj"].iloc[-1] / entry_adj - 1.0)
                    if pd.notna(spy_6):
                        ex_6m = ret_6m - float(spy_6 / spy_e - 1.0)
                if len(fwd_252) == 252 and pd.notna(spy_e) and spy_e > 0:
                    end12_dt = fwd_252.index[-1]
                    spy_12 = spy_adj.asof(end12_dt)
                    ret_12m = float(fwd_252["adj"].iloc[-1] / entry_adj - 1.0)
                    dd_12m = float(fwd_252["low"].min() / entry_c - 1.0)
                    if pd.notna(spy_12):
                        ex_12m = ret_12m - float(spy_12 / spy_e - 1.0)

                rec: Dict[str, Any] = {
                    "strategy": sk,
                    "ticker": tk,
                    "cik": ciks[i],
                    "signal_date": fri,
                    "entry_date": entry_dt.strftime("%Y-%m-%d"),
                    "sig_pos": sig_pos,
                    "entry_pos": pos,
                    "week_idx": int(w),
                    "split": "train" if fri <= TRAIN_END else "oos",
                    "observed_60": fwd_60.index[-1] if len(fwd_60) == 60 else pd.NaT,
                    "observed_126": fwd_126.index[-1] if len(fwd_126) == 126 else pd.NaT,
                    "observed_252": fwd_252.index[-1] if len(fwd_252) == 252 else pd.NaT,
                    "combined": float(comb[i, w]),
                    "quality": float(qual[i, w]),
                    "vprof": float(vprof[i, w]) if (vprof is not None and np.isfinite(vprof[i, w])) else np.nan,
                    "is_extended": int(row_sig["is_extended"]),
                    "is_highly_extended": int(row_sig["is_highly_extended"]),
                    "in_downtrend": int(row_sig["in_downtrend"]),
                    "pb5_60d": pb5,
                    "pb8_60d": pb8,
                    "dd_6m": dd_6m,
                    "knife_6m": knife_6m,
                    "ret_6m": ret_6m,
                    "ex_6m": ex_6m,
                    "ret_12m": ret_12m,
                    "ex_12m": ex_12m,
                    "dd_12m": dd_12m,
                }
                for fc in FEATURE_COLS:
                    rec[fc] = _sf(row_sig.get(fc))
                rows.append(rec)
                last_w = w
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# 5. Fast numpy array pack + Block 1 — Bottom / Base-Building Rules
# ---------------------------------------------------------------------------

_ARR_COLS: Tuple[str, ...] = (
    "close", "high", "low", "adj", "sma20", "sma50", "sma200", "atr14", "atr14_pct",
    "atr_comp_ratio", "vix", "dd_52w", "causal_sup1", "causal_sup2", "is_extended", "in_downtrend",
    "wk_close", "range_8w_pct", "higher_low_12w", "sma50_slope", "ud_vol_20d",
    "sma_20w", "sma_30w", "sma_40w", "sma_50w", "sma_200w",
    "sma_30w_slope", "sma_40w_slope",
    "above_20w_streak", "above_30w_streak", "above_40w_streak", "above_50w_streak", "above_200w_streak",
)


def _pack_arrays(
    frames: Dict[str, pd.DataFrame],
    spy_adj: pd.Series,
    bil_adj: pd.Series,
) -> Dict[str, Dict[str, np.ndarray]]:
    packed: Dict[str, Dict[str, np.ndarray]] = {}
    for tk, df_t in frames.items():
        d: Dict[str, np.ndarray] = {}
        for col in _ARR_COLS:
            if col in df_t.columns:
                d[col] = df_t[col].to_numpy(dtype=float)
            else:
                d[col] = np.full(len(df_t), np.nan, dtype=float)
        d["spy_adj"] = spy_adj.reindex(df_t.index, method="ffill").to_numpy(dtype=float)
        d["bil_adj"] = bil_adj.reindex(df_t.index, method="ffill").to_numpy(dtype=float)
        packed[tk] = d
    return packed


def _check_bottom_rule_arr(arr: Dict[str, np.ndarray], pos: int, rule: str, is_small: bool) -> bool:
    """Strictly causal O(1) numpy check whether bar `pos` satisfies bottom/consolidation rule."""
    if rule == "B0_IMMEDIATE":
        return True
    if rule == "B1_SMA20W_2W":
        return arr["above_20w_streak"][pos] >= 2.0
    if rule == "B1_SMA30W_2W":
        return arr["above_30w_streak"][pos] >= 2.0
    if rule == "B1_SMA40W_2W":
        return arr["above_40w_streak"][pos] >= 2.0
    if rule == "B1_SMA40W_4W":
        return arr["above_40w_streak"][pos] >= 4.0
    if rule == "B1_SMA50W_2W":
        return arr["above_50w_streak"][pos] >= 2.0
    if rule == "B1_SMA200W_2W":
        if not np.isfinite(arr["sma_200w"][pos]):
            return arr["above_40w_streak"][pos] >= 2.0
        return arr["above_200w_streak"][pos] >= 2.0
    if rule == "B2_SMA30W_FLAT":
        sl = arr["sma_30w_slope"][pos]
        return arr["above_30w_streak"][pos] >= 2.0 and np.isfinite(sl) and sl >= -0.02
    if rule == "B2_SMA40W_FLAT":
        sl = arr["sma_40w_slope"][pos]
        return arr["above_40w_streak"][pos] >= 2.0 and np.isfinite(sl) and sl >= -0.02
    if rule == "B3_RANGE_SMA30W":
        rw = arr["range_8w_pct"][pos]
        max_rw = 0.30 if is_small else 0.22
        return (
            arr["above_30w_streak"][pos] >= 4.0
            and np.isfinite(rw) and rw <= max_rw
            and arr["higher_low_12w"][pos] == 1.0
        )
    if rule == "B3_RANGE_SMA40W":
        rw = arr["range_8w_pct"][pos]
        max_rw = 0.30 if is_small else 0.22
        return (
            arr["above_40w_streak"][pos] >= 4.0
            and np.isfinite(rw) and rw <= max_rw
            and arr["higher_low_12w"][pos] == 1.0
        )
    if rule == "B3_COMP_SMA40W":
        acr = arr["atr_comp_ratio"][pos]
        return (
            arr["above_40w_streak"][pos] >= 2.0
            and np.isfinite(acr) and acr <= 0.90
            and arr["higher_low_12w"][pos] == 1.0
        )
    return False


def run_block1_bottoms(
    ep_df: pd.DataFrame,
    packed: Dict[str, Dict[str, np.ndarray]],
) -> Dict[str, Any]:
    """Evaluate bottom/consolidation filters on downtrend episodes (`in_downtrend == 1`)."""
    rules = [
        "B0_IMMEDIATE",
        "B1_SMA20W_2W",
        "B1_SMA30W_2W",
        "B1_SMA40W_2W",
        "B1_SMA40W_4W",
        "B1_SMA50W_2W",
        "B1_SMA200W_2W",
        "B2_SMA30W_FLAT",
        "B2_SMA40W_FLAT",
        "B3_RANGE_SMA30W",
        "B3_RANGE_SMA40W",
        "B3_COMP_SMA40W",
        "B4_SKIP_DOWNTREND",
    ]
    max_wait_days = 100  # ~20 weeks max wait cap
    horizon = 252        # 12-month total evaluation window from original signal date

    out: Dict[str, Any] = {}
    for sk in ES.STRATEGY_SPECS:
        sub = ep_df[(ep_df["strategy"] == sk) & (ep_df["in_downtrend"] == 1) & ep_df["ex_12m"].notna()].copy()
        is_small = sk == "small"
        rows_out = []
        ep_rows = list(sub.itertuples(index=False))
        big_total = int((sub["ret_12m"] >= 0.50).sum())
        for rule in rules:
            res_all, res_tr, res_oos = [], [], []
            waits, dds, trig_flags = [], [], []
            missed_big = 0
            for r in ep_rows:
                arr = packed[r.ticker]
                adj = arr["adj"]
                cls = arr["close"]
                lo = arr["low"]
                spy = arr["spy_adj"]
                bil = arr["bil_adj"]
                p0 = int(r.entry_pos)
                p_end = min(len(adj) - 1, p0 + horizon)
                if p_end - p0 < 180 or not (np.isfinite(spy[p0]) and np.isfinite(spy[p_end]) and np.isfinite(bil[p0]) and np.isfinite(bil[p_end])):
                    continue
                spy_r = spy[p_end] / spy[p0] - 1.0
                bil_r_full = bil[p_end] / bil[p0] - 1.0

                if rule == "B4_SKIP_DOWNTREND":
                    tot_r = bil_r_full
                    dd = 0.0
                    triggered = False
                    wait_d = horizon
                else:
                    trig_pos = None
                    p_lim = min(p_end, p0 + max_wait_days + 1)
                    for p in range(p0, p_lim):
                        if _check_bottom_rule_arr(arr, p - 1, rule, is_small):
                            trig_pos = p
                            break
                    if trig_pos is None:
                        tot_r = bil_r_full
                        dd = 0.0
                        triggered = False
                        wait_d = max_wait_days
                    else:
                        cash_r = (bil[trig_pos] / bil[p0] - 1.0) if trig_pos > p0 else 0.0
                        stk_r = adj[p_end] / adj[trig_pos] - 1.0
                        tot_r = (1.0 + cash_r) * (1.0 + stk_r) - 1.0
                        dd = float(np.min(lo[trig_pos : p_end + 1]) / cls[trig_pos] - 1.0)
                        triggered = True
                        wait_d = trig_pos - p0

                if not triggered and r.ret_12m >= 0.50:
                    missed_big += 1
                ex = tot_r - spy_r
                res_all.append((tot_r, ex))
                if r.split == "train":
                    res_tr.append((tot_r, ex))
                else:
                    res_oos.append((tot_r, ex))
                waits.append(wait_d)
                dds.append(dd)
                trig_flags.append(1 if triggered else 0)

            rows_out.append({
                "rule": rule,
                "n": len(res_all),
                "trigger_pct": float(np.mean(trig_flags)) if trig_flags else 0.0,
                "med_wait_days": float(np.median(waits)) if waits else 0.0,
                "mean_ret_12m": float(np.mean([x[0] for x in res_all])) if res_all else None,
                "mean_ex_all": float(np.mean([x[1] for x in res_all])) if res_all else None,
                "mean_ex_train": float(np.mean([x[1] for x in res_tr])) if res_tr else None,
                "mean_ex_oos": float(np.mean([x[1] for x in res_oos])) if res_oos else None,
                "med_dd": float(np.median(dds)) if dds else None,
                "worst_p10_dd": float(np.quantile(dds, 0.10)) if dds else None,
                "missed_big_winners": missed_big,
                "total_big_winners": big_total,
            })
        out[sk] = {"n_downtrend": len(sub), "rows": rows_out}
    return out


# ---------------------------------------------------------------------------
# 6. Block 2 — Pure-numpy Pattern Discovery (2012-2018 -> 2019-2026 OOS)
# ---------------------------------------------------------------------------

def run_block2_discovery(ep_df: pd.DataFrame) -> Dict[str, Any]:
    """Train interpretable pure-numpy models on 2012-2018 and evaluate strictly OOS on 2019-2026."""
    targets = [
        ("pb5_60d", "Retroceso útil >= 5% (60d antes de +10%)"),
        ("pb8_60d", "Retroceso útil >= 8% (60d antes de +10%)"),
        ("knife_6m", "Cuchillo cayendo (caída máx. <= -20% en 6m)"),
        ("beat_spy_12m", "Supera a SPY a 12 meses"),
    ]
    df = ep_df.copy()
    df["beat_spy_12m"] = np.where(df["ex_12m"].notna(), (df["ex_12m"] > 0.0).astype(float), np.nan)

    scopes: List[Tuple[str, pd.DataFrame]] = [("ALL_STRATEGIES", df)] + [
        (sk, df[df["strategy"] == sk]) for sk in ES.STRATEGY_SPECS
    ]

    results: Dict[str, Any] = {}
    for scope_name, sdf in scopes:
        sc_res: Dict[str, Any] = {}
        for tcol, tlabel in targets:
            sub = sdf[sdf[tcol].notna()].copy()
            horizon = {"knife_6m": 126, "beat_spy_12m": 252}.get(tcol, 60)
            tr = sub[(sub["split"] == "train") & (sub[f"observed_{horizon}"] <= TRAIN_END)]
            te = sub[sub["split"] == "oos"]
            if len(tr) < 60 or len(te) < 40:
                continue
            X_tr_raw, y_tr, mu, sd = _prep_xy(tr, FEATURE_COLS, tcol)
            X_te_raw = te[list(FEATURE_COLS)].to_numpy(dtype=float)
            med = np.nanmedian(X_tr_raw, axis=0)
            inds = np.where(~np.isfinite(X_te_raw))
            X_te_raw = X_te_raw.copy()
            X_te_raw[inds] = np.take(med, inds[1])
            y_te = te[tcol].to_numpy(dtype=float)

            X_tr_std = (X_tr_raw - mu) / sd
            X_te_std = (X_te_raw - mu) / sd

            # 1. Standardized L2 Logistic
            b_lr, w_lr = _fit_logistic_l2(X_tr_std, y_tr, reg=15.0)
            p_lr_tr = _predict_logistic(X_tr_std, b_lr, w_lr)
            p_lr_te = _predict_logistic(X_te_std, b_lr, w_lr)
            auc_lr_tr = _auc_score(y_tr, p_lr_tr)
            auc_lr_te = _auc_score(y_te, p_lr_te)
            top_coefs = sorted(
                [(FEATURE_COLS[j], float(w_lr[j])) for j in range(len(FEATURE_COLS))],
                key=lambda x: abs(x[1]),
                reverse=True,
            )[:6]

            # 2. Shallow CART Tree (max_depth=2)
            min_leaf = max(25, int(len(tr) * 0.10))
            cart = _fit_cart(X_tr_raw, y_tr, max_depth=2, min_leaf=min_leaf, is_clf=True)
            auc_cart_te = _auc_score(y_te, _predict_cart(cart, X_te_raw))
            ex_tr = tr["ex_12m"].to_numpy(dtype=float)
            ex_te = te["ex_12m"].to_numpy(dtype=float)
            leaves = _describe_cart_leaves(cart, FEATURE_COLS, X_tr_raw, y_tr, X_te_raw, y_te, ex_tr, ex_te)

            # 3. Light GBDT (depth=2) + OOS permutation importance
            f0, trees, lr_g = _fit_gbdt_clf(X_tr_raw, y_tr, n_trees=40, lr=0.05, max_depth=2, min_leaf=min_leaf)
            auc_gb_te, perm_imp = _permutation_importance_auc(
                lambda Xm: _predict_gbdt_clf(Xm, f0, trees, lr_g), X_te_raw, y_te, FEATURE_COLS
            )

            sc_res[tcol] = {
                "label": tlabel,
                "n_train": len(tr),
                "n_oos": len(te),
                "base_rate_train": float(np.mean(y_tr)),
                "base_rate_oos": float(np.mean(y_te)),
                "auc_logistic_train": auc_lr_tr,
                "auc_logistic_oos": auc_lr_te,
                "auc_cart2_oos": auc_cart_te,
                "auc_gbdt_oos": auc_gb_te,
                "top_logistic_coefs": top_coefs,
                "top_oos_perm_importance": perm_imp[:6],
                "cart_leaves": leaves,
            }
        results[scope_name] = sc_res
    return results


# ---------------------------------------------------------------------------
# 7. Block 3 — Entry Plan Simulation (Episode-level, BIL A1 & SPY A2)
# ---------------------------------------------------------------------------

def _simulate_entry_plan_episode(
    arr: Dict[str, np.ndarray],
    p0: int,
    p_end: int,
    plan: str,
    is_small: bool,
    cost_bps: float,
) -> Dict[str, Any]:
    """Simulate daily tranche execution from signal execution bar `p0` through `p_end` (pure numpy O(1) lookups)."""
    cost = cost_bps / 10000.0
    cls = arr["close"]
    lo = arr["low"]
    adj = arr["adj"]
    bil = arr["bil_adj"]
    spy = arr["spy_adj"]
    p_sig = p0 - 1
    is_ext = arr["is_extended"][p_sig] == 1.0
    in_dn = arr["in_downtrend"][p_sig] == 1.0
    atr_pct = arr["atr14_pct"][p_sig] if np.isfinite(arr["atr14_pct"][p_sig]) else 0.025
    vix = arr["vix"][p_sig] if np.isfinite(arr["vix"][p_sig]) else 18.0
    is_stressed = (atr_pct >= 0.045) or (vix >= 25.0)
    sup1_0 = arr["causal_sup1"][p_sig] if np.isfinite(arr["causal_sup1"][p_sig]) else None
    sup2_0 = arr["causal_sup2"][p_sig] if np.isfinite(arr["causal_sup2"][p_sig]) else None

    def _eval_tranches(fills: List[Tuple[int, float]]) -> Dict[str, Any]:
        deployed = sum(w for _, w in fills)
        idle_w = max(0.0, 1.0 - deployed)
        bil0, bil_e = bil[p0], bil[p_end]
        spy0, spy_e = spy[p0], spy[p_end]
        end_adj = adj[p_end]

        a1_val = idle_w * (bil_e / bil0)
        a2_val = idle_w * (spy_e / spy0)
        w_entry_px = 0.0
        for ep, w in fills:
            b_wait = (bil[ep] / bil0) if ep > p0 else 1.0
            s_wait = (spy[ep] / spy0) if ep > p0 else 1.0
            stk_mult = (end_adj / adj[ep]) * (1.0 - cost)
            a1_val += w * b_wait * stk_mult
            a2_val += w * s_wait * stk_mult
            w_entry_px += w * cls[ep]
        if fills:
            first_ep = min(ep for ep, _ in fills)
            avg_px = w_entry_px / deployed if deployed > 0 else cls[p0]
            min_lo = float(np.min(lo[first_ep : p_end + 1]))
            dd = min(0.0, (min_lo / avg_px - 1.0) * deployed)
        else:
            dd = 0.0
        spy_r = spy_e / spy0 - 1.0
        return {
            "ret_a1": float(a1_val - 1.0),
            "ex_a1": float((a1_val - 1.0) - spy_r),
            "ret_a2": float(a2_val - 1.0),
            "ex_a2": float((a2_val - 1.0) - spy_r),
            "deployed": float(deployed),
            "dd": float(dd),
        }

    fills: List[Tuple[int, float]] = []
    px0 = cls[p0]

    if plan == "E0_LUMP100":
        fills = [(p0, 1.0)]

    elif plan == "E1_CURRENT_PLANNER":
        weights = (0.25, 0.375, 0.375) if is_stressed else (0.40, 0.30, 0.30)
        next_idx = 0
        if not is_ext:
            fills.append((p0, weights[0]))
            next_idx = 1
        s_targets = [s for s in (sup1_0, sup2_0) if s is not None]
        if is_ext and not s_targets:
            s_targets = [px0 * 0.94, px0 * 0.88]
        t_idx = 0
        p_lim = min(p_end, p0 + 91)
        for p in range(p0 + 1, p_lim):
            if next_idx >= 3 or t_idx >= len(s_targets):
                break
            if lo[p] <= s_targets[t_idx] * 1.01:
                fills.append((p, weights[next_idx]))
                next_idx += 1
                t_idx += 1

    elif plan in ("E2_50_50_EXP4W", "E2_50_50_EXP8W", "E2_50_50_EXP12W"):
        exp_d = {"E2_50_50_EXP4W": 20, "E2_50_50_EXP8W": 40, "E2_50_50_EXP12W": 60}[plan]
        fills.append((p0, 0.50))
        target_px = sup1_0 * 1.01 if (sup1_0 is not None and sup1_0 < px0 * 0.97) else px0 * 0.94
        hit = None
        for p in range(p0 + 1, min(p_end, p0 + exp_d + 1)):
            if lo[p] <= target_px:
                hit = p
                break
        fills.append((hit if hit is not None else min(p_end - 1, p0 + exp_d), 0.50))

    elif plan in ("E2_DCA_4W", "E2_DCA_8W"):
        step = 10 if plan == "E2_DCA_4W" else 20
        for k, w in enumerate((0.34, 0.33, 0.33)):
            fills.append((min(p_end - 1, p0 + k * step), w))

    elif plan in ("E3_BASE_SMA40W", "E3_BASE_SMA30W", "E3_BASE_RANGE40W"):
        b_rule = {
            "E3_BASE_SMA40W": "B1_SMA40W_2W",
            "E3_BASE_SMA30W": "B1_SMA30W_2W",
            "E3_BASE_RANGE40W": "B3_RANGE_SMA40W",
        }[plan]
        if not in_dn:
            fills = [(p0, 1.0)]
        else:
            for p in range(p0, min(p_end, p0 + 101)):
                if _check_bottom_rule_arr(arr, p - 1, b_rule, is_small):
                    fills = [(p, 1.0)]
                    break

    elif plan == "E3_BASE40W_PLUS_50_50":
        if in_dn:
            for p in range(p0, min(p_end, p0 + 101)):
                if _check_bottom_rule_arr(arr, p - 1, "B1_SMA40W_2W", is_small):
                    fills = [(p, 1.0)]
                    break
        elif is_ext:
            fills.append((p0, 0.50))
            target_px = sup1_0 * 1.01 if (sup1_0 is not None and sup1_0 < px0 * 0.97) else px0 * 0.94
            hit = None
            for p in range(p0 + 1, min(p_end, p0 + 31)):
                if lo[p] <= target_px:
                    hit = p
                    break
            fills.append((hit if hit is not None else min(p_end - 1, p0 + 30), 0.50))
        else:
            fills = [(p0, 1.0)]

    elif plan == "E4_EXT_WAIT_ONLY":
        if not is_ext:
            fills = [(p0, 1.0)]
        else:
            s20 = arr["sma20"]
            hit = None
            for p in range(p0 + 1, min(p_end, p0 + 31)):
                s20_v = s20[p - 1]
                trig_lvl = max(px0 * 0.95, s20_v) if np.isfinite(s20_v) else px0 * 0.95
                if lo[p] <= trig_lvl:
                    hit = p
                    break
            fills = [(hit if hit is not None else min(p_end - 1, p0 + 30), 1.0)]

    elif plan == "E4_STRESS_TRANCHES_ONLY":
        if not is_stressed:
            fills = [(p0, 1.0)]
        else:
            fills.append((p0, 0.50))
            target_px = px0 * 0.93
            hit = None
            for p in range(p0 + 1, min(p_end, p0 + 31)):
                if lo[p] <= target_px:
                    hit = p
                    break
            fills.append((hit if hit is not None else min(p_end - 1, p0 + 30), 0.50))

    return _eval_tranches(fills)


def run_block3_entries(
    ep_df: pd.DataFrame,
    packed: Dict[str, Dict[str, np.ndarray]],
) -> Dict[str, Any]:
    plans = [
        "E0_LUMP100",
        "E1_CURRENT_PLANNER",
        "E2_50_50_EXP4W",
        "E2_50_50_EXP8W",
        "E2_50_50_EXP12W",
        "E2_DCA_4W",
        "E2_DCA_8W",
        "E3_BASE_SMA30W",
        "E3_BASE_SMA40W",
        "E3_BASE_RANGE40W",
        "E3_BASE40W_PLUS_50_50",
        "E4_EXT_WAIT_ONLY",
        "E4_STRESS_TRANCHES_ONLY",
    ]
    out: Dict[str, Any] = {}

    for sk, spec in ES.STRATEGY_SPECS.items():
        sub = ep_df[(ep_df["strategy"] == sk) & ep_df["ex_12m"].notna()].copy()
        is_small = sk == "small"
        cost_bps = float(spec["cost_bps"])
        ep_rows = list(sub.itertuples(index=False))
        rows_out = []
        for plan in plans:
            all_r, tr_r, oos_r = [], [], []
            for r in ep_rows:
                arr = packed[r.ticker]
                p0 = int(r.entry_pos)
                p_end = min(len(arr["adj"]) - 1, p0 + 252)
                if p_end - p0 < 180 or not (np.isfinite(arr["bil_adj"][p0]) and np.isfinite(arr["bil_adj"][p_end])):
                    continue
                res = _simulate_entry_plan_episode(arr, p0, p_end, plan, is_small, cost_bps)
                res["ret_base_12m"] = float(r.ret_12m)
                all_r.append(res)
                if r.split == "train":
                    tr_r.append(res)
                else:
                    oos_r.append(res)
            if not all_r:
                continue
            rets_a1 = np.array([x["ret_a1"] for x in all_r])
            exs_a1 = np.array([x["ex_a1"] for x in all_r])
            exs_a2 = np.array([x["ex_a2"] for x in all_r])
            dds = np.array([x["dd"] for x in all_r])
            deps = np.array([x["deployed"] for x in all_r])
            sharpe_proxy = float(np.mean(rets_a1) / np.std(rets_a1)) if np.std(rets_a1) > 1e-6 else 0.0
            big_mask = [x for x in all_r if x["ret_base_12m"] >= 0.50]
            avg_dep_big = float(np.mean([x["deployed"] for x in big_mask])) if big_mask else 1.0
            rows_out.append({
                "plan": plan,
                "n": len(all_r),
                "avg_deployed": float(np.mean(deps)),
                "avg_deployed_big_winners": avg_dep_big,
                "mean_ret_a1": float(np.mean(rets_a1)),
                "mean_ex_a1_all": float(np.mean(exs_a1)),
                "mean_ex_a1_train": float(np.mean([x["ex_a1"] for x in tr_r])) if tr_r else None,
                "mean_ex_a1_oos": float(np.mean([x["ex_a1"] for x in oos_r])) if oos_r else None,
                "mean_ex_a2_all": float(np.mean(exs_a2)),
                "mean_ex_a2_oos": float(np.mean([x["ex_a2"] for x in oos_r])) if oos_r else None,
                "med_dd": float(np.median(dds)),
                "p10_dd": float(np.quantile(dds, 0.10)),
                "sharpe_proxy": sharpe_proxy,
            })
        out[sk] = {"n_episodes": len(sub), "rows": rows_out}
    return out


# ---------------------------------------------------------------------------
# 8. Block 4 — 2-Step Technical Overextension Exit Validation (`trend_exit`)
# ---------------------------------------------------------------------------

def run_block4_exits(
    ws: Dict[str, Any],
    fridays: List[str],
    frames: Dict[str, pd.DataFrame],
    packed: Dict[str, Dict[str, np.ndarray]],
) -> Dict[str, Any]:
    """Evaluate 100% weekly-SMA exit vs 2-step technical exits on real overextended holds."""
    tickers = ws["tickers"]

    variants = [
        ("S0_SMA_100", 0.0, False, "none"),
        ("S1_CURRENT_2STEP_SUP", None, True, "struct_sup"),      # 50/50 Comp, 60/40 Small, ±10% ATR
        ("S2_50_50_STATIC_SUP", 0.50, False, "struct_sup"),
        ("S2_60_40_STATIC_SUP", 0.60, False, "struct_sup"),
        ("S2_35_65_STATIC_SUP", 0.35, False, "struct_sup"),
        ("S3_50_50_SMA20W", 0.50, False, "sma20w"),
        ("S3_BASE_SMA20W_ATR", None, True, "sma20w"),
        ("S3_60_40_SMA20W", 0.60, False, "sma20w"),
        ("S3_50_50_SMA30W", 0.50, False, "sma30w"),
        ("S3_50_50_DISTRIB", 0.50, False, "distrib"),
        ("S3_BASE_DISTRIB_ATR", None, True, "distrib"),
        ("S3_50_50_SUP_OR_DIST", 0.50, False, "sup_or_dist"),
        ("S4_IMMEDIATE_OVEREXT", 1.0, False, "immediate"),
    ]

    out: Dict[str, Any] = {}
    for sk in ("mid-large", "small"):
        spec = ES.STRATEGY_SPECS[sk]
        sd = ws["strategies"][sk]
        comb = sd["combined"]
        qual = sd["quality"]
        vprof = sd.get("valuation_profitable")
        if vprof is None:
            continue
        th = spec["threshold"]
        qmin = spec["min_quality"]
        v_exp = float(spec["val_expensive_below"])
        sma_w = int(spec["sma_weeks"])
        cost = float(spec["cost_bps"]) / 10000.0
        base_s1 = exit_split_base(load_tech_cfg(), spec["strategy_id"])[0]
        sma_col = f"sma_{sma_w}w"

        events: List[Dict[str, Any]] = []
        for i in range(comb.shape[0]):
            tk = str(tickers[i] or "").upper()
            if tk not in frames:
                continue
            df_t = frames[tk]
            arr = packed[tk]
            idx_dates = df_t.index
            in_watch = False
            last_ev_w = -999
            for w in range(comb.shape[1]):
                c_v = comb[i, w]
                q_v = qual[i, w]
                vp_v = vprof[i, w]
                if np.isfinite(c_v) and c_v >= th and np.isfinite(q_v) and q_v >= qmin:
                    in_watch = True
                elif np.isfinite(q_v) and q_v < qmin - 10.0:
                    in_watch = False
                if in_watch and np.isfinite(vp_v) and vp_v < v_exp and (w - last_ev_w >= 26):
                    fri = fridays[w]
                    p0 = int(idx_dates.searchsorted(pd.Timestamp(fri), side="right"))
                    if p0 <= 5 or p0 >= len(df_t) or idx_dates[p0 - 1].date() != week_end_session(pd.Timestamp(fri).date()):
                        continue
                    s_v = arr[sma_col][p0 - 1]
                    if not np.isfinite(s_v) or arr["close"][p0 - 1] < s_v:
                        continue
                    events.append({
                        "ticker": tk,
                        "arm_date": fri,
                        "arm_pos": p0,
                        "split": "train" if fri <= TRAIN_END else "oos",
                    })
                    last_ev_w = w

        rows_out = []
        for vname, fixed_s1, use_atr_shift, s1_trig in variants:
            res_all, res_tr, res_oos = [], [], []
            dds = []
            s1_hits = 0
            s2_hits = 0
            for ev in events:
                arr = packed[ev["ticker"]]
                adj = arr["adj"]
                cls = arr["close"]
                bil = arr["bil_adj"]
                spy = arr["spy_adj"]
                wk_c_arr = arr["wk_close"]
                wk_sma_arr = arr[sma_col]
                sup_arr = arr["causal_sup1"]
                atr_arr = arr["atr14"]
                s20w_arr = arr["sma_20w"]
                s30w_arr = arr["sma_30w"]
                s50_arr = arr["sma50"]
                sl50_arr = arr["sma50_slope"]
                udv_arr = arr["ud_vol_20d"]

                p0 = int(ev["arm_pos"])
                p_end = min(len(adj) - 1, p0 + 252)
                if p_end - p0 < 252 or not (np.isfinite(bil[p0]) and np.isfinite(bil[p_end])):
                    continue
                adj0 = adj[p0]
                bil0, bil_e = bil[p0], bil[p_end]
                spy0, spy_e = spy[p0], spy[p_end]

                s1_share = base_s1 if fixed_s1 is None else float(fixed_s1)

                rem = 1.0
                s1_done = (s1_share <= 0.0)
                s2_done = False
                a1_cash = 0.0
                a2_cash = 0.0
                peak_a1 = 1.0
                max_dd = 0.0
                # Ratcheting trailing structural support anchored at arming day (fixed: never drifts down with price!)
                lo_arr = arr["low"]
                init_sup = sup_arr[p0 - 1]
                if not np.isfinite(init_sup):
                    init_sup = float(np.min(lo_arr[max(0, p0 - 20) : p0]))
                active_sup = float(init_sup)

                for p in range(p0, p_end + 1):
                    pm = p - 1
                    adj_p = adj[p]
                    bil_p = bil[p]
                    spy_p = spy[p]

                    cand_sup = sup_arr[pm]
                    if np.isfinite(cand_sup) and cand_sup > active_sup and cls[pm] > cand_sup:
                        active_sup = float(cand_sup)

                    if not s2_done and rem > 0.0:
                        wc = wk_c_arr[pm]
                        ws_v = wk_sma_arr[pm]
                        if np.isfinite(wc) and np.isfinite(ws_v) and wc < ws_v:
                            proceeds = rem * (adj_p / adj0) * (1.0 - cost)
                            a1_cash += proceeds / bil_p
                            a2_cash += proceeds / spy_p
                            rem = 0.0
                            s2_done = True
                            s2_hits += 1

                    if not s1_done and rem > 0.0:
                        fire_s1 = False
                        av = atr_arr[pm] if np.isfinite(atr_arr[pm]) else 0.0
                        sup_broken = np.isfinite(active_sup) and cls[pm] < (active_sup - 0.5 * av)
                        s50v = s50_arr[pm]
                        sl50v = sl50_arr[pm]
                        udvv = udv_arr[pm]
                        dist_broken = (
                            np.isfinite(s50v) and np.isfinite(sl50v) and np.isfinite(udvv)
                            and cls[pm] < s50v and sl50v < -0.02 and udvv < 0.85
                        )
                        if s1_trig == "immediate":
                            fire_s1 = True
                        elif s1_trig == "struct_sup":
                            fire_s1 = sup_broken
                        elif s1_trig == "sma20w":
                            wc = wk_c_arr[pm]
                            s20v = s20w_arr[pm]
                            if np.isfinite(wc) and np.isfinite(s20v) and wc < s20v:
                                fire_s1 = True
                        elif s1_trig == "sma30w":
                            wc = wk_c_arr[pm]
                            s30v = s30w_arr[pm]
                            if np.isfinite(wc) and np.isfinite(s30v) and wc < s30v:
                                fire_s1 = True
                        elif s1_trig == "distrib":
                            fire_s1 = dist_broken
                        elif s1_trig == "sup_or_dist":
                            fire_s1 = sup_broken or dist_broken
                        if fire_s1:
                            if use_atr_shift:
                                s1_share = adjusted_step1_share(s1_share, arr["atr14_pct"][pm])
                            sell_w = min(rem, s1_share)
                            proceeds = sell_w * (adj_p / adj0) * (1.0 - cost)
                            a1_cash += proceeds / bil_p
                            a2_cash += proceeds / spy_p
                            rem -= sell_w
                            s1_done = True
                            s1_hits += 1

                    nav_a1 = rem * (adj_p / adj0) + a1_cash * bil_p
                    if nav_a1 > peak_a1:
                        peak_a1 = nav_a1
                    dd_now = nav_a1 / peak_a1 - 1.0
                    if dd_now < max_dd:
                        max_dd = dd_now

                final_a1 = rem * (adj[p_end] / adj0) + a1_cash * bil_e - 1.0
                final_a2 = rem * (adj[p_end] / adj0) + a2_cash * spy_e - 1.0
                spy_r = spy_e / spy0 - 1.0
                rec = (float(final_a1), float(final_a1 - spy_r), float(final_a2 - spy_r), float(max_dd))
                res_all.append(rec)
                if ev["split"] == "train":
                    res_tr.append(rec)
                else:
                    res_oos.append(rec)
                dds.append(float(max_dd))

            if not res_all:
                continue
            rows_out.append({
                "variant": vname,
                "n": len(res_all),
                "s1_trigger_pct": s1_hits / len(res_all),
                "s2_trigger_pct": s2_hits / len(res_all),
                "mean_ret_a1": float(np.mean([x[0] for x in res_all])),
                "mean_ex_a1_all": float(np.mean([x[1] for x in res_all])),
                "mean_ex_a1_train": float(np.mean([x[1] for x in res_tr])) if res_tr else None,
                "mean_ex_a1_oos": float(np.mean([x[1] for x in res_oos])) if res_oos else None,
                "mean_ex_a2_all": float(np.mean([x[2] for x in res_all])),
                "mean_ex_a2_oos": float(np.mean([x[2] for x in res_oos])) if res_oos else None,
                "med_dd": float(np.median(dds)),
                "p10_dd": float(np.quantile(dds, 0.10)),
            })
        out[sk] = {"n_events": len(events), "sma_weeks": sma_w, "vprof_below": v_exp, "rows": rows_out}
    return out


# ---------------------------------------------------------------------------
# 8B. Block 5 — Extreme Falling-Knife Deep Dive (Block-2 risk zone: dd_52w <= -30% & ATR >= 2.7%)
# ---------------------------------------------------------------------------

def run_block5_extreme_knives(
    ep_df: pd.DataFrame,
    packed: Dict[str, Dict[str, np.ndarray]],
) -> Dict[str, Any]:
    """Compare entry handling strictly inside the Block-2 tail-risk zone (`dd_52w <= -30% & atr14_pct >= 2.7%`)."""
    rules = [
        "K0_IMMEDIATE",
        "K1_TRANCHES_50_50_8W",
        "K1_TRANCHES_3X_12W",
        "K2_WAIT_SMA20W_2W",
        "K2_WAIT_SMA40W_2W",
        "K3_WAIT_HL_COMP",
        "K4_SKIP_KNIFE",
    ]
    out: Dict[str, Any] = {}
    for sk, spec in ES.STRATEGY_SPECS.items():
        sub = ep_df[
            (ep_df["strategy"] == sk)
            & ep_df["ex_12m"].notna()
            & (ep_df["dd_52w"] <= -0.30)
            & (ep_df["atr14_pct"] >= 0.027)
        ].copy()
        cost = float(spec["cost_bps"]) / 10000.0
        is_small = sk == "small"
        ep_rows = list(sub.itertuples(index=False))
        rows_out = []
        for rule in rules:
            all_r, tr_r, oos_r = [], [], []
            dds, deps = [], []
            for r in ep_rows:
                arr = packed[r.ticker]
                adj, cls, lo, bil, spy = arr["adj"], arr["close"], arr["low"], arr["bil_adj"], arr["spy_adj"]
                p0 = int(r.entry_pos)
                p_end = min(len(adj) - 1, p0 + 252)
                if p_end - p0 < 180 or not (np.isfinite(bil[p0]) and np.isfinite(bil[p_end])):
                    continue
                bil0, bil_e = bil[p0], bil[p_end]
                spy0, spy_e = spy[p0], spy[p_end]
                fills: List[Tuple[int, float]] = []
                if rule == "K0_IMMEDIATE":
                    fills = [(p0, 1.0)]
                elif rule == "K1_TRANCHES_50_50_8W":
                    fills.append((p0, 0.50))
                    tgt = cls[p0] * 0.92
                    hit = next((p for p in range(p0 + 1, min(p_end, p0 + 41)) if lo[p] <= tgt), min(p_end - 1, p0 + 40))
                    fills.append((hit, 0.50))
                elif rule == "K1_TRANCHES_3X_12W":
                    fills = [
                        (p0, 0.25),
                        (min(p_end - 1, p0 + 30), 0.375),
                        (min(p_end - 1, p0 + 60), 0.375),
                    ]
                elif rule == "K2_WAIT_SMA20W_2W":
                    for p in range(p0, min(p_end, p0 + 101)):
                        if _check_bottom_rule_arr(arr, p - 1, "B1_SMA20W_2W", is_small):
                            fills = [(p, 1.0)]
                            break
                elif rule == "K2_WAIT_SMA40W_2W":
                    for p in range(p0, min(p_end, p0 + 101)):
                        if _check_bottom_rule_arr(arr, p - 1, "B1_SMA40W_2W", is_small):
                            fills = [(p, 1.0)]
                            break
                elif rule == "K3_WAIT_HL_COMP":
                    for p in range(p0, min(p_end, p0 + 101)):
                        pm = p - 1
                        acr = arr["atr_comp_ratio"][pm]
                        if arr["above_20w_streak"][pm] >= 2.0 and np.isfinite(acr) and acr <= 0.90 and arr["higher_low_12w"][pm] == 1.0:
                            fills = [(p, 1.0)]
                            break
                elif rule == "K4_SKIP_KNIFE":
                    fills = []

                deployed = sum(w for _, w in fills)
                idle_w = max(0.0, 1.0 - deployed)
                a1 = idle_w * (bil_e / bil0)
                a2 = idle_w * (spy_e / spy0)
                w_px = 0.0
                for ep, w in fills:
                    bw = (bil[ep] / bil0) if ep > p0 else 1.0
                    sw = (spy[ep] / spy0) if ep > p0 else 1.0
                    mult = (adj[p_end] / adj[ep]) * (1.0 - cost)
                    a1 += w * bw * mult
                    a2 += w * sw * mult
                    w_px += w * cls[ep]
                if fills:
                    f_ep = min(ep for ep, _ in fills)
                    avg_px = w_px / deployed
                    dd = min(0.0, (float(np.min(lo[f_ep : p_end + 1])) / avg_px - 1.0) * deployed)
                else:
                    dd = 0.0
                spy_r = spy_e / spy0 - 1.0
                rec = (float(a1 - 1.0), float((a1 - 1.0) - spy_r), float((a2 - 1.0) - spy_r), float(dd), float(deployed))
                all_r.append(rec)
                if r.split == "train":
                    tr_r.append(rec)
                else:
                    oos_r.append(rec)
                dds.append(float(dd))
                deps.append(float(deployed))
            if not all_r:
                continue
            rows_out.append({
                "rule": rule,
                "n": len(all_r),
                "avg_deployed": float(np.mean(deps)),
                "mean_ret_a1": float(np.mean([x[0] for x in all_r])),
                "mean_ex_a1_all": float(np.mean([x[1] for x in all_r])),
                "mean_ex_a1_train": float(np.mean([x[1] for x in tr_r])) if tr_r else None,
                "mean_ex_a1_oos": float(np.mean([x[1] for x in oos_r])) if oos_r else None,
                "mean_ex_a2_oos": float(np.mean([x[2] for x in oos_r])) if oos_r else None,
                "med_dd": float(np.median(dds)),
                "p10_dd": float(np.quantile(dds, 0.10)),
            })
        out[sk] = {"n_knives": len(sub), "rows": rows_out}
    return out


# ---------------------------------------------------------------------------
# 8C. Block 6 — Realistic 10-Slot Portfolio Simulation (BIL A1 & SPY A2, 2012-2026)
# ---------------------------------------------------------------------------

def _portfolio_metrics(nav: np.ndarray, fridays: List[str], spy_nav: np.ndarray, bil_nav: np.ndarray) -> Dict[str, Any]:
    def _slice_stats(i0: int, i1: int) -> Dict[str, Optional[float]]:
        if i1 - i0 < 20:
            return {"cagr": None, "alpha_spy": None, "sharpe": None, "max_dd": None}
        sub = nav[i0 : i1 + 1]
        sp = spy_nav[i0 : i1 + 1]
        bl = bil_nav[i0 : i1 + 1]
        yrs = (i1 - i0) / 52.1775
        cagr = float((sub[-1] / sub[0]) ** (1.0 / yrs) - 1.0)
        spy_cagr = float((sp[-1] / sp[0]) ** (1.0 / yrs) - 1.0)
        wret = sub[1:] / sub[:-1] - 1.0
        rf = bl[1:] / bl[:-1] - 1.0
        ex = wret - rf
        sd = float(np.std(ex, ddof=1))
        sharpe = float((np.mean(ex) / sd) * math.sqrt(52.1775)) if sd > 1e-9 else 0.0
        peaks = np.maximum.accumulate(sub)
        mdd = float(np.min(sub / peaks - 1.0))
        return {"cagr": cagr, "alpha_spy": cagr - spy_cagr, "sharpe": sharpe, "max_dd": mdd}

    split_i = next((k for k, d in enumerate(fridays) if d >= OOS_START), len(fridays) // 2)
    full = _slice_stats(0, len(fridays) - 1)
    h1 = _slice_stats(0, max(1, split_i - 1))
    h2 = _slice_stats(split_i, len(fridays) - 1)
    return {
        "cagr": full["cagr"],
        "alpha_spy": full["alpha_spy"],
        "alpha_12_18": h1["alpha_spy"],
        "alpha_19_26": h2["alpha_spy"],
        "sharpe": full["sharpe"],
        "max_dd": full["max_dd"],
    }


def _simulate_tech_portfolio(
    sk: str,
    ws: Dict[str, Any],
    fridays: List[str],
    passes_entry,
    agile_check,
    frames: Dict[str, pd.DataFrame],
    packed: Dict[str, Dict[str, np.ndarray]],
    spy_w: np.ndarray,
    bil_w: np.ndarray,
    *,
    entry_mode: str,
    exit_2step: str,
    use_spy_idle: bool,
) -> Dict[str, Any]:
    """Weekly 10-slot portfolio with real entry tranches/expiry, calibrated deterioration exits & 2-step tech exits."""
    from src.monitoring.holding import HoldingState, transition

    spec = ES.STRATEGY_SPECS[sk]
    sd = ws["strategies"][sk]
    comb = sd["combined"]
    qual = sd["quality"]
    vprof = sd.get("valuation_profitable")
    tickers = ws["tickers"]
    ciks = ws["ciks"]
    th = float(spec["threshold"])
    qmin = float(spec["min_quality"])
    cost = float(spec["cost_bps"]) / 10000.0
    sid = spec["strategy_id"]
    policy = exit_policy(sid)
    v_exp = policy.get("overextension_vprof_below")
    sma_w = policy.get("overextension_sma_weeks")
    sma_col = f"sma_{sma_w}w"
    base_s1 = exit_split_base(load_tech_cfg(), sid)[0]
    first_window = policy.get("overextension_step1_sma_weeks")
    required = int(policy.get("deterioration_persist_runs", 1))
    trims = []

    # Require that week's actual last exchange session, not a stale mark.
    n_t, n_w = comb.shape
    sessions = pd.to_datetime([week_end_session(pd.Timestamp(d).date()) for d in fridays])
    tk_map: Dict[int, str] = {}
    pos_map: Dict[int, np.ndarray] = {}
    for i in range(n_t):
        tk = str(tickers[i] or "").upper()
        if tk not in frames:
            continue
        # Only index tickers that ever cross threshold
        if not np.any(np.isfinite(comb[i, :]) & (comb[i, :] >= th)):
            continue
        tk_map[i] = tk
        idx_d = frames[tk].index
        pos_map[i] = idx_d.get_indexer(sessions)

    idle_nav = spy_w if use_spy_idle else bil_w
    nav_arr = np.ones(n_w, dtype=float)
    cash_units = 1.0 / idle_nav[0]
    positions: Dict[int, Dict[str, Any]] = {}  # ticker_idx -> state
    cooldown: Dict[int, int] = {}
    cash_shares: List[float] = []
    n_buys = n_sells = n_s1_trims = 0
    turnover_vol = 0.0

    for w in range(n_w):
        fri = fridays[w]
        cp = float(idle_nav[w])

        # 1. Mark-to-market existing positions
        pos_val = 0.0
        for ci, pos in list(positions.items()):
            p = int(pos_map[ci][w])
            if p >= 0:
                adj_now = float(packed[pos["tk"]]["adj"][p])
                if np.isfinite(adj_now) and adj_now > 0:
                    pos["last_adj"] = adj_now
            pos_val += pos["units"] * pos["last_adj"]
        nav_now = cash_units * cp + pos_val
        nav_arr[w] = nav_now
        cash_shares.append((cash_units * cp) / nav_now if nav_now > 0 else 1.0)

        # 2. Check exits on held positions
        for ci in list(positions.keys()):
            pos = positions[ci]
            tk = pos["tk"]
            arr = packed[tk]
            p = int(pos_map[ci][w])
            if p < 5:
                continue
            c_v = comb[ci, w]
            q_v = qual[ci, w]
            vp_v = vprof[ci, w] if vprof is not None else np.nan
            adj_now = float(arr["adj"][p])
            if not (np.isfinite(adj_now) and adj_now > 0):
                continue

            # Fundamental deterioration exit (aligned with approved 3B.2 rules)
            flags = int(sd["flags"][ci, w])
            missing = bool(flags & 32) or (not (flags & 3) and not np.isfinite(q_v))
            if policy["deterioration_mode"] == "combined_below":
                det_hit = not missing and (not (flags & 2) or (np.isfinite(c_v) and c_v < policy["combined_below"]))
            else:
                obs = dict(sd["filings"].get((ci, w), {}), data_cutoff=fri, passed_filter=bool(flags & 2),
                           failure_type="DATA_QUALITY" if missing else "", quality=q_v)
                state = transition(pos["holding"], obs, mode=policy["deterioration_mode"], minimum=qmin,
                                   required=required, entry_date=pos["entry_date"], entry_quality=pos["entry_quality"],
                                   drop=policy.get("quality_drop_from_entry"))
                pos["holding"] = state
                det_hit = state.sharp_drop or (state.streak >= required and not missing)
                if not det_hit and flags & 8 and agile_check:
                    det_hit = bool(agile_check(ci, w, pos))

            # Overextension arming + 1-step or 2-step technical exit
            overext_armed = bool(v_exp is not None and np.isfinite(vp_v) and vp_v < v_exp)
            if overext_armed and not pos["ov_armed"]:
                pos["ov_armed"] = True
                init_s = arr["causal_sup1"][p]
                if not np.isfinite(init_s):
                    init_s = float(np.min(arr["low"][max(0, p - 20) : p + 1]))
                pos["active_sup"] = float(init_s)
            if pos["ov_armed"]:
                cs = arr["causal_sup1"][p]
                if np.isfinite(cs) and cs > pos["active_sup"] and arr["close"][p] > cs:
                    pos["active_sup"] = float(cs)

            wk_c = arr["wk_close"][p]
            wk_sma = arr[sma_col][p] if sma_w else np.nan
            s2_tech = bool(overext_armed and np.isfinite(wk_c) and np.isfinite(wk_sma) and wk_c < wk_sma)

            if det_hit or s2_tech:
                proceeds = pos["units"] * adj_now * (1.0 - cost)
                cash_units += proceeds / cp
                turnover_vol += pos["units"] * adj_now
                n_sells += 1
                del positions[ci]
                cooldown[ci] = w + 13
                continue

            # Step-1 technical reduction when overextended (if enabled & not yet trimmed)
            if overext_armed and first_window and exit_2step != "S0_SMA_100" and not pos["s1_done"] and pos["units"] > 0:
                fire_s1 = False
                av = arr["atr14"][p] if np.isfinite(arr["atr14"][p]) else 0.0
                if exit_2step in ("SMA_FIXED", "SMA_ATR"):
                    sma1 = arr[f"sma_{first_window}w"][p]
                    fire_s1 = np.isfinite(wk_c) and np.isfinite(sma1) and wk_c < sma1
                elif exit_2step in ("S1_SUP_ATR", "S2_SUP_STATIC"):
                    fire_s1 = np.isfinite(pos["active_sup"]) and arr["close"][p] < (pos["active_sup"] - 0.5 * av)
                elif exit_2step == "S3_SMA20W":
                    s20v = arr["sma_20w"][p]
                    fire_s1 = np.isfinite(wk_c) and np.isfinite(s20v) and wk_c < s20v
                elif exit_2step == "S3_SMA30W":
                    s30v = arr["sma_30w"][p]
                    fire_s1 = np.isfinite(wk_c) and np.isfinite(s30v) and wk_c < s30v
                elif exit_2step == "S3_DISTRIB":
                    s50v, sl50v, udvv = arr["sma50"][p], arr["sma50_slope"][p], arr["ud_vol_20d"][p]
                    fire_s1 = (
                        np.isfinite(s50v) and np.isfinite(sl50v) and np.isfinite(udvv)
                        and arr["close"][p] < s50v and sl50v < -0.02 and udvv < 0.85
                    )
                if fire_s1:
                    ap = arr["atr14_pct"][p]
                    s1_sh = adjusted_step1_share(base_s1, ap) if exit_2step in ("S1_SUP_ATR", "SMA_ATR") else base_s1
                    sell_u = pos["units"] * s1_sh
                    proceeds = sell_u * adj_now * (1.0 - cost)
                    pos["units"] -= sell_u
                    pos["pending_tranches"] = []  # never add tranches once trimming for overextension!
                    pos["s1_done"] = True
                    cash_units += proceeds / cp
                    turnover_vol += sell_u * adj_now
                    n_s1_trims += 1
                    trims.append({"cik": ciks[ci], "ticker": tk, "date": fri, "entry_date": pos["entry_date"],
                                  "price_date": str(frames[tk].index[p].date()), "atr_pct": _sf(ap),
                                  "fraction": s1_sh, "gross": sell_u * adj_now, "cost": sell_u * adj_now * cost})

        # 3. Process pending entry tranches on held positions (checking weekly low & expiry!)
        for ci, pos in list(positions.items()):
            if not pos["pending_tranches"]:
                continue
            arr = packed[pos["tk"]]
            p = int(pos_map[ci][w])
            p_prev = int(pos_map[ci][w - 1]) if w > 0 else p - 1
            if p < 1 or p_prev < 0:
                continue
            # Cancel pending tranches if quality degraded below qmin
            q_v = qual[ci, w]
            if np.isfinite(q_v) and q_v < qmin:
                pos["pending_tranches"] = []
                continue
            lo_wk = float(np.min(arr["low"][max(0, p_prev + 1) : p + 1])) if p > p_prev else float(arr["low"][p])
            adj_now = float(arr["adj"][p])
            if not (np.isfinite(adj_now) and adj_now > 0):
                continue
            rem_tr: List[Dict[str, Any]] = []
            for tr in pos["pending_tranches"]:
                expired = (tr["exp_w"] is not None) and (w >= tr["exp_w"])
                hit = (tr["target_px"] is not None) and (lo_wk <= tr["target_px"])
                if tr["kind"] == "support_no_exp":
                    if w > tr["max_w"]:
                        continue  # drop unfilled tranche after 18w
                    if hit:
                        alloc = min(nav_now * 0.10 * tr["share"], cash_units * cp)
                        if alloc > 1e-6:
                            pos["units"] += (alloc * (1.0 - cost)) / adj_now
                            cash_units -= alloc / cp
                            turnover_vol += alloc
                    else:
                        rem_tr.append(tr)
                elif tr["kind"] == "support_or_exp":
                    if hit or expired:
                        alloc = min(nav_now * 0.10 * tr["share"], cash_units * cp)
                        if alloc > 1e-6:
                            pos["units"] += (alloc * (1.0 - cost)) / adj_now
                            cash_units -= alloc / cp
                            turnover_vol += alloc
                    else:
                        rem_tr.append(tr)
                elif tr["kind"] == "bottom_wait":
                    if w > tr["max_w"]:
                        continue
                    if _check_bottom_rule_arr(arr, p, tr["rule"], sk == "small"):
                        alloc = min(nav_now * 0.10 * tr["share"], cash_units * cp)
                        if alloc > 1e-6:
                            pos["units"] += (alloc * (1.0 - cost)) / adj_now
                            cash_units -= alloc / cp
                            turnover_vol += alloc
                    else:
                        rem_tr.append(tr)
            pos["pending_tranches"] = rem_tr
            if pos["units"] <= 0 and not pos["pending_tranches"]:
                del positions[ci]

        # 4. New entries (up to 10 slots, max 3 new/week, ranked by combined)
        free_slots = 10 - len(positions)
        if free_slots > 0 and cash_units * cp > nav_now * 0.02:
            cands = []
            for ci, tk in tk_map.items():
                if ci in positions or cooldown.get(ci, -1) > w:
                    continue
                c_v, q_v = comb[ci, w], qual[ci, w]
                if not (np.isfinite(c_v) and c_v >= th and np.isfinite(q_v) and q_v >= qmin):
                    continue
                p = int(pos_map[ci][w])
                if p < 50:
                    continue
                cands.append((float(c_v), ci, tk, p, float(q_v)))
            cands.sort(key=lambda x: x[0], reverse=True)
            entered = 0
            for _, ci, tk, p, q_v in cands:
                if entered >= min(3, free_slots):
                    break
                if not passes_entry(sk, ci, w):
                    continue
                arr = packed[tk]
                adj_now = float(arr["adj"][p])
                px_now = float(arr["close"][p])
                if not (np.isfinite(adj_now) and adj_now > 0 and np.isfinite(px_now) and px_now > 0):
                    continue

                is_ext = arr["is_extended"][p] == 1.0
                atr_p = arr["atr14_pct"][p] if np.isfinite(arr["atr14_pct"][p]) else 0.025
                vix_p = arr["vix"][p] if np.isfinite(arr["vix"][p]) else 18.0
                dd52 = arr["dd_52w"][p] if np.isfinite(arr["dd_52w"][p]) else 0.0
                is_stressed = (atr_p >= 0.045) or (vix_p >= 25.0)
                is_knife = (dd52 <= -0.30) and (atr_p >= 0.027)
                sup1 = arr["causal_sup1"][p] if np.isfinite(arr["causal_sup1"][p]) else None
                sup2 = arr["causal_sup2"][p] if np.isfinite(arr["causal_sup2"][p]) else None

                if entry_mode == "P3_KNIFE_SKIP" and is_knife:
                    continue

                init_share = 1.0
                pend_tr: List[Dict[str, Any]] = []
                if entry_mode == "P0_LUMP100":
                    init_share = 1.0
                elif entry_mode == "P1_CURRENT_PLANNER":
                    ws_tr = (0.25, 0.375, 0.375) if is_stressed else (0.40, 0.30, 0.30)
                    s_t = [s for s in (sup1, sup2) if s is not None]
                    if not is_ext:
                        init_share = ws_tr[0]
                        if s_t:
                            pend_tr.append({"kind": "support_no_exp", "share": ws_tr[1], "target_px": s_t[0] * 1.01, "exp_w": None, "max_w": w + 18})
                        if len(s_t) >= 2:
                            pend_tr.append({"kind": "support_no_exp", "share": ws_tr[2], "target_px": s_t[1] * 1.01, "exp_w": None, "max_w": w + 18})
                    else:
                        init_share = 0.0
                        t1 = s_t[0] * 1.01 if s_t else px_now * 0.94
                        t2 = s_t[1] * 1.01 if len(s_t) >= 2 else px_now * 0.88
                        pend_tr.append({"kind": "support_no_exp", "share": ws_tr[0], "target_px": t1, "exp_w": None, "max_w": w + 18})
                        pend_tr.append({"kind": "support_no_exp", "share": ws_tr[1], "target_px": t2, "exp_w": None, "max_w": w + 18})
                elif entry_mode in ("P2_50_50_EXP4W", "P2_50_50_EXP8W", "P2_50_50_EXP12W"):
                    exp_w = {"P2_50_50_EXP4W": 4, "P2_50_50_EXP8W": 8, "P2_50_50_EXP12W": 12}[entry_mode]
                    init_share = 0.50
                    tgt = sup1 * 1.01 if (sup1 is not None and sup1 < px_now * 0.97) else px_now * 0.94
                    pend_tr.append({"kind": "support_or_exp", "share": 0.50, "target_px": tgt, "exp_w": w + exp_w, "max_w": w + exp_w})
                elif entry_mode == "P3_KNIFE_TRANCHES_8W":
                    if is_knife or is_stressed:
                        init_share = 0.34
                        tgt1 = sup1 * 1.01 if (sup1 is not None and sup1 < px_now * 0.96) else px_now * 0.93
                        pend_tr.append({"kind": "support_or_exp", "share": 0.33, "target_px": tgt1, "exp_w": w + 4, "max_w": w + 4})
                        pend_tr.append({"kind": "support_or_exp", "share": 0.33, "target_px": px_now * 0.88, "exp_w": w + 8, "max_w": w + 8})
                    else:
                        init_share = 1.0
                elif entry_mode == "P3_KNIFE_WAIT_SMA20W":
                    if is_knife:
                        init_share = 0.0
                        pend_tr.append({"kind": "bottom_wait", "share": 1.0, "target_px": None, "exp_w": None, "max_w": w + 16, "rule": "B1_SMA20W_2W"})
                    else:
                        init_share = 1.0
                elif entry_mode == "P3_ADAPT_5050_KNIFE":
                    if is_knife or is_stressed:
                        init_share = 0.34
                        tgt1 = sup1 * 1.01 if (sup1 is not None and sup1 < px_now * 0.96) else px_now * 0.93
                        pend_tr.append({"kind": "support_or_exp", "share": 0.33, "target_px": tgt1, "exp_w": w + 4, "max_w": w + 4})
                        pend_tr.append({"kind": "support_or_exp", "share": 0.33, "target_px": px_now * 0.88, "exp_w": w + 8, "max_w": w + 8})
                    else:
                        init_share = 0.50
                        tgt = sup1 * 1.01 if (sup1 is not None and sup1 < px_now * 0.97) else px_now * 0.94
                        pend_tr.append({"kind": "support_or_exp", "share": 0.50, "target_px": tgt, "exp_w": w + 8, "max_w": w + 8})

                alloc = min(nav_now * 0.10 * init_share, cash_units * cp) if init_share > 0 else 0.0
                units = (alloc * (1.0 - cost)) / adj_now if alloc > 1e-6 else 0.0
                if units <= 0 and not pend_tr:
                    continue
                cash_units -= alloc / cp
                turnover_vol += alloc
                n_buys += 1
                entered += 1
                positions[ci] = {
                    "tk": tk,
                    "units": units,
                    "last_adj": adj_now,
                    "entry_quality": q_v,
                    "entry_date": fri,
                    "holding": HoldingState(),
                    "ov_armed": False,
                    "active_sup": np.nan,
                    "s1_done": False,
                    "pending_tranches": pend_tr,
                }

        nav_arr[w] = cash_units * cp + sum(pos["units"] * pos["last_adj"] for pos in positions.values())

    m = _portfolio_metrics(nav_arr, fridays, spy_w, bil_w)
    yrs = max(1.0, len(fridays) / 52.1775)
    m.update({
        "avg_cash_pct": float(np.mean(cash_shares)),
        "buys": n_buys,
        "sells": n_sells,
        "s1_trims": n_s1_trims,
        "trims": trims,
        "cost_per_initial_unit": turnover_vol * cost,
        "nav": nav_arr.tolist(),
        "annual_turnover": float((turnover_vol / max(1e-6, float(np.mean(nav_arr)))) / (2.0 * yrs)),
    })
    return m


def run_block6_portfolio(
    ws: Dict[str, Any],
    fridays: List[str],
    passes_entry,
    agile_check,
    frames: Dict[str, pd.DataFrame],
    packed: Dict[str, Dict[str, np.ndarray]],
    spy_df: pd.DataFrame,
    bil_df: pd.DataFrame,
) -> Dict[str, Any]:
    fri_idx = pd.to_datetime(fridays)
    spy_w = spy_df["adj"].reindex(fri_idx, method="ffill").to_numpy(dtype=float)
    bil_w = bil_df["adj"].reindex(fri_idx, method="ffill").to_numpy(dtype=float)

    configs = [
        ("P4_WEEKLY_FIXED", "P0_LUMP100", "SMA_FIXED"),
        ("P4_WEEKLY_ATR", "P0_LUMP100", "SMA_ATR"),
        ("P0_LUMP100_SMA100", "P0_LUMP100", "S0_SMA_100"),
        ("P1_CURRENT_PLANNER", "P1_CURRENT_PLANNER", "S0_SMA_100"),
        ("P2_50_50_EXP4W", "P2_50_50_EXP4W", "S0_SMA_100"),
        ("P2_50_50_EXP8W", "P2_50_50_EXP8W", "S0_SMA_100"),
        ("P2_50_50_EXP12W", "P2_50_50_EXP12W", "S0_SMA_100"),
        ("P3_KNIFE_TRANCHES_8W", "P3_KNIFE_TRANCHES_8W", "S0_SMA_100"),
        ("P3_KNIFE_WAIT_SMA20W", "P3_KNIFE_WAIT_SMA20W", "S0_SMA_100"),
        ("P3_KNIFE_SKIP", "P3_KNIFE_SKIP", "S0_SMA_100"),
        ("P4_EXIT_2STEP_SUP_ATR", "P0_LUMP100", "S1_SUP_ATR"),
        ("P4_EXIT_2STEP_SUP_STATIC", "P0_LUMP100", "S2_SUP_STATIC"),
        ("P4_EXIT_2STEP_SMA20W", "P0_LUMP100", "S3_SMA20W"),
        ("P4_EXIT_2STEP_SMA30W", "P0_LUMP100", "S3_SMA30W"),
        ("P4_EXIT_2STEP_DISTRIB", "P0_LUMP100", "S3_DISTRIB"),
        ("P5_COMBO_5050_8W_SMA30W", "P2_50_50_EXP8W", "S3_SMA30W"),
        ("P5_COMBO_KNIFE8W_SMA20W", "P3_KNIFE_TRANCHES_8W", "S3_SMA20W"),
        ("P5_COMBO_ADAPT_DISTRIB", "P3_ADAPT_5050_KNIFE", "S3_DISTRIB"),
    ]

    out: Dict[str, Any] = {}
    for sk in ES.STRATEGY_SPECS:
        rows_out = []
        for label, em, xm in configs:
            # Value Investing uses combined < 75 (no overextension exit), skip pure exit-only duplicates for value
            if sk == "value-investing" and (label.startswith("P4_") or label.startswith("P5_")):
                continue
            args = (sk, ws, fridays, passes_entry, agile_check if sk == "small" else None, frames, packed, spy_w, bil_w)
            a1 = _simulate_tech_portfolio(*args, entry_mode=em, exit_2step=xm, use_spy_idle=False)
            a2 = _simulate_tech_portfolio(*args, entry_mode=em, exit_2step=xm, use_spy_idle=True)
            rows_out.append({
                "plan": label,
                "a1_cagr": a1["cagr"],
                "a1_alpha": a1["alpha_spy"],
                "a1_12_18": a1["alpha_12_18"],
                "a1_19_26": a1["alpha_19_26"],
                "a2_cagr": a2["cagr"],
                "a2_alpha": a2["alpha_spy"],
                "sharpe": a1["sharpe"],
                "max_dd": a1["max_dd"],
                "avg_cash_pct": a1["avg_cash_pct"],
                "buys": a1["buys"],
                "s1_trims": a1["s1_trims"],
                "turnover": a1["annual_turnover"],
                "cost_bps": ES.STRATEGY_SPECS[sk]["cost_bps"],
                "cost_per_initial_unit": a1["cost_per_initial_unit"],
                **({"a1": a1, "a2": a2} if xm in ("SMA_FIXED", "SMA_ATR") else {}),
            })
        out[sk] = {"rows": rows_out}
    return out


# ---------------------------------------------------------------------------
# 9. Report rendering & CLI runner
# ---------------------------------------------------------------------------

def _fp(v: Optional[float], dec: int = 1, signed: bool = False) -> str:
    if v is None or (isinstance(v, float) and not math.isfinite(v)):
        return "—"
    s = f"{v * 100.0:+.{dec}f}%" if signed else f"{v * 100.0:.{dec}f}%"
    return s


def _render_report(res: Dict[str, Any]) -> str:
    L: List[str] = [
        "# Estudio empírico del motor técnico (Opción B — 2012–2026)",
        "",
        f"- Generado: `{res['generated_at']}` · Universo OHLCV: **{res['n_tickers']}** empresas (`Yahoo Finance`, 0 llamadas Twelve Data)",
        f"- Episodios FAST+DEEP válidos: **{res['n_episodes']}** (`2012–2018` train: `{res['n_train']}` · `2019–2026` OOS: `{res['n_oos']}`)",
        "- Modelos de descubrimiento: **`numpy` puro** (regresión logística L2, árbol CART profundidad 2, GBDT profundidad 2 e importancia por permutación OOS).",
        "",
        "---",
        "",
        "## Bloque 1 · Detección de suelos y consolidación (episodios en tendencia bajista)",
        "",
    ]
    for sk, blk in res["block1_bottoms"].items():
        L.append(f"### {ES.STRATEGY_SPECS[sk]['label']} (`n = {blk['n_downtrend']}` episodios en caída)")
        L.append("")
        L.append("| Regla de suelo | % entra | Espera med. | Ret 12m | α SPY todo | α 2012–18 | α 2019–26 | DD med | DD P10 | Gan. >+50% perdidas |")
        L.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for r in blk["rows"]:
            L.append(
                f"| `{r['rule']}` | {_fp(r['trigger_pct'], 0)} | {r['med_wait_days']:.0f}d | {_fp(r['mean_ret_12m'], 1, True)} "
                f"| {_fp(r['mean_ex_all'], 1, True)} | {_fp(r['mean_ex_train'], 1, True)} | {_fp(r['mean_ex_oos'], 1, True)} "
                f"| {_fp(r['med_dd'], 1)} | {_fp(r['worst_p10_dd'], 1)} | {r['missed_big_winners']}/{r['total_big_winners']} |"
            )
        L.append("")

    L += ["---", "", "## Bloque 2 · Descubrimiento de patrones fuera de muestra (`2012–2018 → 2019–2026`)", ""]
    for scope, tmap in res["block2_discovery"].items():
        L.append(f"### {scope}")
        L.append("")
        L.append("| Objetivo | N (tr/oos) | Tasa base (tr/oos) | AUC Logís. OOS | AUC CART2 OOS | AUC GBDT OOS | Top variables OOS (perm.) | Top coef. Logística |")
        L.append("|---|---:|---:|---:|---:|---:|---|---|")
        for tk, info in tmap.items():
            p_top = ", ".join(f"`{k}` ({v:+.3f})" for k, v in info["top_oos_perm_importance"][:3])
            c_top = ", ".join(f"`{k}` ({v:+.2f})" for k, v in info["top_logistic_coefs"][:3])
            L.append(
                f"| {info['label']} | {info['n_train']}/{info['n_oos']} "
                f"| {_fp(info['base_rate_train'], 0)}/{_fp(info['base_rate_oos'], 0)} "
                f"| {info['auc_logistic_oos']:.3f} | {info['auc_cart2_oos']:.3f} | {info['auc_gbdt_oos']:.3f} "
                f"| {p_top} | {c_top} |"
            )
        L.append("")
        # Print readable CART leaves for the main targets on ALL_STRATEGIES and each strategy
        for tk in ("pb5_60d", "knife_6m", "beat_spy_12m"):
            info = tmap.get(tk)
            if not info or not info.get("cart_leaves"):
                continue
            L.append(f"**Árbol CART (prof. 2) — {info['label']}:**")
            for lv in info["cart_leaves"]:
                L.append(
                    f"- `{lv['rule']}` → train `{lv['n_train']}` ({_fp(lv['rate_train'], 0)}, α12m med {_fp(lv['ex12_train'], 1, True)}) "
                    f"· **OOS `{lv['n_oos']}` ({_fp(lv['rate_oos'], 0)}, α12m med {_fp(lv['ex12_oos'], 1, True)})**"
                )
            L.append("")

    L += ["---", "", "## Bloque 3 · Simulación de planes de entrada (coste de liquidez BIL A1 y SPY A2)", ""]
    for sk, blk in res["block3_entries"].items():
        L.append(f"### {ES.STRATEGY_SPECS[sk]['label']} (`n = {blk['n_episodes']}` episodios)")
        L.append("")
        L.append("| Plan de entrada | % inv. | % inv. gan.>50% | Ret A1 | α A1 todo | α A1 12–18 | α A1 19–26 | α A2 OOS | DD med | DD P10 | Sharpe |")
        L.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for r in blk["rows"]:
            L.append(
                f"| `{r['plan']}` | {_fp(r['avg_deployed'], 0)} | {_fp(r['avg_deployed_big_winners'], 0)} "
                f"| {_fp(r['mean_ret_a1'], 1, True)} | {_fp(r['mean_ex_a1_all'], 1, True)} "
                f"| {_fp(r['mean_ex_a1_train'], 1, True)} | {_fp(r['mean_ex_a1_oos'], 1, True)} "
                f"| {_fp(r['mean_ex_a2_oos'], 1, True)} | {_fp(r['med_dd'], 1)} | {_fp(r['p10_dd'], 1)} | {r['sharpe_proxy']:.2f} |"
            )
        L.append("")

    L += ["---", "", "## Bloque 4 · Validación de la salida técnica en 2 escalones (`trend_exit`)", ""]
    for sk, blk in res["block4_exits"].items():
        L.append(f"### {ES.STRATEGY_SPECS[sk]['label']} (`n = {blk['n_events']}` episodios sobreextendidos, `vProf < {blk['vprof_below']:.0f}`, `SMA {blk['sma_weeks']}s`)")
        L.append("")
        L.append("| Variante de salida | % Esc.1 | % Esc.2 | Ret A1 (12m) | α A1 todo | α A1 12–18 | α A1 19–26 | α A2 OOS | DD med | DD P10 |")
        L.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for r in blk["rows"]:
            L.append(
                f"| `{r['variant']}` | {_fp(r['s1_trigger_pct'], 0)} | {_fp(r['s2_trigger_pct'], 0)} "
                f"| {_fp(r['mean_ret_a1'], 1, True)} | {_fp(r['mean_ex_a1_all'], 1, True)} "
                f"| {_fp(r['mean_ex_a1_train'], 1, True)} | {_fp(r['mean_ex_a1_oos'], 1, True)} "
                f"| {_fp(r['mean_ex_a2_oos'], 1, True)} | {_fp(r['med_dd'], 1)} | {_fp(r['p10_dd'], 1)} |"
            )
        L.append("")

    L += ["---", "", "## Bloque 5 · Foco en cuchillos cayendo extremos (`dd_52w ≤ −30 %` y `ATR ≥ 2,7 %`)", ""]
    for sk, blk in (res.get("block5_extreme_knives") or {}).items():
        L.append(f"### {ES.STRATEGY_SPECS[sk]['label']} (`n = {blk['n_knives']}` episodios en zona de riesgo extremo)")
        L.append("")
        L.append("| Regla en cuchillo extremo | % inv. | Ret A1 (12m) | α A1 todo | α A1 12–18 | α A1 19–26 | α A2 OOS | DD med | DD P10 |")
        L.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
        for r in blk["rows"]:
            L.append(
                f"| `{r['rule']}` | {_fp(r['avg_deployed'], 0)} | {_fp(r['mean_ret_a1'], 1, True)} "
                f"| {_fp(r['mean_ex_a1_all'], 1, True)} | {_fp(r['mean_ex_a1_train'], 1, True)} "
                f"| {_fp(r['mean_ex_a1_oos'], 1, True)} | {_fp(r['mean_ex_a2_oos'], 1, True)} "
                f"| {_fp(r['med_dd'], 1)} | {_fp(r['p10_dd'], 1)} |"
            )
        L.append("")

    L += ["---", "", "## Bloque 6 · Simulación semanal (10 huecos, costes 15/40 pb)", "",
          "P4_WEEKLY_FIXED: reparto histórico fijo. P4_WEEKLY_ATR: ajuste operativo por ATR al cruce. "
          "Mismas entradas, costes y memoria de un primer escalón por posición. Sin optimización retrospectiva.",
          f"Fuente OHLCV: {res['ohlcv_source']}. Sin velas utilizables: {', '.join(res['missing_symbols']) or '—'}. "
          "Solo emisores con cotización; no se simulan aquí las bajas sin OHLCV. Validación temporal, no prospectiva.", ""]
    for sk, blk in (res.get("block6_portfolio") or {}).items():
        L.append(f"### {ES.STRATEGY_SPECS[sk]['label']} (cartera semanal 2012–2026)")
        L.append("")
        L.append("| Plan cartera | A1 CAGR | α A1 | α 12–18 | α 19–26 | A2 CAGR | Sharpe | Caída máx. | Liq. med. | Compras | Esc.1 | Rotación anual | Coste / capital inicial |")
        L.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for r in blk["rows"]:
            L.append(
                f"| `{r['plan']}` | {_fp(r['a1_cagr'], 1)} | {_fp(r['a1_alpha'], 1, True)} "
                f"| {_fp(r['a1_12_18'], 1, True)} | {_fp(r['a1_19_26'], 1, True)} | {_fp(r['a2_cagr'], 1)} "
                f"| {r['sharpe']:.2f} | {_fp(r['max_dd'], 1)} | {_fp(r['avg_cash_pct'], 0)} | {r['buys']} | {r['s1_trims']} "
                f"| {_fp(r['turnover'], 2)} | {_fp(r['cost_per_initial_unit'], 2)} |"
            )
        L.append("")

    return "\n".join(L)


def run(offline: bool = False, rebuild: bool = False) -> Dict[str, Any]:
    cfg = panel.load_config("strategy_comparison")
    # The technical study compares against SPY and parks idle cash in BIL or SPY, not sector ETFs.
    cfg["benchmarks"] = {"common": ["SPY"], "cash_etf": "BIL"}
    for strategy in cfg["strategies"]:
        strategy.pop("primary_benchmark", None)
        strategy.pop("extra_benchmarks", None)
    growth_study.build_panel(rebuild=rebuild, workers=worker_count(), online=not offline)
    dataset = weekly.prepare_dataset(cfg, rebuild=rebuild, offline=offline, skip_delisted=True,
                                     workers=worker_count())
    try:
        return _run_study(dataset, offline, rebuild)
    finally:
        dataset["deep_eval"].close()


def _run_study(dataset, offline, rebuild):
    from src.study.compare import _git_commit, _make_agile_deterioration_fn

    tag = dataset["tag"]
    tcfg = load_tech_cfg()
    ws, fridays = dataset["scored"], dataset["study_fridays"]
    passes_entry = _entry_verdict(dataset)
    symbols = _collect_candidate_universe(ws)
    ohlcv = load_or_fetch_ohlcv(symbols, tag, start="2008-01-01", offline=offline)

    grouped = {tk: g for tk, g in ohlcv.groupby("ticker")}
    if not {"SPY", "BIL", "^VIX"}.issubset(grouped):
        raise ValueError("Missing SPY, BIL or VIX in technical OHLCV")
    spy_raw = grouped["SPY"].sort_values("date").drop_duplicates("date").set_index("date")
    spy_raw["sma200"] = spy_raw["close"].rolling(200, min_periods=200).mean()
    bil_raw = grouped["BIL"].sort_values("date").drop_duplicates("date").set_index("date")
    vix_s = grouped["^VIX"].sort_values("date").drop_duplicates("date").set_index("date")["close"]

    timelines = ES.load_or_build_timelines(dataset, rebuild=rebuild, workers=worker_count(),
                                           thresholds={"small": ES.STRATEGY_SPECS["small"]["threshold"]})
    agile = _make_agile_deterioration_fn(dataset, timelines, "small")
    logger.info("Computing causal daily/weekly indicators for %d candidate tickers...", len(grouped) - 3)
    frames = {tk: _build_ticker_frame(g, spy_raw, vix_s, tcfg) for tk, g in grouped.items()
              if tk not in ("SPY", "BIL", "^VIX") and len(g) >= 50}
    logger.info("Building strictly point-in-time episodes...")
    ep_df = build_episodes(ws, fridays, passes_entry, frames, spy_raw, bil_raw)
    packed = _pack_arrays(frames, spy_raw["adj"], bil_raw["adj"])
    if ep_df.empty:
        raise ValueError("No eligible technical episodes with available OHLCV")

    logger.info("Episodes ready: %d (train=%d, oos=%d)", len(ep_df), int((ep_df["split"] == "train").sum()), int((ep_df["split"] == "oos").sum()))
    logger.info("Running Block 1 (bottoms/consolidation)...")
    b1 = run_block1_bottoms(ep_df, packed)
    logger.info("Running Block 2 (pure-numpy pattern discovery OOS)...")
    b2 = run_block2_discovery(ep_df)
    logger.info("Running Block 3 (entry plan simulations)...")
    b3 = run_block3_entries(ep_df, packed)
    logger.info("Running Block 4 (2-step technical exits, fixed ratcheting structural support)...")
    b4 = run_block4_exits(ws, fridays, frames, packed)
    logger.info("Running Block 5 (extreme falling knives deep dive)...")
    b5 = run_block5_extreme_knives(ep_df, packed)
    logger.info("Running Block 6 (realistic 10-slot portfolio simulation)...")
    b6 = run_block6_portfolio(ws, fridays, passes_entry, agile, frames, packed, spy_raw, bil_raw)

    res = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "code_commit": _git_commit(),
        "cache_tag": tag,
        "timeline_key": dataset.get("timeline_key"),
        "strategy_versions": {k: v["strategy_version"] for k, v in dataset["strategies"].items()},
        "technical_version": tcfg["version"],
        "study_version": dataset["cfg"]["version"],
        "ohlcv_source": ohlcv.attrs["source"],
        "missing_symbols": sorted(set(symbols) - set(frames) - {"SPY", "BIL", "^VIX"}),
        "fridays": fridays,
        "complete_12m": int(ep_df["ret_12m"].count()),
        "n_tickers": len(frames),
        "n_episodes": len(ep_df),
        "n_train": int((ep_df["split"] == "train").sum()),
        "n_oos": int((ep_df["split"] == "oos").sum()),
        "block1_bottoms": b1,
        "block2_discovery": b2,
        "block3_entries": b3,
        "block4_exits": b4,
        "block5_extreme_knives": b5,
        "block6_portfolio": b6,
    }
    out_d = _out_dir()
    panel.save_parquet(ep_df, out_d / "episodes.parquet")
    comparisons, trims = [], []
    for sk, portfolio in b6.items():
        for row in portfolio["rows"]:
            for idle in ("a1", "a2"):
                if idle not in row:
                    continue
                metrics = row[idle]
                key = {"strategy": sk, "idle": idle, "plan": row["plan"]}
                comparisons.append({**key, "cost_bps": row["cost_bps"],
                                    **{k: v for k, v in metrics.items() if k not in ("nav", "trims")}})
                trims.extend({**key, **trade} for trade in metrics["trims"])
    pd.DataFrame(comparisons).to_csv(out_d / "weekly_split_comparison.csv", index=False)
    pd.DataFrame(trims).to_csv(out_d / "weekly_trims.csv", index=False)
    (out_d / "results.json").write_text(json.dumps(res, indent=2, ensure_ascii=False), encoding="utf-8")
    (out_d / "report.md").write_text(_render_report(res), encoding="utf-8")
    logger.info("Technical study Pass 2 saved to %s", out_d)
    return res
