"""Pure numpy/pandas technical indicators (zero external TA/calendar dependencies).

Covers:
  - Trend: SMA 20/50/200, EMA 20, log-linear slopes + R2, distances
  - Momentum: Wilder RSI-14, Wilder ADX-14 (+DI/-DI), ROC 20/60
  - Volatility & gap risk: Wilder ATR-14, ATR %, realized vol 20/60/252d, 252d gap stats
  - Volume: ADV20, relative volume, SMA60, dollar volume median 20d, up/down volume ratio
  - Weekly resampling (strictly complete weeks only, no lookahead)
  - Returns, drawdowns, relative strength vs SPY, and 2y weekly beta/correlation vs SPY
"""
from datetime import date, timedelta
from functools import lru_cache
from typing import Any, Dict, Optional

import numpy as np
import pandas as pd


def _wilder_rma(series: pd.Series, window: int) -> pd.Series:
    """Wilder's smoothing (equivalent to EWM with alpha = 1 / window, min_periods = window)."""
    return series.ewm(alpha=1.0 / window, adjust=False, min_periods=window).mean()


def calculate_log_slope(series: pd.Series, window: int) -> pd.DataFrame:
    """Rolling OLS of log(series) on t = 0..window-1 -> daily log slope, annualized slope, R2."""
    log_y = np.log(series.where(series > 0))
    t = np.arange(window, dtype=float)
    weights = t - t.mean()
    t_var = float(t.var(ddof=0))

    def _cov(arr: np.ndarray) -> float:
        return float(np.mean(weights * (arr - np.mean(arr))))

    cov = log_y.rolling(window, min_periods=window).apply(_cov, raw=True)
    beta = cov / t_var
    y_var = log_y.rolling(window, min_periods=window).var(ddof=0)
    r2 = ((cov ** 2) / (t_var * y_var.replace(0.0, np.nan))).clip(0.0, 1.0)
    ann = np.exp(beta * 252.0) - 1.0
    return pd.DataFrame({"slope_daily_log": beta, "annualized_slope": ann, "r_squared": r2}, index=series.index)


