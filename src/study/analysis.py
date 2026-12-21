"""Which candidate variables separate the companies a strategy looks for (study labels) from the rest.

Everything is measured on the within-cohort percentile of each variable, so the level shifts between market
regimes (in 2021 every company grew more) do not leak into the comparison. Per variable:
- AUC: probability that a company with the label ranks above one without it (0.5 = no information; below 0.5,
  the variable works the other way round), stratified by cohort;
- AUC at equal current growth: the same inside cohort × tercile of the current 3-year growth, i.e. what the
  variable adds to "it is growing now";
- per regime and train / test (fitted on the train cohorts, checked on the later ones);
- rate of the label by quintile of the variable.
Then the redundancy between the best variables and two multivariate checks fitted on train and measured on
test: forward selection with an L2 logistic regression, and an equal-weight score of the best variables (the
way a FAST pillar would use them).
"""
import json
import logging
import math
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from src.study import stats as S

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Labels and population
# ---------------------------------------------------------------------------

def label(df: pd.DataFrame, h: int, spec: Dict[str, Any]) -> pd.Series:
    """True / False when the outcome decides it, NaN when it cannot be known (company gone, data missing)."""
    n = len(df)
    def col(name: str) -> pd.Series:
        s = df.get(f"h{h}_{name}")
        return s if s is not None else pd.Series([np.nan] * n, index=df.index)

    g = col("rev_per_share_cagr") if spec.get("use_per_share_growth") else col("rev_cagr")
    roic, ch = col("roic_end"), col("roic_change")
    om_end, om_ch = col("op_margin_end"), col("op_margin_change")
    sh_cagr = col("shares_cagr")
    out = pd.Series(np.nan, index=df.index, dtype=object)
    cap = spec.get("roic_cap_for_change")
    if cap is not None:                                 # 120 % -> 90 % is no deterioration: compare capped levels
        start = roic - ch
        ch = roic.clip(upper=cap) - start.clip(upper=cap)
    if "rev_cagr_below" in spec:                        # a failure label: any condition makes it true
        bad = (g < spec["rev_cagr_below"]).fillna(False)
        known_good = (g >= spec["rev_cagr_below"]).fillna(False)
        if "roic_end_below" in spec:
            bad |= (roic < spec["roic_end_below"]).fillna(False)
            known_good &= (roic >= spec["roic_end_below"]).fillna(False)
        if "shares_cagr_above" in spec:
            bad |= (sh_cagr > spec["shares_cagr_above"]).fillna(False)
            known_good &= (sh_cagr <= spec["shares_cagr_above"]).fillna(False)
        out[known_good] = False
        out[bad] = True
    else:                                               # a success label: every condition must hold
        conds: List[Tuple[pd.Series, float, str]] = [(g, spec["rev_cagr_min"], "gte")]
        if "roic_end_min" in spec:
            conds.append((roic, spec["roic_end_min"], "gte"))
        if "roic_change_min" in spec:
            conds.append((ch, spec["roic_change_min"], "gte"))
        if "op_margin_end_min" in spec:
            conds.append((om_end, spec["op_margin_end_min"], "gte"))
        if "op_margin_change_min" in spec:
            conds.append((om_ch, spec["op_margin_change_min"], "gte"))
        if "shares_cagr_max" in spec:
            conds.append((sh_cagr, spec["shares_cagr_max"], "lte"))
        fail = pd.Series(False, index=df.index)
        known = pd.Series(True, index=df.index)
        for s, thr, op in conds:
            bad_c = (s < thr) if op == "gte" else (s > thr)
            fail |= bad_c.fillna(False)
            known &= s.notna()
        if "roic_or_margin_inflection" in spec:
            inf = spec["roic_or_margin_inflection"]
            ok_roic = (roic >= inf["roic_high_min"]) & (ch >= inf.get("roic_high_change_min", -0.02))
            ok_inf = (roic >= inf["roic_inflect_end_min"]) & (ch >= inf["roic_inflect_change_min"])
            ok_om = (om_ch >= inf["op_margin_change_min"]) & (om_end >= inf.get("op_margin_end_min", 0.0))
            passed_any = ok_roic.fillna(False) | ok_inf.fillna(False) | ok_om.fillna(False)
            known_any = (roic.notna() & ch.notna()) | (om_end.notna() & om_ch.notna())
            fail |= known_any & ~passed_any
            known &= known_any
        out[known & ~fail] = True
        out[fail] = False
    alive = df.get(f"h{h}_alive")
    if alive is not None:
        out[alive.fillna(False) != True] = np.nan  # noqa: E712  gone or not yet measurable
    return out


