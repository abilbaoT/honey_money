"""Price checks of a study: do the labels and the variables translate into returns, and which quality /
valuation / filter proposals give the best portfolios (config "portfolio_test")?

Portfolios: at each cohort date, the top N of the population by the proposal's score, equal weights, held one
year and rebalanced (the 1-year total returns of the panel). The score is the one a FAST pillar computes on
percentiles: each variable is its percentile inside the cohort's population (inverted when lower is better),
a pillar is the mean of its variables with data (a missing one gives its weight to the others), the quality
is the weighted mean of the pillars, and with a valuation the combined score is Q^a × V^(1-a) as in
src/scoring/selection.py. Only companies with a price history can be bought (they still trade today): the
level of the returns is biased upwards, the comparison between proposals much less.
"""
import math
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from src.study import stats as S
from src.study.analysis import _f, label


# ---------------------------------------------------------------------------
# Scores
# ---------------------------------------------------------------------------

def _pct(df: pd.DataFrame, var: str, sign: str) -> np.ndarray:
    col = f"pct:{var}"
    x = df[col].values.astype(float) if col in df else S.percentile_within(df[var].astype(float).values, df["t0"].values)
    return 1.0 - x if sign == "-" else x


def quality_score(df: pd.DataFrame, proposal: Dict[str, Any]) -> np.ndarray:
    num = np.zeros(len(df))
    den = np.zeros(len(df))
    for pillar in proposal["pillars"].values():
        cols = np.column_stack([_pct(df, v, s) for v, s in pillar["variables"].items()])
        with np.errstate(invalid="ignore"):
            p = np.nanmean(np.where(np.isnan(cols), np.nan, cols), axis=1)
        ok = ~np.isnan(p)
        num[ok] += pillar["weight"] * p[ok]
        den[ok] += pillar["weight"]
    out = np.full(len(df), np.nan)
    has = den > 0
    out[has] = num[has] / den[has]
    return out


def combined(q: np.ndarray, v: Optional[np.ndarray], a: float) -> np.ndarray:
    if v is None or a >= 1.0:
        return q
    return np.power(np.clip(q, 0, None), a) * np.power(np.clip(v, 0, None), 1.0 - a)


# ---------------------------------------------------------------------------
# Portfolios
# ---------------------------------------------------------------------------

def _long_h(cfg: Dict[str, Any]) -> int:
    return max(cfg["returns"]["horizons_years"])


def _mid_h(cfg: Dict[str, Any]) -> int:
    hs = sorted(cfg["returns"]["horizons_years"])
    return hs[-2] if len(hs) >= 2 else hs[-1]


def _sec_bench(cfg: Dict[str, Any]) -> Optional[str]:
    return cfg.get("returns", {}).get("secondary_benchmark")