def add_all_indicators(df_daily: pd.DataFrame, cfg: Dict[str, Any]) -> pd.DataFrame:
    """Computes trend, momentum, volatility, gap and volume indicators in one clean pass."""
    icfg = cfg["indicators"]
    df = df_daily.copy()
    close = df["close"].astype(float)
    high = df["high"].astype(float)
    low = df["low"].astype(float)
    open_ = df["open"].astype(float)
    vol = df["volume"].astype(float)
    prev_close = close.shift(1)

    # 1. Trend
    t_s = int(icfg["trend"]["sma_short"])
    t_m = int(icfg["trend"]["sma_medium"])
    t_l = int(icfg["trend"]["sma_long"])
    e_s = int(icfg["trend"]["ema_short"])
    df["sma20"] = close.rolling(t_s, min_periods=t_s).mean()
    df["sma50"] = close.rolling(t_m, min_periods=t_m).mean()
    df["sma200"] = close.rolling(t_l, min_periods=t_l).mean()
    df["ema20"] = close.ewm(span=e_s, adjust=False, min_periods=e_s).mean()

    df["close_vs_sma20"] = close / df["sma20"] - 1.0
    df["close_vs_sma50"] = close / df["sma50"] - 1.0
    df["close_vs_sma200"] = close / df["sma200"] - 1.0
    df["close_above_sma50"] = close > df["sma50"]
    df["close_above_sma200"] = close > df["sma200"]
    df["sma50_above_sma200"] = df["sma50"] > df["sma200"]

    s50 = calculate_log_slope(df["sma50"], int(icfg["trend"]["slope_medium_window"]))
    df["sma50_slope_20d_ann"] = s50["annualized_slope"]
    df["sma50_slope_20d_r2"] = s50["r_squared"]

    s200 = calculate_log_slope(df["sma200"], int(icfg["trend"]["slope_long_window"]))
    df["sma200_slope_63d_ann"] = s200["annualized_slope"]
    df["sma200_slope_63d_r2"] = s200["r_squared"]

    # 2. Momentum (Wilder RSI-14, ROC, Wilder ADX-14)
    rsi_w = int(icfg["momentum"]["rsi_window"])
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = _wilder_rma(gain, rsi_w)
    avg_loss = _wilder_rma(loss, rsi_w)
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    df["rsi14"] = np.where(avg_loss == 0.0, 100.0, 100.0 - (100.0 / (1.0 + rs)))
    df.loc[avg_gain.isna() | avg_loss.isna(), "rsi14"] = np.nan

    for w in icfg["momentum"]["roc_windows"]:
        df[f"roc{int(w)}"] = close / close.shift(int(w)) - 1.0

    # True Range & Wilder ATR-14
    tr = pd.concat([(high - low), (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
    atr_w = int(icfg["volatility"]["atr_window"])
    df["atr14"] = _wilder_rma(tr, atr_w)
    df["atr14_pct"] = df["atr14"] / close

    adx_w = int(icfg["momentum"]["adx_window"])
    up_move = high.diff()
    down_move = -low.diff()
    plus_dm = pd.Series(np.where((up_move > down_move) & (up_move > 0), up_move, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((down_move > up_move) & (down_move > 0), down_move, 0.0), index=df.index)
    tr_s = _wilder_rma(tr, adx_w)
    plus_di = 100.0 * _wilder_rma(plus_dm, adx_w) / tr_s.replace(0.0, np.nan)
    minus_di = 100.0 * _wilder_rma(minus_dm, adx_w) / tr_s.replace(0.0, np.nan)
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
    df["adx14"] = _wilder_rma(dx, adx_w)
    df["adx14_plus_di"] = plus_di
    df["adx14_minus_di"] = minus_di

    # 3. Volatility & gaps
    log_ret = np.log(close / prev_close)
    for w in icfg["volatility"]["rv_windows"]:
        wi = int(w)
        df[f"realized_volatility_{wi}d"] = log_ret.rolling(wi, min_periods=wi).std(ddof=1) * np.sqrt(252.0)
    df["volatility_20d_to_252d"] = df["realized_volatility_20d"] / df["realized_volatility_252d"].replace(0.0, np.nan)

    gw = int(icfg["volatility"]["gap_window"])
    df["gap_daily"] = open_ / prev_close - 1.0
    df["gap_abs_mean_252d"] = df["gap_daily"].abs().rolling(gw, min_periods=min(gw, 60)).mean()
    df["gap_abs_p95_252d"] = df["gap_daily"].abs().rolling(gw, min_periods=min(gw, 60)).quantile(0.95)
    df["gap_worst_neg_252d"] = df["gap_daily"].rolling(gw, min_periods=min(gw, 60)).min().clip(upper=0.0)

    # 4. Volume & liquidity
    adv_w = int(icfg["volume"]["adv_window"])
    sma_v_w = int(icfg["volume"]["sma_window"])
    df["adv20"] = vol.rolling(adv_w, min_periods=adv_w).mean()
    df["relative_volume"] = vol / df["adv20"].shift(1).replace(0.0, np.nan)
    df["volume_sma60"] = vol.rolling(sma_v_w, min_periods=sma_v_w).mean()
    df["volume_median20"] = vol.rolling(adv_w, min_periods=adv_w).median()
    df["dollar_volume"] = close * vol
    df["dollar_volume_median20"] = df["dollar_volume"].rolling(adv_w, min_periods=adv_w).median()

    up_vol = pd.Series(np.where(close > prev_close, vol, 0.0), index=df.index)
    dn_vol = pd.Series(np.where(close < prev_close, vol, 0.0), index=df.index)
    df["up_down_volume_ratio_20d"] = (
        up_vol.rolling(adv_w, min_periods=adv_w).sum()
        / dn_vol.rolling(adv_w, min_periods=adv_w).sum().replace(0.0, np.nan)
    )
    return df


@lru_cache(maxsize=32)
def _market_holidays(year: int) -> set[date]:
    """Recurring full-day US equity market closures. Early closes count as sessions."""
    from pandas.tseries.holiday import (
        AbstractHolidayCalendar, GoodFriday, Holiday, USLaborDay, USMartinLutherKingJr,
        USMemorialDay, USPresidentsDay, USThanksgivingDay, nearest_workday, sunday_to_monday,
    )
    cal = AbstractHolidayCalendar(rules=[
        Holiday("New Year", month=1, day=1, observance=sunday_to_monday),
        USMartinLutherKingJr, USPresidentsDay, GoodFriday, USMemorialDay,
        Holiday("Juneteenth", month=6, day=19, start_date="2022-01-01", observance=nearest_workday),
        Holiday("Independence", month=7, day=4, observance=nearest_workday),
        USLaborDay, USThanksgivingDay,
        Holiday("Christmas", month=12, day=25, observance=nearest_workday),
    ])
    return set(cal.holidays(f"{year}-01-01", f"{year}-12-31").date)


def is_session(day: date) -> bool:
    return day.weekday() < 5 and day not in _market_holidays(day.year)


@lru_cache(maxsize=2048)
def week_end_session(friday: date) -> date:
    while not is_session(friday):
        friday -= timedelta(days=1)
    return friday


def complete_week_rows(dates: pd.DatetimeIndex, cutoff: str) -> pd.Series:
    """Map each completed W-FRI period to its last actual session."""
    observed = dates[dates <= pd.Timestamp(cutoff)].normalize().unique()
    observed = observed[[is_session(d) for d in observed.date]]
    last = pd.Series(observed, index=observed).resample("W-FRI").max().dropna()
    last = last.loc[:cutoff]
    return last.loc[[d.date() == week_end_session(f.date()) for f, d in last.items()]]


def consecutive_weekly_closes(weekly: pd.DataFrame, cutoff: Optional[str] = None) -> pd.Series:
    """A missing closing session breaks a moving average; never silently shorten its calendar."""
    if weekly.empty:
        return pd.Series(dtype=float)
    closes = pd.to_numeric(weekly["close"], errors="coerce")
    if "datetime" in weekly:
        closes.index = pd.to_datetime(weekly["datetime"])
        closes = closes.sort_index().asfreq("W-FRI")
        if cutoff is not None:
            expected = pd.offsets.Week(weekday=4).rollback(pd.Timestamp(cutoff))
            if closes.index[-1] != expected:
                return closes.iloc[:0]
    valid = np.isfinite(closes) & (closes > 0)
    gaps = np.flatnonzero(~valid)
    return closes.iloc[gaps[-1] + 1:] if len(gaps) else closes


def resample_weekly(df_daily: pd.DataFrame, cutoff: Optional[str] = None) -> pd.DataFrame:
    """Resample to completed W-FRI periods only."""
    if df_daily.empty:
        return pd.DataFrame()
    df = df_daily.copy()
    df["datetime"] = pd.to_datetime(df["datetime"]).dt.normalize()
    df = df.drop_duplicates("datetime", keep="last")
    df = df.loc[df["datetime"].dt.date.map(is_session)]
    if df.empty:
        return pd.DataFrame()
    df = df.set_index("datetime").sort_index()
    actual = complete_week_rows(df.index, cutoff or df.index[-1].date().isoformat())
    weekly = df.resample("W-FRI").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    )
    weekly = weekly.loc[actual.index]
    weekly["close"] = df.loc[actual.to_numpy(), "close"].to_numpy()
    weekly["price_date"] = actual
    return weekly.reset_index()


def calculate_returns(df_daily: pd.DataFrame, rules: Dict[str, Any]) -> Dict[str, Any]:
    """Trailing price returns (1m, 3m, 6m, 1y, 3y, annualized 3y)."""
    if df_daily.empty:
        return {}
    close = df_daily["close"].astype(float).reset_index(drop=True)
    n = len(close)
    last = float(close.iloc[-1])

    def _ret(days: int) -> Optional[float]:
        if n <= days:
            return None
        base = float(close.iloc[-1 - days])
        return round(last / base - 1.0, 4) if base > 0 else None

    r3y = _ret(756)
    min_cov = float(rules["annualized_return_minimum_coverage"])
    ann_3y = None
    if r3y is not None and n >= int(756 * min_cov):
        ann_3y = round((1.0 + r3y) ** (1.0 / 3.0) - 1.0, 4)
    return {
        "return_1m": _ret(21),
        "return_3m": _ret(63),
        "return_6m": _ret(126),
        "return_1y": _ret(252),
        "return_3y": r3y,
        "return_3y_annualized": ann_3y,
    }


def calculate_drawdowns(df_daily: pd.DataFrame, rules: Dict[str, Any]) -> Dict[str, Any]:
    """52-week and 3-year drawdown metrics (distance from highs and worst peak-to-trough)."""
    if df_daily.empty:
        return {}
    close = df_daily["close"].astype(float).reset_index(drop=True)
    last = float(close.iloc[-1])
    w52 = close.tail(252)
    high_52w = float(w52.max())
    low_52w = float(w52.min())
    dd_52w = round(last / high_52w - 1.0, 10) if high_52w > 0 else None
    pos_52w = round((last - low_52w) / (high_52w - low_52w), 4) if high_52w > low_52w else None

    min_3y = int(rules["drawdown_minimum_coverage_3y"])
    max_dd_3y = None
    if len(close) >= min_3y:
        w3y = close.tail(756)
        roll_max = w3y.cummax()
        max_dd_3y = round(float((w3y / roll_max - 1.0).min()), 4)

    return {
        "high_52w": round(high_52w, 2),
        "low_52w": round(low_52w, 2),
        "drawdown_from_52w_high": dd_52w,
        "position_in_52w_range": pos_52w,
        "max_drawdown_3y": max_dd_3y,
    }


def calculate_relative_strength(df_daily: pd.DataFrame, spy_daily: pd.DataFrame,
                                windows: list, signal_pct: float) -> Dict[str, Any]:
    """Relative strength (excess return & ratio slope) vs real SPY over configured windows."""
    if df_daily.empty or spy_daily.empty:
        return {"status": "INSUFFICIENT_DATA", "benchmark": "SPY"}
    a = pd.Series(df_daily["close"].values, index=pd.to_datetime(df_daily["datetime"])).sort_index()
    b = pd.Series(spy_daily["close"].values, index=pd.to_datetime(spy_daily["datetime"])).sort_index()
    common = a.index.intersection(b.index)
    if len(common) < 25:
        return {"status": "INSUFFICIENT_DATA", "benchmark": "SPY"}

    a_al, b_al = a.loc[common], b.loc[common]
    ratio = a_al / b_al
    out: Dict[str, Any] = {
        "status": "VALID",
        "benchmark": "SPY",
        "common_sessions": int(len(common)),
        "rs_ratio_current": round(float(ratio.iloc[-1]), 4),
    }
    for w in windows:
        wi = int(w)
        if len(common) > wi:
            ra = float(a_al.iloc[-1] / a_al.iloc[-1 - wi] - 1.0)
            rb = float(b_al.iloc[-1] / b_al.iloc[-1 - wi] - 1.0)
            out[f"excess_return_{wi}d"] = round(ra - rb, 4)
            y = ratio.tail(wi).values
            t = np.arange(wi, dtype=float)
            slope = float(np.mean((t - t.mean()) * (y - y.mean())) / t.var(ddof=0))
            out[f"rs_slope_{wi}d"] = round(slope / float(np.mean(y)), 6) if np.mean(y) > 0 else None
        else:
            out[f"excess_return_{wi}d"] = None
            out[f"rs_slope_{wi}d"] = None

    ex63 = out.get("excess_return_63d")
    ex126 = out.get("excess_return_126d")
    if ex63 is not None and ex126 is not None:
        if ex63 > signal_pct and ex126 > signal_pct:
            out["summary"] = "OUTPERFORMING"
        elif ex63 < -signal_pct and ex126 < -signal_pct:
            out["summary"] = "UNDERPERFORMING"
        else:
            out["summary"] = "INLINE"
    else:
        out["summary"] = "INSUFFICIENT_DATA"
    return out


def calculate_market_sensitivity(stock_weekly: pd.DataFrame, spy_weekly: pd.DataFrame,
                                 rules: Dict[str, Any]) -> Dict[str, Any]:
    """Real 2-year weekly beta, correlation and annualized residual volatility vs SPY."""
    min_obs = int(rules["beta_minimum_observations"])
    max_weeks = int(rules["beta_weeks"])
    if stock_weekly.empty or spy_weekly.empty:
        return {"status": "INSUFFICIENT_HISTORY", "benchmark": "SPY"}

    s_df = pd.DataFrame(
        {"close": stock_weekly["close"].values},
        index=pd.to_datetime(stock_weekly["datetime"]),
    ).sort_index()
    m_df = pd.DataFrame(
        {"close": spy_weekly["close"].values},
        index=pd.to_datetime(spy_weekly["datetime"]),
    ).sort_index()

    prices = s_df.join(m_df, lsuffix="_s", rsuffix="_m", how="inner").tail(max_weeks + 1)
    joined = np.log(prices / prices.shift(1)).where(
        prices.index.to_series().diff().eq(pd.Timedelta(weeks=1)), axis=0
    ).dropna()
    if len(joined) < min_obs:
        return {"status": "INSUFFICIENT_HISTORY", "benchmark": "SPY", "observations": int(len(joined))}

    r_s = joined["close_s"].values
    r_m = joined["close_m"].values
    var_m = float(np.var(r_m, ddof=1))
    if var_m <= 0:
        return {"status": "INVALID_MARKET_VARIANCE", "benchmark": "SPY"}

    cov = float(np.cov(r_s, r_m, ddof=1)[0, 1])
    beta = cov / var_m
    corr = float(np.corrcoef(r_s, r_m)[0, 1]) if np.ptp(r_s) else None
    alpha = float(np.mean(r_s) - beta * np.mean(r_m))
    eps = r_s - (alpha + beta * r_m)
    resid_vol = float(np.std(eps, ddof=1) * np.sqrt(52.0))
    return {
        "benchmark": "SPY",
        "beta_2y_weekly": round(beta, 3),
        "market_correlation_2y": round(corr, 3) if corr is not None else None,
        "residual_volatility_2y": round(resid_vol, 4),
        "beta_observations": int(len(joined)),
        "status": "VALID",
    }