def growers(df: pd.DataFrame, cfg: Dict[str, Any]) -> pd.DataFrame:
    g = cfg["population"].get("growers")
    if not g:
        return df.copy()
    if "variable" in g:
        var = g["variable"]
    else:
        var = next(k for k, v in cfg["variables"]["items"].items() if v.get("spec", {}).get("metric") == g["metric"])
    return df[df[var] >= g["min"]].copy()


def add_percentiles(df: pd.DataFrame, variables: List[str]) -> pd.DataFrame:
    df = df.copy()
    for v in variables:
        df[f"pct:{v}"] = S.percentile_within(df[v].astype(float).values, df["t0"].values)
    return df


# ---------------------------------------------------------------------------
# Per variable
# ---------------------------------------------------------------------------

def _mask(df: pd.DataFrame, y: pd.Series, cohorts: Optional[List[str]] = None) -> np.ndarray:
    m = y.notna().to_numpy().copy()
    if cohorts is not None:
        m &= df["t0"].isin(cohorts).values
    return m


def variable_table(df: pd.DataFrame, cfg: Dict[str, Any], y: pd.Series, fade: pd.Series) -> pd.DataFrame:
    items = cfg["variables"]["items"]
    coh = cfg["cohorts"]
    q = cfg["analysis"]["quantiles"]
    growth_var = "rev_cagr_3y"
    terc = np.minimum(2, np.floor(S.percentile_within(df[growth_var].astype(float).values, df["t0"].values) * 3))
    strata_growth = df["t0"].astype(str).values + "|" + terc.astype(str)
    strata_sector = strata_growth + "|" + df["ff12"].astype(str).values
    roic_terc = np.minimum(2, np.floor(S.percentile_within(df["roic_latest"].astype(float).values, df["t0"].values) * 3))
    strata_roic = df["t0"].astype(str).values + "|" + roic_terc.astype(str)
    rows = []
    train = df["t0"].isin(coh["train"])
    for v, meta in items.items():
        if f"pct:{v}" not in df:
            continue
        x = df[f"pct:{v}"].values.astype(float)
        yl = y.values
        row: Dict[str, Any] = {"variable": v, "group": meta["group"], "label": meta["label"],
                               "train_coverage": float(df.loc[train, v].notna().mean()),
                               "hypothesis": meta.get("hypothesis", ""), "coverage": float(np.mean(~np.isnan(df[v].astype(float).values)))}

        def auc_on(m, strata):
            mm = m & ~np.isnan(x)
            return S.stratified_auc(x[mm], yl[mm].astype(bool), strata[mm]) if mm.sum() > 30 else None

        m_all = _mask(df, y)
        cohort_strata = df["t0"].astype(str).values
        row["auc"] = auc_on(m_all, cohort_strata)
        row["auc_same_growth"] = auc_on(m_all, strata_growth)
        row["auc_same_sector"] = auc_on(m_all, strata_sector)
        row["auc_same_roic"] = auc_on(m_all, strata_roic)
        row["auc_train"] = auc_on(_mask(df, y, coh["train"]), strata_growth)
        row["auc_test"] = auc_on(_mask(df, y, coh["test"]), strata_growth)
        for name, cs in coh["regimes"].items():
            row[f"regime:{name}"] = auc_on(_mask(df, y, cs), strata_growth)
        mf = _mask(df, fade) & ~np.isnan(x)
        row["auc_fade"] = S.stratified_auc(x[mf], fade.values[mf].astype(bool), strata_growth[mf]) if mf.sum() > 30 else None
        bins = S.quantile_bins(x, q)
        rates = []
        for b in range(1, q + 1):
            mb = m_all & (bins == b)
            rates.append(float(np.mean(yl[mb].astype(bool))) if mb.sum() >= 20 else None)
        row["rate_by_quantile"] = rates
        regs = [row[f"regime:{n}"] for n in coh["regimes"]]
        side = 1 if (row["auc_same_growth"] or 0.5) >= 0.5 else -1
        row["regimes_same_side"] = sum(1 for a in regs if a is not None and (a - 0.5) * side > 0.01)
        row["regimes_measured"] = sum(1 for a in regs if a is not None)
        rows.append(row)
    t = pd.DataFrame(rows)
    t["strength"] = (t["auc_same_growth"] - 0.5).abs()
    return t.sort_values("strength", ascending=False).reset_index(drop=True)