def portfolio(df: pd.DataFrame, score: np.ndarray, top_n: int, cohorts: List[str],
              sec: Optional[str] = None) -> Dict[str, Any]:
    """Freeze the top N at entry. Never promote a survivor when a selected name loses coverage."""
    d = df.assign(_s=score)
    years = []
    picks = []
    sec_col = f"excess_{sec.lower()}_1y" if sec else None
    has_sec = bool(sec_col and sec_col in df.columns)
    for t0 in cohorts:
        g = d[(d["t0"] == t0) & d["_s"].notna()]
        if "entry_price" in g:
            g = g[g["entry_price"] > 0]
        if len(g) < top_n:
            continue
        top = g.nlargest(top_n, "_s")
        picks.append(top)
        if top[["ret_1y", "excess_1y"]].isna().any().any():
            continue
        port = float(top["ret_1y"].mean())
        spy = float((top["ret_1y"] - top["excess_1y"]).iloc[0])
        sec_r = float((top["ret_1y"] - top[sec_col]).dropna().iloc[0]) if (has_sec and top[sec_col].notna().any()) else None
        years.append((t0, port, spy, sec_r))
    if not picks:
        return {}
    p = np.array([y[1] for y in years])
    s = np.array([y[2] for y in years])
    n = len(years)
    cagr_p = float(np.prod(1 + p) ** (1 / n) - 1) if n else None
    cagr_s = float(np.prod(1 + s) ** (1 / n) - 1) if n else None
    sec_vals = [y[3] for y in years if y[3] is not None]
    cagr_sec = float(np.prod(1 + np.array(sec_vals)) ** (1 / n) - 1) if n and len(sec_vals) == n else None
    allp = pd.concat(picks)
    r1 = allp["ret_1y"].dropna().values
    wins, losses = r1[r1 > 0], r1[r1 < 0]
    payoff = float(wins.mean() / abs(losses.mean())) if (len(wins) and len(losses)) else None
    return {"years": years, "cagr": cagr_p, "spy": cagr_s, "excess": cagr_p - cagr_s if n else None,
            "missing_returns": int(allp["ret_1y"].isna().sum()), "incomplete_years": len(picks) - n,
            "excess_sec": (cagr_p - cagr_sec) if cagr_sec is not None else None,
            "beat": float(np.mean(p > s)) if n else None, "worst": float((p - s).min()) if n else None, "n_years": n,
            "big_win_1y": float(np.mean(r1 >= 0.50)) if len(r1) else None,
            "big_loss_1y": float(np.mean(r1 <= -0.40)) if len(r1) else None,
            "payoff_1y": payoff, "picks": allp}


def _entry_cohorts(df: pd.DataFrame) -> List[str]:
    return sorted(df["t0"].unique())