# ---------------------------------------------------------------------------
# Redundancy and multivariate checks
# ---------------------------------------------------------------------------

def redundancy(df: pd.DataFrame, variables: List[str]) -> pd.DataFrame:
    m = pd.DataFrame(index=variables, columns=variables, dtype=float)
    for a in variables:
        for b in variables:
            m.loc[a, b] = 1.0 if a == b else S.spearman(df[f"pct:{a}"].values, df[f"pct:{b}"].values)
    return m


def _matrix(df: pd.DataFrame, variables: List[str]) -> np.ndarray:
    X = np.column_stack([df[f"pct:{v}"].values.astype(float) for v in variables]) if variables else np.zeros((len(df), 0))
    return np.where(np.isnan(X), 0.5, X) - 0.5


def forward_selection(df: pd.DataFrame, y: pd.Series, candidates: List[str], cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    coh, an = cfg["cohorts"], cfg["analysis"]
    tr, te = _mask(df, y, coh["train"]), _mask(df, y, coh["test"])
    ytr, yte = y.values[tr].astype(float), y.values[te].astype(bool)
    chosen: List[str] = []
    steps = []
    for _ in range(an["max_model_variables"]):
        best = None
        for v in candidates:
            if v in chosen:
                continue
            vs = chosen + [v]
            w = S.logistic_fit(_matrix(df[tr], vs), ytr, an["logistic_l2"])
            a = S.auc(S.logistic_predict(w, _matrix(df[tr], vs)), ytr.astype(bool))
            if best is None or a > best[1]:
                best = (v, a)
        if best is None:
            break
        chosen.append(best[0])
        w = S.logistic_fit(_matrix(df[tr], chosen), ytr, an["logistic_l2"])
        steps.append({"added": best[0], "variables": list(chosen), "auc_train": best[1],
                      "auc_test": S.auc(S.logistic_predict(w, _matrix(df[te], chosen)), yte),
                      "coefficients": dict(zip(chosen, w[1:].tolist()))})
    return steps


def equal_weight_scores(df: pd.DataFrame, y: pd.Series, table: pd.DataFrame, cfg: Dict[str, Any],
                        rho: pd.DataFrame) -> List[Dict[str, Any]]:
    """Average of the oriented percentiles of the k best variables on train (skipping redundant ones)."""
    coh, an = cfg["cohorts"], cfg["analysis"]
    ok = table[(table["train_coverage"] >= an["min_coverage"]) & table["auc_train"].notna()].copy()
    ok["train_strength"] = (ok["auc_train"] - 0.5).abs()
    ok = ok.sort_values(["train_strength", "variable"], ascending=[False, True])
    picked: List[Tuple[str, int]] = []
    for r in ok.itertuples(index=False):
        if any(abs(rho.loc[r.variable, p] if r.variable in rho.index and p in rho.columns else 0.0) >= an["redundancy_rho"]
               for p, _ in picked):
            continue
        picked.append((r.variable, 1 if r.auc_train >= 0.5 else -1))
        if len(picked) >= an["max_model_variables"]:
            break
    out = []
    te, tr = _mask(df, y, coh["test"]), _mask(df, y, coh["train"])
    for k in range(1, len(picked) + 1):
        cols = []
        for v, sgn in picked[:k]:
            x = df[f"pct:{v}"].values.astype(float)
            cols.append(x if sgn > 0 else 1.0 - x)
        score = np.nanmean(np.column_stack(cols), axis=1)
        out.append({"variables": [f"{v}{'' if s > 0 else ' (invertida)'}" for v, s in picked[:k]],
                    "auc_train": S.auc(score[tr], y.values[tr].astype(bool)),
                    "auc_test": S.auc(score[te], y.values[te].astype(bool)), "score": score})
    return out


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _f(x: Optional[float], d: int = 2, pct: bool = False) -> str:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "—"
    s = f"{x * 100:.{d}f} %" if pct else f"{x:.{d}f}"
    return s.replace(".", ",")


def _cohort_table(df_all: pd.DataFrame, gr: pd.DataFrame, cfg: Dict[str, Any], labels: Dict[str, pd.Series]) -> List[str]:
    h = cfg["cohorts"]["primary_horizon_years"]
    has_gp = f"h{h}_gone_profitable" in gr.columns
    if has_gp:
        lines = [f"| Cohorte | Universo | Población | Desaparecen a {h}a (sanas / pérdidas) | Medibles | Éxito | Fracaso | Mediana crec. ventas {h}a |",
                 "|---|---:|---:|---:|---:|---:|---:|---:|"]
    else:
        lines = [f"| Cohorte | Universo | Ya crecen | Desaparecen a {h} años | Medibles | Éxito | Frenazo | Mediana crec. ventas {h}a |",
                 "|---|---:|---:|---:|---:|---:|---:|---:|"]
    y, fade = labels["primary"], labels["fade"]
    for t0 in cfg["cohorts"]["dates"]:
        u, g = df_all[df_all["t0"] == t0], gr[gr["t0"] == t0]
        alive = g.get(f"h{h}_alive")
        gone_m = (alive == False) if alive is not None else pd.Series(False, index=g.index)  # noqa: E712
        gone = int(gone_m.sum())
        if has_gp and gone:
            gp = g.loc[gone_m, f"h{h}_gone_profitable"]
            gone_s = f"{gone} ({int((gp == True).sum())} / {int((gp == False).sum())})"  # noqa: E712
        else:
            gone_s = str(gone)
        yy, ff = y[g.index], fade[g.index]
        med = g.get(f"h{h}_rev_cagr")
        lines.append(f"| {t0[:4]} | {len(u)} | {len(g)} | {gone_s} | {int(yy.notna().sum())} | "
                     f"{_f(yy.dropna().astype(bool).mean() if yy.notna().any() else None, 0, True)} | "
                     f"{_f(ff.dropna().astype(bool).mean() if ff.notna().any() else None, 0, True)} | "
                     f"{_f(med.median() if med is not None and med.notna().any() else None, 1, True)} |")
    return lines


def write_report(path, cfg, info, df_all, gr, labels, table, rho, steps, ew, sens, examples) -> None:
    coh = cfg["cohorts"]
    pop = cfg["population"]
    lab = cfg["outcomes"]["labels"]
    prim = cfg["outcomes"]["primary_label"]
    h = coh["primary_horizon_years"]
    lo_m = pop["min_market_cap_usd"] / 1e6
    hi_m = pop.get("max_market_cap_usd")
    size_txt = f"{lo_m:,.0f}–{hi_m / 1e6:,.0f} M$".replace(",", ".") if hi_m else f"≥ {lo_m:,.0f} M$".replace(",", ".")
    g_cfg = pop.get("growers")
    pop_txt = (f"empresas que ya crecen (≥ {_f(g_cfg['min'], 0, True)})" if g_cfg else "todo el universo filtrado")
    L: List[str] = []
    L.append(f"# Estudio histórico (`{cfg['study_id']} {cfg['version']}`)\n")
    L.append(f"Panel: `{info['companyfacts']}` del {info['companyfacts_date']} (empresas vivas y desaparecidas), "
             f"construido el {info['built']}. Universo: capitalización flotante {size_txt} "
             f"deflactados por el SPY. Población principal: {pop_txt}. Observaciones del universo: {len(df_all)}; "
             f"en población principal: {len(gr)} ({gr['cik'].nunique()} empresas distintas).\n")
    L.append(f"**Etiqueta principal (`{prim}`):** {lab[prim]['label']} (a {h} años). "
             f"**Fracaso:** {lab['fade']['label']}.\n")
    L.append("Cómo leer el AUC: probabilidad de que una empresa con la etiqueta de éxito tuviera la variable más "
             "alta que una sin ella (0,50 = no informa; 0,60 ya separa; por debajo de 0,50 funciona al revés). "
             "«A igual crecimiento» compara dentro de la misma cohorte y del mismo tercil de crecimiento actual. "
             f"Entrenamiento: cohortes {coh['train'][0][:4]}–{coh['train'][-1][:4]}; "
             f"prueba: {coh['test'][0][:4]}–{coh['test'][-1][:4]}.\n")
    L.append("## 1. Cohortes y tasas base\n")
    L += _cohort_table(df_all, gr, cfg, labels)
    L.append("")
    L.append("## 2. Variables ordenadas por lo que añaden a igual crecimiento\n")
    regs = list(coh["regimes"])
    L.append("| # | Variable | Grupo | Hip. | Cobertura | AUC | AUC igual crec. | Igual sector | Igual ROIC | Entren. | Prueba | Regímenes a favor | AUC fracaso | Tasa éxito Q1→Q5 |")
    L.append("|---:|---|---|:-:|---:|---:|---:|---:|---:|---:|---:|:-:|---:|---|")
    for i, r in enumerate(table.itertuples(index=False), 1):
        rates = " · ".join(_f(x, 0, True) for x in r.rate_by_quantile)
        L.append(f"| {i} | {r.label} (`{r.variable}`) | {r.group} | {r.hypothesis} | {_f(r.coverage, 0, True)} | "
                 f"{_f(r.auc)} | **{_f(r.auc_same_growth)}** | {_f(r.auc_same_sector)} | {_f(r.auc_same_roic)} | {_f(r.auc_train)} | {_f(r.auc_test)} | "
                 f"{r.regimes_same_side}/{r.regimes_measured} | {_f(r.auc_fade)} | {rates} |")
    L.append("\nAUC a igual crecimiento por régimen de mercado:\n")
    L.append("| Variable | " + " | ".join(regs) + " |")
    L.append("|---|" + "---:|" * len(regs))
    for r in table.head(25).itertuples(index=False):
        L.append(f"| `{r.variable}` | " + " | ".join(_f(table.loc[table['variable'] == r.variable, f'regime:{n}'].iloc[0]) for n in regs) + " |")
    L.append("\n## 3. Redundancia entre las mejores variables (correlación de rangos)\n")
    top = list(rho.index)
    L.append("| | " + " | ".join(f"`{v}`" for v in top) + " |")
    L.append("|---|" + "---:|" * len(top))
    for a in top:
        L.append(f"| `{a}` | " + " | ".join(_f(rho.loc[a, b]) for b in top) + " |")
    L.append("\n## 4. Modelos de varias variables (ajustados en entrenamiento, medidos en prueba)\n")
    L.append("**Selección hacia delante (regresión logística):**\n")
    L.append("| Paso | Añade | AUC entren. | AUC prueba | Coeficientes (percentil centrado) |")
    L.append("|---:|---|---:|---:|---|")
    for i, s in enumerate(steps, 1):
        co = ", ".join(f"{k} {v:+.2f}" for k, v in s["coefficients"].items())
        L.append(f"| {i} | `{s['added']}` | {_f(s['auc_train'])} | {_f(s['auc_test'])} | {co} |")
    L.append("\n**Nota de igual peso con las mejores variables no redundantes** (como las usaría un pilar de FAST):\n")
    L.append("| k | Variables | AUC entren. | AUC prueba |")
    L.append("|---:|---|---:|---:|")
    for i, e in enumerate(ew, 1):
        L.append(f"| {i} | {', '.join(e['variables'])} | {_f(e['auc_train'])} | {_f(e['auc_test'])} |")
    L.append("\n## 5. Sensibilidad: otras definiciones de éxito, otros horizontes y desaparecidas\n")
    L.append("AUC a igual crecimiento de las variables con cada definición:\n")
    keys = list(sens)
    L.append("| Variable | " + " | ".join(keys) + " |")
    L.append("|---|" + "---:|" * len(keys))
    for v in table["variable"]:
        L.append(f"| `{v}` | " + " | ".join(_f(sens[k].get(v)) for k in keys) + " |")
    L.append("\n## 6. Ejemplos (cohortes de prueba, nota de igual peso con todas las variables elegidas)\n")
    L += examples
    path.write_text("\n".join(L) + "\n", encoding="utf-8")


def _examples(gr: pd.DataFrame, y: pd.Series, score: np.ndarray, cfg: Dict[str, Any]) -> List[str]:
    h = cfg["cohorts"]["primary_horizon_years"]
    d = gr.assign(score_ew=score, is_comp=y)
    d = d[d["t0"].isin(cfg["cohorts"]["test"]) & d[f"h{h}_rev_cagr"].notna()] if f"h{h}_rev_cagr" in d else d.iloc[0:0]
    lines = []
    for title, part in (("Decil más alto de la nota", d[d["score_ew"] >= d.groupby("t0")["score_ew"].transform(lambda s: s.quantile(0.9))]),
                        ("Decil más bajo de la nota", d[d["score_ew"] <= d.groupby("t0")["score_ew"].transform(lambda s: s.quantile(0.1))])):
        rate = part["is_comp"].dropna().astype(bool).mean() if part["is_comp"].notna().any() else None
        lines.append(f"**{title}:** {len(part)} observaciones, éxito {_f(rate, 0, True)}, mediana del crecimiento "
                     f"de ventas a {h} años {_f(part[f'h{h}_rev_cagr'].median(), 1, True)}.\n")
        sample = part.sort_values("score_ew", ascending="bajo" in title).head(25)
        lines.append(f"| Cohorte | Empresa | Ventas 3a en t0 | ROIC t0 | Nota | Ventas {h}a después | ROIC final | ¿Éxito? |")
        lines.append("|---|---|---:|---:|---:|---:|---:|:-:|")
        for r in sample.itertuples(index=False):
            nm = (getattr(r, "ticker") or getattr(r, "name"))[:28]
            yy = getattr(r, "is_comp")
            lines.append(f"| {r.t0[:4]} | {nm} | {_f(r.rev_cagr_3y, 0, True)} | {_f(r.roic_latest, 0, True)} | {_f(r.score_ew)} | "
                         f"{_f(getattr(r, f'h{h}_rev_cagr'), 0, True)} | {_f(getattr(r, f'h{h}_roic_end'), 0, True)} | "
                         f"{'sí' if yy is True else ('no' if yy is False else '—')} |")
        lines.append("")
    return lines


def run(cfg: Dict[str, Any], panel: pd.DataFrame, out) -> Dict[str, Any]:
    from src.study.panel import _add_years

    info = json.loads((out / "panel_info.json").read_text(encoding="utf-8"))
    variables = [v for v in cfg["variables"]["items"] if v in panel.columns]
    lab = cfg["outcomes"]["labels"]
    h = cfg["cohorts"]["primary_horizon_years"]
    cohorts = cfg["cohorts"]
    train = [t for t in cohorts["train"] if _add_years(t, h) <= min(cohorts["test"])]
    if not train:
        raise ValueError("No training cohort has a published outcome before the first test date")
    cfg = {**cfg, "cohorts": {**cohorts, "train": train}}
    prim = cfg["outcomes"]["primary_label"]
    gr = add_percentiles(growers(panel, cfg), variables)
    y = label(gr, h, lab[prim])
    fade = label(gr, h, lab["fade"])
    table = variable_table(gr, cfg, y, fade)
    an = cfg["analysis"]
    good = table[table["train_coverage"] >= an["min_coverage"]]
    training = gr[gr["t0"].isin(train)]
    top = good.assign(strength=(good["auc_train"] - 0.5).abs()).sort_values(
        ["strength", "variable"], ascending=[False, True]
    )["variable"].head(15).tolist()
    rho = redundancy(training, top)
    candidates = sorted(good["variable"])
    steps = forward_selection(gr, y, candidates, cfg)
    ew = equal_weight_scores(gr, y, table, cfg, redundancy(training, candidates))
    # Sensitivity
    sens: Dict[str, Dict[str, Optional[float]]] = {}
    alts = {f"{k} {h}a": label(gr, h, spec) for k, spec in lab.items() if k not in ("fade",)}
    for alt_h in cfg["cohorts"]["horizons_years"]:
        if alt_h != h:
            alts[f"{prim} {alt_h}a"] = label(gr, alt_h, lab[prim])
    gone = y.copy()
    alive = gr.get(f"h{h}_alive")
    if alive is not None:
        gone[(alive == False).values] = False  # noqa: E712
    alts["desaparecidas = fracaso"] = gone
    for name, yy in alts.items():
        t = variable_table(gr, cfg, yy, fade)
        sens[name] = dict(zip(t["variable"], t["auc_same_growth"]))
    examples = _examples(gr, y, ew[-1]["score"] if ew else np.full(len(gr), np.nan), cfg)
    write_report(out / "report.md", cfg, info, panel, gr, {"primary": y, "fade": fade}, table, rho, steps, ew, sens, examples)
    if "portfolio_test" in cfg and "ret_1y" in panel:
        from src.study import returns

        extra = returns.section(cfg, panel, gr) + returns.gate_section(cfg, panel, add_percentiles)
        with open(out / "report.md", "a", encoding="utf-8") as f:
            f.write("\n".join(extra) + "\n")
    table.drop(columns=["rate_by_quantile"]).to_csv(out / "variables.csv", index=False)
    return {"table": table, "steps": steps, "equal_weight": ew, "growers": len(gr)}