def _header(h_long: int, sec: Optional[str], test_start: str) -> List[str]:
    if sec:
        return [
            f"| Propuesta | Rentab. anual | vs SPY | vs {sec} | Años gana | Peor vs SPY | vs SPY {test_start}+ | ≥+50% (1a) | ≤−40% (1a) | Ratio G/P | 2× ({h_long}a) | % éxito | Med. exc. {h_long}a |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    return [
        f"| Propuesta | Rentab. anual cartera | Frente al SPY | Años que gana | Peor año vs SPY | Frente al SPY {test_start}+ | % éxito elegidas | Mediana exceso {h_long}a de las elegidas |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]


def _row(name: str, r: Dict[str, Any], sub: Dict[str, Any], comp: Optional[float], h_long: int,
         sec: Optional[str]) -> str:
    cols = 13 if sec else 8
    if not r:
        return "| " + name + " |" + " — |" * (cols - 1)
    if r["incomplete_years"]:
        name += f" ({r['incomplete_years']} cohortes incompletas; {r['missing_returns']} sin retorno)"
    ex_col = f"excess_{h_long}y"
    med_ex = r["picks"][ex_col].median() if ex_col in r["picks"] and r["picks"][ex_col].notna().any() else None
    if sec:
        ret_col = f"ret_{h_long}y"
        if ret_col in r["picks"] and r["picks"][ret_col].notna().any():
            cum = (1.0 + r["picks"][ret_col].dropna().values) ** h_long - 1.0
            two_x = float(np.mean(cum >= 1.0))
        else:
            two_x = None
        return (f"| {name} | {_f(r['cagr'], 1, True)} | {_f(r['excess'], 1, True)} | {_f(r['excess_sec'], 1, True)} | "
                f"{_f(r['beat'], 0, True)} | {_f(r['worst'], 1, True)} | {_f(sub.get('excess') if sub else None, 1, True)} | "
                f"{_f(r['big_win_1y'], 0, True)} | {_f(r['big_loss_1y'], 0, True)} | {_f(r['payoff_1y'], 2, False)} | "
                f"{_f(two_x, 0, True)} | {_f(comp, 0, True)} | {_f(med_ex, 1, True)} |")
    return (f"| {name} | {_f(r['cagr'], 1, True)} | {_f(r['excess'], 1, True)} | {_f(r['beat'], 0, True)} | "
            f"{_f(r['worst'], 1, True)} | {_f(sub.get('excess') if sub else None, 1, True)} | {_f(comp, 0, True)} | "
            f"{_f(med_ex, 1, True)} |")


def _evaluate(df, score, top_n, cohorts, test, y_comp, sec: Optional[str]) -> Tuple[Dict, Dict, Optional[float]]:
    r = portfolio(df, score, top_n, cohorts, sec=sec)
    sub = portfolio(df, score, top_n, [c for c in cohorts if c in test], sec=sec)
    comp = None
    if r:
        idx = r["picks"].index
        yy = y_comp.loc[idx].dropna()
        comp = float(yy.astype(bool).mean()) if len(yy) else None
    return r, sub, comp


def apply_gate(df: pd.DataFrame, gate: Optional[Dict[str, Any]]) -> pd.DataFrame:
    """Filter a panel by a single condition or {'all': [...]} of conditions (min/max/in/not_in)."""
    if gate is None:
        return df
    conds = gate["all"] if "all" in gate else [gate]
    m = pd.Series(True, index=df.index)
    for c in conds:
        s = df[c["variable"]]
        if "min" in c:
            m &= (s >= c["min"]).fillna(False)
        if "max" in c:
            m &= (s <= c["max"]).fillna(False)
        if "in" in c:
            m &= s.isin(c["in"]).fillna(False)
        if "not_in" in c:
            m &= (~s.isin(c["not_in"])).fillna(True)
    return df[m]


# ---------------------------------------------------------------------------
# Report section
# ---------------------------------------------------------------------------

def section(cfg: Dict[str, Any], panel: pd.DataFrame, pop: pd.DataFrame) -> List[str]:
    pt = cfg["portfolio_test"]
    h = cfg["cohorts"]["primary_horizon_years"]
    h_long, h_mid = _long_h(cfg), _mid_h(cfg)
    sec = _sec_bench(cfg)
    labels = cfg["outcomes"]["labels"]
    test = cfg["cohorts"]["test"]
    test_start = test[0][:4]
    hdr = _header(h_long, sec, test_start)
    L: List[str] = ["\n## 7. Comprobación con precios\n"]
    priced = pop["ret_1y"].notna()
    bench_txt = f"SPY e {sec}" if sec else "SPY"
    L.append(f"Observaciones de la población con precio a 1 año: {int(priced.sum())} de {len(pop)} "
             f"({_f(priced.mean(), 0, True)}); la ausencia de precio no prueba una baja. Se selecciona antes de medir "
             f"el retorno y se excluyen del rendimiento agregado las cohortes incompletas (sesgo de supervivencia). Rentabilidades "
             f"totales con dividendos; {bench_txt} en el mismo periodo.\n")

    # 7.1 labels against returns
    ex_long, ex_mid = f"excess_{h_long}y", f"excess_{h_mid}y"
    ret_long = f"ret_{h_long}y"
    L.append("### 7.1. ¿Las empresas de cada etiqueta rinden más en bolsa?\n")
    L.append(f"| Definición | Con etiqueta: exc. anual {h_long}a (mediana) | Sin ella | Nº con / sin | Exc. anual {h_mid}a con / sin | 2× ({h_long}a) con / sin |")
    L.append("|---|---:|---:|---:|---:|---:|")
    for k, spec in labels.items():
        y = label(pop, h, spec)
        m = y.notna() & pop[ex_long].notna()
        yes, no = pop.loc[m & (y == True), ex_long], pop.loc[m & (y == False), ex_long]  # noqa: E712
        mm = y.notna() & pop[ex_mid].notna()
        ym, nm = pop.loc[mm & (y == True), ex_mid], pop.loc[mm & (y == False), ex_mid]  # noqa: E712
        ry = ((1.0 + pop.loc[m & (y == True), ret_long]) ** h_long - 1.0 >= 1.0).mean() if len(yes) else None  # noqa: E712
        rn = ((1.0 + pop.loc[m & (y == False), ret_long]) ** h_long - 1.0 >= 1.0).mean() if len(no) else None  # noqa: E712
        L.append(f"| {spec['label']} | {_f(yes.median(), 1, True)} | {_f(no.median(), 1, True)} | {len(yes)} / {len(no)} | "
                 f"{_f(ym.median(), 1, True)} / {_f(nm.median(), 1, True)} | {_f(ry, 0, True)} / {_f(rn, 0, True)} |")

    # 7.2 variables against later returns
    L.append("\n### 7.2. Cada variable frente a la rentabilidad posterior (frente al SPY)\n")
    L.append(f"Correlación de rangos media por cohorte entre el percentil de la variable y el exceso anual a 1 y {h_long} años, "
             "y exceso medio a 1 año del quintil alto menos el bajo.\n")
    L.append(f"| Variable | Grupo | Hip. | Corr. 1a | Corr. {h_long}a | Q5 − Q1 a 1a | Cohortes con corr. 1a del signo de la hipótesis |")
    L.append("|---|---|:-:|---:|---:|---:|:-:|")
    rows = []
    for v, meta in cfg["variables"]["items"].items():
        if f"pct:{v}" not in pop:
            continue
        x = pop[f"pct:{v}"].values.astype(float)
        ic1, icl, agree = [], [], 0
        n_c = 0
        for t0, g in pop.groupby("t0"):
            xi = g[f"pct:{v}"].values.astype(float)
            a = S.spearman(xi, g["excess_1y"].values.astype(float))
            b = S.spearman(xi, g[ex_long].values.astype(float))
            if a is not None:
                ic1.append(a)
                n_c += 1
                if (a > 0) == (meta.get("hypothesis", "+") == "+"):
                    agree += 1
            if b is not None:
                icl.append(b)
        bins = S.quantile_bins(x, 5)
        e = pop["excess_1y"].values.astype(float)
        hi, lo = np.nanmean(e[bins == 5]) if (bins == 5).any() else np.nan, np.nanmean(e[bins == 1]) if (bins == 1).any() else np.nan
        rows.append((v, meta, S.mean_or_none(ic1), S.mean_or_none(icl), hi - lo, agree, n_c))
    rows.sort(key=lambda r: -abs(r[2] or 0))
    for v, meta, a, b, spread, agree, n_c in rows:
        L.append(f"| `{v}` | {meta['group']} | {meta.get('hypothesis', '')} | {_f(a)} | {_f(b)} | {_f(spread, 1, True)} | {agree}/{n_c} |")

    # 7.3 portfolios
    y_comp = label(pop, h, labels[cfg["outcomes"]["primary_label"]])
    cohorts = _entry_cohorts(pop)
    if not cohorts:
        return L + ["Sin cohortes de entrada disponibles.\n"]
    L.append(f"\n### 7.3. Carteras: top {pt['top_n']} con rebalanceo anual ({cohorts[0][:4]}–{cohorts[-1][:4]}, {len(cohorts)} años)\n")
    L.append(f"Cada fila: rentabilidad anual compuesta de la cartera, exceso frente a {bench_txt}, años que bate al SPY, "
             f"peor año relativo, exceso en prueba ({test_start}+), asimetría (cola derecha/izquierda y ratio ganancia/pérdida), "
             f"% que cumple la etiqueta y mediana del exceso a {h_long} años.\n")
    L.append("**a) Propuestas de calidad / arquetipos (sin precio):**\n")
    L += hdr
    qscores = {}
    for name, prop in pt["quality_proposals"].items():
        q = quality_score(pop, prop)
        qscores[name] = q
        r, sub, comp = _evaluate(pop, q, pt["top_n"], cohorts, test, y_comp, sec)
        L.append(_row(f"{name}: {prop['label']}", r, sub, comp, h_long, sec))
    base = pt["base_proposal"]
    q = qscores[base]
    L.append(f"\n**b) Valoración sobre `{base}` (combinada Q^a × V^(1−a); V = percentil de la variable de precio):**\n")
    L += hdr
    for vname in pt["valuations"]:
        v = _pct(pop, vname, "+")
        for a in pt["quality_exponents"]:
            r, sub, comp = _evaluate(pop, combined(q, v, a), pt["top_n"], cohorts, test, y_comp, sec)
            L.append(_row(f"`{vname}`, a = {a}", r, sub, comp, h_long, sec))
    L.append("\n**c) Solo precio (referencia):**\n")
    L += hdr
    for vname in pt["valuations"]:
        r, sub, comp = _evaluate(pop, _pct(pop, vname, "+"), pt["top_n"], cohorts, test, y_comp, sec)
        L.append(_row(f"`{vname}`", r, sub, comp, h_long, sec))

    # 7.4 survivorship check (disappearances by quintile on full population, including unpriced)
    if f"h{h}_alive" in pop.columns and f"h{h}_gone_profitable" in pop.columns:
        L.append(f"\n### 7.4. Control de supervivencia (`{base}`, quintiles sobre TODA la población a {h} años)\n")
        L.append("| Quintil | Observaciones medibles | Desaparecen (%) | Desaparecen sanas / probable OPA (%) | Desaparecen en pérdidas o deuda (%) | Sin precio hoy (%) |")
        L.append("|---|---:|---:|---:|---:|---:|")
        bins = S.quantile_bins(q, 5)
        has_h = pop[f"h{h}_alive"].notna()
        for b in range(1, 6):
            mb = has_h & (bins == b)
            sub_df = pop[mb]
            if sub_df.empty:
                continue
            gone = sub_df[f"h{h}_alive"] == False  # noqa: E712
            gp = sub_df[f"h{h}_gone_profitable"]
            g_ok = (gone & (gp == True)).mean()  # noqa: E712
            g_bad = (gone & (gp == False)).mean()  # noqa: E712
            unp = sub_df["ret_1y"].isna().mean()
            L.append(f"| Q{b} | {len(sub_df)} | {_f(gone.mean(), 1, True)} | {_f(g_ok, 1, True)} | {_f(g_bad, 1, True)} | {_f(unp, 1, True)} |")
    return L


def gate_section(cfg: Dict[str, Any], panel: pd.DataFrame, add_pct) -> List[str]:
    """Same best proposal (and optional archetype proposals) over different filter thresholds / segments."""
    pt = cfg["portfolio_test"]
    h = cfg["cohorts"]["primary_horizon_years"]
    h_long = _long_h(cfg)
    sec = _sec_bench(cfg)
    test = cfg["cohorts"]["test"]
    hdr = _header(h_long, sec, test[0][:4])
    prop = pt["quality_proposals"][pt["base_proposal"]]
    L = ["\n**d) Filtros previos, segmentos de tamaño y arquetipos (población restringida):**\n"] + hdr
    variables = [v for v in cfg["variables"]["items"] if v in panel.columns]
    for name, g in pt["gates"].items():
        pop = apply_gate(panel, g)
        if len(pop) < pt["top_n"] * 2:
            continue
        pop = add_pct(pop.copy(), variables)
        p_use = pt["quality_proposals"][g["proposal"]] if (isinstance(g, dict) and "proposal" in g) else prop
        q = quality_score(pop, p_use)
        val_var = g.get("valuation", pt["base_valuation"]["variable"]) if isinstance(g, dict) else pt["base_valuation"]["variable"]
        exp = g.get("exponent", pt["base_valuation"]["exponent"]) if isinstance(g, dict) else pt["base_valuation"]["exponent"]
        v = _pct(pop, val_var, "+") if val_var else None
        sc = combined(q, v, exp)
        y_comp = label(pop, h, cfg["outcomes"]["labels"][cfg["outcomes"]["primary_label"]])
        r, sub, comp = _evaluate(pop, sc, pt["top_n"], _entry_cohorts(pop), test, y_comp, sec)
        L.append(_row(f"{name} ({len(pop)} obs.)", r, sub, comp, h_long, sec))
    return L
