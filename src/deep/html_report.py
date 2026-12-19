"""Self-contained HTML reports for DEEP, built directly from the database and the active strategy's
DEEP profile in config/deep_strategies/<strategy>.json (no external JS/CSS and no business logic):

- data/deep/<FAST run>/<TICKER>.html: one-page summary on top, three pure-Python SVG charts
  (scenarios vs price, sensitivity, 5-year revenue projection), collapsible detail per configured
  question and cited evidence underneath, with light/dark mode and the non-advice disclaimer.
- data/deep/<FAST run>/index.html: all finished analyses of the same FAST run ranked by weighted
  implied return, with the colors of the strategy's questions, danger risk and links to each page.
"""
import html
import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.db import stored_path
from src.deep import fmt as F
from src.deep import report as R
from src.deep import write as W
from src.deep.config import load, strategy_profile
from src.screening.config.settings import settings

CSS = """
:root {
  --bg: #f8fafc; --surface: #ffffff; --surface-alt: #f1f5f9; --border: #e2e8f0;
  --text: #0f172a; --muted: #475569; --accent: #1d4ed8; --accent-soft: #dbeafe;
  --green: #15803d; --green-bg: #dcfce7; --amber: #b45309; --amber-bg: #fef3c7;
  --red: #b91c1c; --red-bg: #fee2e2; --grey: #64748b; --grey-bg: #e2e8f0;
  --bear: #dc2626; --base: #2563eb; --bull: #16a34a; --price: #0f172a;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --bg: #0b1120; --surface: #111827; --surface-alt: #1e293b; --border: #334155;
    --text: #f1f5f9; --muted: #94a3b8; --accent: #60a5fa; --accent-soft: #1e3a5f;
    --green: #4ade80; --green-bg: #14532d; --amber: #fbbf24; --amber-bg: #451a03;
    --red: #f87171; --red-bg: #450a0a; --grey: #94a3b8; --grey-bg: #334155;
    --bear: #f87171; --base: #60a5fa; --bull: #4ade80; --price: #f8fafc;
  }
}
:root[data-theme="dark"] {
  --bg: #0b1120; --surface: #111827; --surface-alt: #1e293b; --border: #334155;
  --text: #f1f5f9; --muted: #94a3b8; --accent: #60a5fa; --accent-soft: #1e3a5f;
  --green: #4ade80; --green-bg: #14532d; --amber: #fbbf24; --amber-bg: #451a03;
  --red: #f87171; --red-bg: #450a0a; --grey: #94a3b8; --grey-bg: #334155;
  --bear: #f87171; --base: #60a5fa; --bull: #4ade80; --price: #f8fafc;
}
* { box-sizing: border-box; }
body {
  margin: 0; padding: 24px 16px 48px; background: var(--bg); color: var(--text);
  font: 15px/1.6 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
}
.wrap { max-width: 1040px; margin: 0 auto; }
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
.topbar { display: flex; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 16px; font-size: 13px; color: var(--muted); }
.btn {
  background: var(--surface); color: var(--text); border: 1px solid var(--border);
  border-radius: 6px; padding: 5px 10px; font-size: 13px; cursor: pointer;
}
.card {
  background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
  padding: 20px 24px; margin-bottom: 18px;
}
h1 { margin: 0 0 6px; font-size: 26px; line-height: 1.25; }
h2 { margin: 24px 0 12px; font-size: 18px; }
.meta { color: var(--muted); font-size: 13px; display: flex; flex-wrap: wrap; gap: 8px 16px; margin-bottom: 14px; }
.thesis-box {
  background: var(--accent-soft); border-left: 4px solid var(--accent);
  padding: 12px 16px; border-radius: 8px; margin: 12px 0; font-weight: 500;
}
.badges { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 10px 0 14px; }
.pill {
  display: inline-flex; align-items: center; gap: 6px; padding: 3px 10px;
  border-radius: 999px; font-size: 13px; font-weight: 600;
}
.pill-green { background: var(--green-bg); color: var(--green); }
.pill-amber { background: var(--amber-bg); color: var(--amber); }
.pill-red { background: var(--red-bg); color: var(--red); }
.pill-none { background: var(--grey-bg); color: var(--grey); }
.intro { font-size: 15.5px; margin: 14px 0 0; }
.q-list { display: grid; gap: 10px; margin-top: 16px; }
.q-item {
  background: var(--surface-alt); border: 1px solid var(--border); border-radius: 10px;
  padding: 12px 16px; border-left: 4px solid var(--grey);
}
.q-item.c-green { border-left-color: var(--green); }
.q-item.c-amber { border-left-color: var(--amber); }
.q-item.c-red { border-left-color: var(--red); }
.q-head { display: flex; align-items: center; gap: 8px; font-weight: 700; margin-bottom: 4px; }
.q-num { font-size: 12px; padding: 1px 7px; border-radius: 999px; font-weight: 700; }
.cite { font-size: 12px; color: var(--muted); white-space: nowrap; }
table { width: 100%; border-collapse: collapse; font-size: 13.5px; margin: 10px 0; }
th, td { padding: 8px 10px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: top; }
th { background: var(--surface-alt); font-weight: 600; font-size: 12.5px; color: var(--muted); }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
.table-wrap { overflow-x: auto; }
.charts { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 16px; margin-top: 14px; }
.chart-box { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; }
.chart-title { font-weight: 700; font-size: 14px; margin: 0 0 8px; }
.chart-sub { font-size: 12px; color: var(--muted); margin: -4px 0 8px; }
svg.chart { width: 100%; height: auto; display: block; }
svg text { fill: var(--text); font-family: inherit; }
svg text.muted { fill: var(--muted); }
details.q-detail {
  background: var(--surface); border: 1px solid var(--border); border-radius: 10px;
  margin-bottom: 10px; overflow: hidden;
}
details.q-detail > summary {
  padding: 12px 16px; cursor: pointer; font-weight: 600; list-style: none;
  display: flex; align-items: center; gap: 10px;
}
details.q-detail > summary::-webkit-details-marker { display: none; }
details.q-detail > summary::after { content: "▸"; margin-left: auto; color: var(--muted); }
details.q-detail[open] > summary::after { content: "▾"; }
details.q-detail[open] > summary { border-bottom: 1px solid var(--border); background: var(--surface-alt); }
.detail-body { padding: 14px 18px; font-size: 14px; }
.detail-body ul { margin: 6px 0 10px 18px; padding: 0; }
.detail-body li { margin-bottom: 4px; }
.warn { background: var(--amber-bg); color: var(--amber); padding: 10px 14px; border-radius: 8px; margin: 10px 0; font-weight: 600; }
.dots { display: inline-flex; gap: 4px; flex-wrap: wrap; }
.dot {
  display: inline-flex; align-items: center; justify-content: center;
  width: 22px; height: 22px; border-radius: 6px; font-size: 11px; font-weight: 700;
}
.disclaimer { font-size: 12.5px; color: var(--muted); margin-top: 24px; padding-top: 14px; border-top: 1px solid var(--border); font-style: italic; }
code { background: var(--surface-alt); padding: 1px 5px; border-radius: 4px; font-size: 12.5px; }
"""

THEME_SCRIPT = """
<script>
(function(){
  var s = localStorage.getItem("federales-theme");
  if (s) document.documentElement.dataset.theme = s;
  window.toggleTheme = function(){
    var dark = document.documentElement.dataset.theme === "dark" ||
      (!document.documentElement.dataset.theme && matchMedia("(prefers-color-scheme: dark)").matches);
    var next = dark ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    localStorage.setItem("federales-theme", next);
  };
})();
</script>
"""

_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)]+)\)")
_BOLD = re.compile(r"\*\*([^*]+)\*\*")
_CODE = re.compile(r"`([^`]+)`")


def _esc(x: Any) -> str:
    return html.escape("" if x is None else str(x), quote=True)


def _inline(text: str) -> str:
    """Safe HTML from stored text with inline SEC links, bold and code spans."""
    parts: List[str] = []
    pos = 0
    for m in _LINK.finditer(text):
        parts.append(_esc(text[pos:m.start()]))
        label, url = _esc(m.group(1)), _esc(m.group(2))
        parts.append(f'<a class="cite" href="{url}" target="_blank" rel="noopener">{label}</a>')
        pos = m.end()
    parts.append(_esc(text[pos:]))
    out = "".join(parts)
    out = _BOLD.sub(r"<strong>\1</strong>", out)
    out = _CODE.sub(r"<code>\1</code>", out)
    return out


def _pill_class(color: Optional[str]) -> str:
    return f"pill-{color}" if color in ("green", "amber", "red") else "pill-none"


def _risk_color(level: str) -> str:
    return {"bajo": "green", "moderado": "amber", "alto": "red"}.get(level, "none")


# ---------------------------------------------------------------------------
# Pure-Python SVG charts (no external JS)
# ---------------------------------------------------------------------------

def svg_scenarios(d: Dict[str, Any]) -> str:
    """Horizontal range bars (low-mid-high) per scenario against the current price."""
    num = d["res"].get("numbers") or {}
    prof = d.get("profile") or {}
    price = d["a"]["price"]
    if not (price and d["scen"]):
        return ""
    rows: List[Tuple[str, float, float, float, str]] = []
    for k, col in (("bear", "var(--bear)"), ("base", "var(--base)"), ("bull", "var(--bull)")):
        s = d["scen"].get(k)
        if s:
            rows.append((R.SCEN[k], s["value_low"], s["value_mid"], s["value_high"], col))
    comp = num.get("comparison") or {}
    if comp.get("weighted_value"):
        w = comp["weighted_value"]
        rows.append(("Ponderado", w, w, w, "var(--accent)"))
    if (prof.get("scenarios") or {}).get("show_no_growth_bar", True):
        ngv = d["sig"].get("no_growth_value_per_share")
        if ngv and ngv["value"] is not None:
            v = ngv["value"]
            rows.append(("Sin crec.", v, v, v, "var(--amber)"))
    if not rows:
        return ""
    lo = min([price] + [r[1] for r in rows]) * 0.85
    hi = max([price] + [r[3] for r in rows]) * 1.12
    lo = min(lo, 0.0) if lo < 0 else max(0.0, lo)
    span = max(hi - lo, 1.0)
    W_SVG, H_ROW, PAD_L, PAD_R, TOP = 480, 38, 86, 78, 28
    H_SVG = TOP + H_ROW * len(rows) + 22
    x = lambda v: PAD_L + (v - lo) / span * (W_SVG - PAD_L - PAD_R)
    px = x(price)
    parts = [f'<svg class="chart" viewBox="0 0 {W_SVG} {H_SVG}" role="img" aria-label="Escenarios frente al precio">']
    for i, (label, v_lo, v_mid, v_hi, col) in enumerate(rows):
        y = TOP + i * H_ROW + 14
        parts.append(f'<text x="{PAD_L - 8}" y="{y + 4}" text-anchor="end" font-size="12" font-weight="600">{_esc(label)}</text>')
        if v_hi > v_lo:
            x1, x2 = x(v_lo), x(v_hi)
            parts.append(f'<line x1="{x1:.1f}" y1="{y}" x2="{x2:.1f}" y2="{y}" stroke="{col}" stroke-width="8" stroke-linecap="round" opacity="0.35"/>')
        xm = x(v_mid)
        parts.append(f'<circle cx="{xm:.1f}" cy="{y}" r="5.5" fill="{col}"/>')
        diff = F.pct(v_mid / price - 1, 0, True)
        parts.append(f'<text x="{max(x(v_hi), xm) + 8:.1f}" y="{y + 4}" font-size="11.5" font-weight="600">{_esc(F.price(v_mid, 0))} ({_esc(diff)})</text>')
    parts.append(f'<line x1="{px:.1f}" y1="16" x2="{px:.1f}" y2="{H_SVG - 14}" stroke="var(--price)" stroke-width="1.5" stroke-dasharray="4 3"/>')
    parts.append(f'<text x="{px:.1f}" y="12" text-anchor="middle" font-size="11" font-weight="700">Precio {_esc(F.price(price, 2))}</text>')
    parts.append("</svg>")
    return "".join(parts)


def svg_sensitivity(d: Dict[str, Any]) -> str:
    """Tornado bar chart of the base-case sensitivity."""
    sens = (d["res"].get("numbers") or {}).get("sensitivity") or []
    if not sens:
        return ""
    drivers = set(load()["valuation"]["sensitivity_drivers"])
    mid = sens[0]["mid"]
    vals = [mid] + [v for s in sens for v in (s["down"], s["up"])]
    lo, hi = min(vals) * 0.92, max(vals) * 1.08
    span = max(hi - lo, 1.0)
    W_SVG, H_ROW, PAD_L, PAD_R, TOP = 480, 38, 132, 68, 28
    H_SVG = TOP + H_ROW * len(sens) + 18
    x = lambda v: PAD_L + (v - lo) / span * (W_SVG - PAD_L - PAD_R)
    xm = x(mid)
    parts = [f'<svg class="chart" viewBox="0 0 {W_SVG} {H_SVG}" role="img" aria-label="Sensibilidad del escenario normal">']
    for i, s in enumerate(sens):
        y = TOP + i * H_ROW + 14
        is_drv = s["variable"] in drivers
        label = R.VAR.get(s["variable"], s["variable"])
        parts.append(f'<text x="{PAD_L - 8}" y="{y + 4}" text-anchor="end" font-size="11.5" '
                     f'font-weight="{"700" if is_drv else "400"}" class="{"" if is_drv else "muted"}">{_esc(label)}</text>')
        x_lo, x_hi = x(min(s["down"], s["up"])), x(max(s["down"], s["up"]))
        col = "var(--base)" if is_drv else "var(--grey)"
        parts.append(f'<rect x="{x_lo:.1f}" y="{y - 7}" width="{max(xm - x_lo, 1):.1f}" height="14" rx="3" fill="{col}" opacity="0.45"/>')
        parts.append(f'<rect x="{xm:.1f}" y="{y - 7}" width="{max(x_hi - xm, 1):.1f}" height="14" rx="3" fill="{col}" opacity="0.85"/>')
        parts.append(f'<text x="{x_hi + 6:.1f}" y="{y + 4}" font-size="11.5" font-weight="600">±{_esc(F.pct(s["effect"], 0))}</text>')
    parts.append(f'<line x1="{xm:.1f}" y1="16" x2="{xm:.1f}" y2="{H_SVG - 10}" stroke="var(--price)" stroke-width="1.5" stroke-dasharray="3 3"/>')
    parts.append(f'<text x="{xm:.1f}" y="12" text-anchor="middle" font-size="11" font-weight="700">Normal {_esc(F.price(mid, 0))}</text>')
    parts.append("</svg>")
    return "".join(parts)


def svg_revenue_projection(d: Dict[str, Any]) -> str:
    """5-year revenue trajectory (M$) for bear, base and bull from current TTM revenue."""
    nb = (d["res"].get("numbers") or {}).get("base") or {}
    rev0 = nb.get("revenue")
    proj = d["proj"]
    if not (rev0 and any(proj.get(k) for k in ("bear", "base", "bull"))):
        return ""
    series: Dict[str, List[float]] = {}
    years: List[str] = ["Hoy"]
    for k in ("bear", "base", "bull"):
        rs = (proj.get(k) or [])[:5]
        if rs:
            series[k] = [rev0 / 1e6] + [r["revenue"] / 1e6 for r in rs]
            if len(years) == 1:
                years += [R._month(r["period_end"]) for r in rs]
    all_y = [v for pts in series.values() for v in pts]
    ymin, ymax = min(all_y) * 0.88, max(all_y) * 1.1
    span = max(ymax - ymin, 1.0)
    W_SVG, H_SVG, PAD_L, PAD_R, TOP, BOT = 480, 195, 58, 92, 18, 28
    n_x = max(len(years) - 1, 1)
    gx = lambda idx: PAD_L + idx / n_x * (W_SVG - PAD_L - PAD_R)
    gy = lambda v: TOP + (ymax - v) / span * (H_SVG - TOP - BOT)
    parts = [f'<svg class="chart" viewBox="0 0 {W_SVG} {H_SVG}" role="img" aria-label="Proyección de ingresos 5 años">']
    for frac in (0.0, 0.5, 1.0):
        val = ymin + frac * span
        y = gy(val)
        parts.append(f'<line x1="{PAD_L}" y1="{y:.1f}" x2="{W_SVG - PAD_R}" y2="{y:.1f}" stroke="var(--border)" stroke-width="1"/>')
        parts.append(f'<text x="{PAD_L - 6}" y="{y + 4:.1f}" text-anchor="end" font-size="10.5" class="muted">{_esc(F.num(val, 0))}</text>')
    for idx, yr in enumerate(years):
        parts.append(f'<text x="{gx(idx):.1f}" y="{H_SVG - 8}" text-anchor="middle" font-size="10.5" class="muted">{_esc(yr)}</text>')
    colors = {"bear": "var(--bear)", "base": "var(--base)", "bull": "var(--bull)"}
    for k, pts in series.items():
        col = colors[k]
        poly = " ".join(f"{gx(i):.1f},{gy(v):.1f}" for i, v in enumerate(pts))
        parts.append(f'<polyline fill="none" stroke="{col}" stroke-width="2.5" points="{poly}"/>')
        for i, v in enumerate(pts):
            parts.append(f'<circle cx="{gx(i):.1f}" cy="{gy(v):.1f}" r="3" fill="{col}"/>')
        y_end = gy(pts[-1])
        parts.append(f'<text x="{gx(len(pts) - 1) + 7:.1f}" y="{y_end + 4:.1f}" font-size="11" font-weight="600" fill="{col}">'
                     f'{_esc(R.SCEN[k])}: {_esc(F.num(pts[-1], 0))} M$</text>')
    parts.append("</svg>")
    return "".join(parts)


# ---------------------------------------------------------------------------
# Structured HTML sections built from DB data
# ---------------------------------------------------------------------------

def _scenario_table_html(
    d: Dict[str, Any],
    *,
    include_price_row: bool = True,
    include_footnotes: bool = True,
) -> str:
    num = d["res"].get("numbers") or {}
    sc, proj, price = num.get("scenarios") or {}, d["proj"], d["a"]["price"]
    if not sc:
        return ""
    rows0 = proj.get("base") or []
    span = f"{R._month(rows0[0]['period_end'])} a {R._month(rows0[4]['period_end'])}" if len(rows0) >= 5 else "años 1-5"
    trs = []
    footnotes: List[str] = []
    by = num.get("reverse_by_rate") or {}
    if include_price_row and "price" in sc:
        gs = " / ".join(R._pct(g) for g in by.values())
        rates = "/".join(F.num(float(r) * 100, 0) for r in by)
        trs.append(f"<tr><td><em>{_esc(R.SCEN['price'])}</em></td><td class='num'>—</td>"
                   f"<td class='num' title='Tasa de descuento: {_esc(rates)} %'><span class='hm-scenario-tip'>{_esc(gs)}</span></td><td class='num'>—</td>"
                   f"<td class='num'>{_esc(F.pct(sc['price']['fcf_margin']))}</td>"
                   f"<td class='num'><strong>{_esc(F.price(price, 0))}</strong></td>"
                   f"<td class='num'>—</td><td class='num'>—</td><td class='num'>—</td>"
                   f"<td class='num'>{_esc(R._pct(num['policy']['discount_rate']))}</td></tr>")
        footnotes.append(f"<em>Lo que exige el precio</em> muestra el crecimiento anual implícito a tasas de descuento del {_esc(rates)} %.")
    from src import i18n
    is_en = i18n.active_lang() == "en"
    scen_names = {"bear": "Bear", "base": "Normal", "bull": "Bull"} if is_en else R.SCEN
    for k in ("bear", "base", "bull"):
        if k not in sc:
            continue
        x = sc[k]
        # A sheet not valuable by this method keeps its ranges only as a diagnostic (no scenario rows, no ceiling).
        s = d["scen"].get(k) or {"value_low": x["range"]["low"], "value_mid": x["range"]["mid"], "value_high": x["range"]["high"]}
        sn = scen_names.get(k, R.SCEN[k])
        r = proj.get(k) or []
        rev5 = F.usd(r[4]["revenue"]) if len(r) >= 5 else "?"
        eps1 = F.price(r[0]["eps"], 2) if r and r[0]["eps"] is not None else "—"
        pe = f"{F.num(x['pe_today'], 1)} / {F.num(x['pe_justified'], 1)}" if x.get("pe_today") else "—"
        if is_en:
            val_rng = f"${F.num(s['value_low'], 0)} – <strong>${F.num(s['value_mid'], 0)}</strong> – ${F.num(s['value_high'], 0)}"
        else:
            val_rng = f"{F.num(s['value_low'], 0)} – <strong>{F.num(s['value_mid'], 0)}</strong> – {F.num(s['value_high'], 0)} $"
        g_main = _esc(F.pct(x["revenue_growth"]))
        tip_parts: List[str] = []
        if x.get("half_life_years") is not None:
            tip_parts.append(i18n.choose(
                f"Año 1: {F.pct(x['year1_growth'])}, convergencia en {F.num(x['half_life_years'], 1)} años",
                f"Year 1: {F.pct(x['year1_growth'])}, fade half-life {F.num(x['half_life_years'], 1)} yrs",
            ))
        pol_tg = (num.get("policy") or {}).get("terminal_growth")
        if x.get("terminal_growth") is not None and pol_tg is not None and abs(x["terminal_growth"] - pol_tg) > 1e-6:
            tip_parts.append(i18n.choose(
                f"crecimiento terminal {F.pct(x['terminal_growth'])}",
                f"terminal growth {F.pct(x['terminal_growth'])}",
            ))
        if tip_parts:
            tip_txt = "; ".join(tip_parts)
            g_cell = f"<span class='hm-scenario-tip' title='{_esc(tip_txt)}'>{g_main}</span>"
            footnotes.append(f"<strong>{_esc(sn)}:</strong> {_esc(tip_txt)}.")
        else:
            g_cell = g_main
        trs.append(f"<tr><td><strong>{_esc(sn)}</strong></td>"
                   f"<td class='num'>{_esc(F.pct(x['probability'], 0))}</td>"
                   f"<td class='num'>{g_cell}</td>"
                   f"<td class='num'>{_esc(rev5)}</td>"
                   f"<td class='num'>{_esc(F.pct(x['fcf_margin']))}</td>"
                   f"<td class='num'>{val_rng}</td>"
                   f"<td class='num'>{_esc(F.pct(s['value_mid'] / price - 1, 0, True))}</td>"
                   f"<td class='num'>{_esc(eps1)}</td><td class='num'>{_esc(pe)}</td>"
                   f"<td class='num'><strong>{_esc(R._pct(x.get('implied_return')))}</strong></td></tr>")
    foot_html = f"<div class='hm-scenario-footnote'>{' · '.join(footnotes)}</div>" if (include_footnotes and footnotes) else ""
    if is_en:
        span_en = span.replace("A", "Y")
        hdr = (
            f"<th>Scenario</th><th class='num'>Prob.</th><th class='num'>Growth ({_esc(span_en)})</th>"
            "<th class='num'>Y5 Revenue</th><th class='num'>Y5 Margin</th><th class='num'>Value (rate ±1%)</th>"
            "<th class='num'>Vs price</th><th class='num'>Y1 EPS</th><th class='num'>P/E now / val.</th>"
            "<th class='num'>Implied return</th>"
        )
    else:
        hdr = (
            f"<th>Escenario</th><th class='num'>Prob.</th><th class='num'>Crec. ({_esc(span)})</th>"
            "<th class='num'>Ingresos A5</th><th class='num'>Margen A5</th><th class='num'>Valor (tasa ±1 %)</th>"
            "<th class='num'>Vs precio</th><th class='num'>BPA A1</th><th class='num'>PER hoy / val.</th>"
            "<th class='num'>Rent. implícita</th>"
        )
    return (f"<div class='table-wrap'><table class='hm-scenario-table'><thead><tr>{hdr}"
            "</tr></thead><tbody>" + "".join(trs) + "</tbody></table></div>" + foot_html)


def _lines_to_html(lines: List[str]) -> str:
    """Turn the structured detail blocks (paragraphs, bullet lists, tables) of one question into HTML."""
    out: List[str] = []
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if not line:
            i += 1
            continue
        if line.startswith("|") and i + 1 < len(lines) and lines[i + 1].strip().startswith("|---"):
            hdr = [c.strip() for c in line.strip("|").split("|")]
            i += 2
            rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append([c.strip() for c in lines[i].strip("|").split("|")])
                i += 1
            ths = "".join(f"<th>{_inline(c)}</th>" for c in hdr)
            trs = "".join("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in r) + "</tr>" for r in rows)
            out.append(f"<div class='table-wrap'><table><thead><tr>{ths}</tr></thead><tbody>{trs}</tbody></table></div>")
        elif line.startswith("- "):
            items = []
            while i < len(lines) and lines[i].strip().startswith("- "):
                items.append(f"<li>{_inline(lines[i].strip()[2:])}</li>")
                i += 1
            out.append("<ul>" + "".join(items) + "</ul>")
        else:
            out.append(f"<p>{_inline(line)}</p>")
            i += 1
    return "".join(out)


def _evidence_items_html(conn: sqlite3.Connection, d: Dict[str, Any]) -> str:
    the, anti = d["the"], d["anti"]
    narr = " ".join(r["template"] or "" for r in d["narrative"].values())
    cited = ({e for blob in (the, anti) for e in R._all_ev(blob)}
             | {m.group(1) for m in W.MARKER.finditer(narr) if m.group(1)[0] in "FD" and "." not in m.group(1)})
    items = []
    for e in sorted(cited, key=lambda x: (x[0], int(x[1:]) if x[1:].isdigit() else 0)):
        if e[0] in "FD" and e[1:].isdigit():
            f = R.cited_row(conn, d["a"], e)
            if f:
                what = f["statement"] if e[0] == "F" else f"{f['kind']}: {R._fields(f)}"
                items.append(f"<li><strong>{_esc(e)}</strong> <a href='{_esc(f['url'])}' target='_blank' rel='noopener'>"
                             f"{_esc(f['form'])} {_esc(f['section'])}, {_esc(f['filed_at'])}</a>: {_esc(what)} — «{_esc(f['quote'])}»</li>")
        elif e.startswith("S:") and e[2:] in d["sig"]:
            s = d["sig"][e[2:]]
            items.append(f"<li><strong>{_esc(e)}</strong> = {_esc(F.signal_value(s['name'], s['value']))} — {_esc(s['detail'])}</li>")
    from src import i18n

    empty_msg = "<p>No citations recorded.</p>" if i18n.active_lang() == "en" else "<p>Sin citas registradas.</p>"
    return "<ul>" + "".join(items) + "</ul>" if items else empty_msg


def _page(title: str, body: str, nav_left: str = "") -> str:
    return (f"<!DOCTYPE html><html lang='es'><head><meta charset='utf-8'>"
            f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{_esc(title)}</title><style>{CSS}</style>{THEME_SCRIPT}</head>"
            f"<body><div class='wrap'><div class='topbar'><div>{nav_left}</div>"
            f"<button class='btn' type='button' onclick='toggleTheme()'>Cambiar tema</button></div>"
            f"{body}<p class='disclaimer'>{_esc(R.DISCLAIMER.strip('*'))}</p></div></body></html>\n")


def _alert_color(level: Optional[int]) -> str:
    if level is None:
        return "none"
    return "green" if level == 0 else "amber" if level in (1, 2) else "red"


def _state_color(state: Optional[str]) -> str:
    from src.contracts import normalize_thesis_state

    return {"strengthened": "green", "intact": "green", "weakened": "amber", "broken": "red"}.get(
        normalize_thesis_state(state, default="") or "", "none"
    )


def _tracking_html(d: Dict[str, Any]) -> str:
    from src.labels import thesis_state_label

    rev = d.get("review")
    if not rev:
        return "<section class='card'><h2 style='margin-top:0'>Seguimiento</h2><p style='color:var(--muted)'>Sin revisiones todavía (<code>honey_money deep check</code>).</p></section>"
    pd = json.loads(rev["path_detail"]) if rev["path_detail"] else {}
    state_pill = f"<span class='pill pill-{_state_color(rev['thesis_state'])}'>{_esc(thesis_state_label(rev['thesis_state']))}</span>"
    alert_pill = (f"<span class='pill pill-{_alert_color(rev['alert_level'])}'>Nivel {rev['alert_level']} · "
                  f"{_esc(rev['alert_label'])} (causa: {_esc(rev['alert_cause'])})</span>")
    ret_txt = F.pct(rev["implied_return"]) if rev["implied_return"] is not None else "sin dato"
    note_p = f"<p>{_inline(rev['text'])}</p>" if rev["text"] else ""
    return (
        "<section class='card'><h2 style='margin-top:0'>Seguimiento</h2>"
        f"<div class='meta'><span>Última revisión: {_esc(rev['cutoff'])}</span>"
        f"<span>Precio {_esc(F.price(rev['price']))} (a {_esc(rev['price_as_of'] or rev['cutoff'])})</span>"
        f"<span>Rent. implícita recalculada: <strong>{_esc(ret_txt)}</strong></span></div>"
        f"<div class='badges'>{state_pill}{alert_pill}</div>"
        f"<p><strong>Camino frente a escenarios:</strong> {_esc(pd.get('note', 'sin dato'))}.</p>"
        f"{note_p}</section>"
    )


def company_html(conn: sqlite3.Connection, d: Dict[str, Any], fast, text: Dict[str, str]) -> str:
    a, sel, prof = d["a"], d["sel"], d["profile"]
    qs = prof["questions"]
    framing = prof.get("framing") or {}
    ans = R.answers(d, fast, prof)
    num = d["res"].get("numbers") or {}
    w_ret = num.get("weighted_return")
    pol = num.get("policy") or {}
    rate = float(pol.get("discount_rate") or prof["scenarios"]["discount_rate"])
    w_col = R.return_color(w_ret, rate)
    mos = num.get("margin_of_safety") or {}
    n_tests = len((prof.get("checklist") or {}).get("tests") or {})
    pos, total = d["rank"]

    warns = "".join(f"<div class='warn'>{_esc(w.lstrip('> '))}</div>" for w in R._invalid(d))
    rank_pill = f"<span class='pill pill-none'>Puesto {pos}.º de {total}</span>" if pos else ""
    w_pill = (f"<span class='pill {_pill_class(w_col)}'>Rent. implícita ponderada: {_esc(F.pct(w_ret))}</span>"
              if w_ret is not None else "")
    mos_pill = ""
    if "margin_of_safety" in (prof.get("primary_metrics") or []) and mos.get("weighted") is not None:
        ngv_m = f" · vs sin crec.: {_esc(F.pct(mos['no_growth'], 0, True))}" if mos.get("no_growth") is not None else ""
        mos_pill = f"<span class='pill {_pill_class(w_col)}'>Margen de seguridad: {_esc(F.pct(mos['weighted'], 0, True))}{ngv_m}</span>"
    asym_pill = ""
    comp = num.get("comparison") or {}
    if "asymmetry" in (prof.get("primary_metrics") or []) and comp.get("asymmetry") is not None:
        av = float(comp["asymmetry"])
        a_col = "green" if av >= 0.30 else "amber" if av >= 0.0 else "red"
        b_txt = f" · bajista: {_esc(F.pct(comp.get('bear_change'), 0, True))}" if comp.get("bear_change") is not None else ""
        asym_pill = f"<span class='pill pill-{a_col}'>Asimetría: {_esc(F.pct(av, 0, True))}{b_txt}</span>"
    risk_lbl = framing.get("danger_short_label", "Riesgo principal")
    risk_txt = R._risk_detail(d, prof).replace(" señales rojas de ", " rojas de ")
    risk_pill = f"<span class='pill pill-{_risk_color(d['risk_level'])}'>{_esc(risk_lbl)}: {_esc(d['risk_level'])} ({_esc(risk_txt)})</span>"
    st = d.get("strengths") or []
    st_pill = ""
    if st:
        n_met = sum(1 for x in st if x["met"])
        st_col = "green" if n_met >= 3 else "amber" if n_met >= 2 else "red"
        st_pill = f"<span class='pill pill-{st_col}'>Fortalezas: {n_met}/{len(st)}</span>"

    intro_txt = R._intro_of(d, text) or (ans[0][1] if ans else "")
    q_cards = []
    for i, (q, (color, short, _)) in enumerate(zip(qs, ans), start=1):
        colored = q.get("colored", True)
        c_cls = f"c-{color}" if (colored and color in ("green", "amber", "red")) else ""
        pill_col = color if colored else None
        q_body = intro_txt if i == 1 else text.get(f"q{i}", short)
        q_cards.append(
            f"<div class='q-item {c_cls}'><div class='q-head'>"
            f"<span class='q-num {_pill_class(pill_col)}'>{i}</span>"
            f"<span>{_esc(q['title'])}</span></div>"
            f"<div>{_inline(q_body)}</div></div>"
        )

    charts_parts = []
    for title, sub, svg in (
        ("Escenarios frente al precio", "Rango por tasa ±1 punto y valor medio", svg_scenarios(d)),
        ("Sensibilidad del escenario normal", "Negrita: crecimiento y margen (variables propias)", svg_sensitivity(d)),
        ("Proyección de ingresos (años 1–5)", "Evolución en M$ según escenario", svg_revenue_projection(d)),
    ):
        if svg:
            charts_parts.append(f"<div class='chart-box'><div class='chart-title'>{_esc(title)}</div>"
                                f"<div class='chart-sub'>{_esc(sub)}</div>{svg}</div>")
    charts_html = f"<div class='charts'>{''.join(charts_parts)}</div>" if charts_parts else ""

    details = []
    for i, (q, (color, short, lines)) in enumerate(zip(qs, ans), start=1):
        full_lines = list(lines) + R.extra_detail_lines(q, d, include_scenario_table=False)
        pill = f"<span class='q-num {_pill_class(color if q.get('colored', True) else None)}'>{i}</span>"
        q_txt = (f"<p>{_inline(intro_txt)}</p>" if i == 1 and intro_txt
                 else f"<p>{_inline(text[f'q{i}'])}</p>" if i >= 2 and text.get(f"q{i}") else "")
        body_q = (f"{q_txt}<p><strong>Datos (Python):</strong> {_inline(short)}</p>"
                  + _lines_to_html(full_lines))
        details.append(f"<details class='q-detail'><summary>{pill}<span>{_esc(q['title'])}</span></summary>"
                       f"<div class='detail-body'>{body_q}</div></details>")

    offs = d["res"].get("one_offs") or {}
    if offs.get("items"):
        off_lines = [f"- {it['concept']}: {F.usd(it['amount'], 0, True)} al margen ({it['months']} meses a {it['end']}, "
                     f"[{it['form']}]({it['url']})) — «{it['quote']}»" for it in offs["items"]]
        details.append(f"<details class='q-detail'><summary><span>Extraordinarios quitados del margen de partida</span></summary>"
                       f"<div class='detail-body'>{_lines_to_html(off_lines)}</div></details>")
    details.append(f"<details class='q-detail'><summary><span>Evidencia citada</span></summary>"
                   f"<div class='detail-body'>{_evidence_items_html(conn, d)}</div></details>")

    body = (
        f"<section class='card'>"
        f"<h1>{_esc(a['ticker'])} — {_esc(a['name'])}</h1>"
        f"<div class='meta'>"
        f"<span>Corte {_esc(a['cutoff'])}</span>"
        f"<span>{_esc(fast.strategy_id)} {_esc(fast.strategy_version)}</span>"
        f"<span>{_esc(R.fast_rank_caption(sel))}</span>"
        f"<span>Precio en el corte <strong>{_esc(F.price(a['price']))}</strong></span>"
        f"<span>Análisis #{a['id']} · config {_esc(a['deep_config_version'])}</span>"
        f"</div>"
        f"{warns}"
        f"<div class='thesis-box'><strong>Tesis:</strong> {_inline(R._headline_of(d, text))}</div>"
        f"<div class='badges'>{risk_pill}{st_pill}{w_pill}{mos_pill}{asym_pill}{rank_pill}</div>"
        f"<div class='q-list'>{''.join(q_cards)}</div>"
        f"</section>"
        f"<section class='card'><h2 style='margin-top:0'>Escenarios</h2>"
        f"{_scenario_table_html(d)}{charts_html}</section>"
        f"{_tracking_html(d)}"
        f"<h2>Detalle por pregunta</h2>"
        f"{''.join(details)}"
    )
    nav = f"<a href='index.html'>← Índice del corte ({_esc(fast.run_dir.name)})</a> · <a href='{_esc(a['ticker'])}.md'>Markdown</a>"
    return _page(f"{a['ticker']} — DEEP ({a['cutoff']})", body, nav_left=nav)


def index_html(conn: sqlite3.Connection, fast, profile: Optional[Dict[str, Any]] = None) -> str:
    """Cutoff index page with all latest finished analyses of the FAST run, ordered by weighted return."""
    run_row = conn.execute("SELECT id FROM fast_run WHERE run_dir=?", (stored_path(fast.run_dir),)).fetchone()
    if not run_row:
        return _page(f"DEEP — {fast.run_dir.name}", "<section class='card'><h1>Sin análisis</h1></section>")
    rows = conn.execute("SELECT id, cik FROM analysis WHERE fast_run_id=? AND stage='done' ORDER BY id",
                        (run_row["id"],)).fetchall()
    latest: Dict[str, int] = {}
    for r in rows:
        latest[r["cik"]] = r["id"]
    prof = profile or strategy_profile(fast.strategy_id)
    qs = prof["questions"]
    framing = prof.get("framing") or {}
    rate_default = float(prof["scenarios"]["discount_rate"])
    entries = []
    for aid in latest.values():
        d = R._load(conn, aid, profile=prof)
        ans = R.answers(d, fast, prof)
        text = {k: (r["text"] or "") for k, r in d["narrative"].items()}
        num = d["res"].get("numbers") or {}
        w_ret = num.get("weighted_return")
        comp = num.get("comparison") or {}
        entries.append((w_ret if w_ret is not None else -999.0, d, ans, text, w_ret, comp))
    entries.sort(key=lambda e: -e[0])

    show_mos = "margin_of_safety" in (prof.get("primary_metrics") or [])
    show_asym = "asymmetry" in (prof.get("primary_metrics") or [])
    folder = settings.DATA_DIR / "deep" / fast.run_dir.name
    trs = []
    pos = 0
    for _, d, ans, text, w_ret, comp in entries:
        a = d["a"]
        if w_ret is not None:
            pos += 1
            rank_txt = f"{pos}.º"
        else:
            rank_txt = "—"
        dots = []
        for i, (q, (col, _, _)) in enumerate(zip(qs, ans), start=1):
            c = col if q.get("colored", True) else None
            dots.append(f"<span class='dot {_pill_class(c)}' title='{i}. {_esc(q['title'])}'>{i}</span>")
        headline = R._headline_of(d, text)
        w_val = F.price(comp.get("weighted_value"), 0) if comp.get("weighted_value") else "—"
        w_chg = F.pct(comp.get("weighted_change"), 0, True) if "weighted_change" in comp else ""
        num = d["res"].get("numbers") or {}
        rate = float((num.get("policy") or {}).get("discount_rate", rate_default))
        w_col = R.return_color(w_ret, rate)
        mos = num.get("margin_of_safety") or {}
        mos_td = (f"<td class='num'>{_esc(F.pct(mos.get('weighted'), 0, True) or '—')} "
                  f"<span style='color:var(--muted)'>({_esc(F.pct(mos.get('no_growth'), 0, True) or '—')})</span></td>"
                  if show_mos else "")
        asym_td = (f"<td class='num'>{_esc(F.pct(comp.get('asymmetry'), 0, True) or '—')} "
                   f"<span style='color:var(--muted)'>({_esc(F.pct(comp.get('bear_change'), 0, True) or '—')})</span></td>"
                   if show_asym else "")
        href = f"{a['ticker']}.html" if (folder / f"{a['ticker']}.html").is_file() or w_ret is not None else f"{a['ticker']}.md"
        rev = d.get("review")
        st_html = (f"<span class='pill pill-{_state_color(rev['thesis_state'])}'>{_esc(rev['thesis_state'])}</span>"
                   if rev else "<span class='pill pill-none'>sin revisar</span>")
        al_html = (f"<span class='pill pill-{_alert_color(rev['alert_level'])}'>N{rev['alert_level']} · {_esc(rev['alert_label'])}</span>"
                   if rev else "<span class='pill pill-none'>—</span>")
        risk_cnt = f"{d['critical_reds']} cr." if R._has_severity_tiers(prof) else str(d["reds"])
        trs.append(
            f"<tr>"
            f"<td class='num'><strong>{rank_txt}</strong></td>"
            f"<td><a href='{_esc(href)}'><strong>{_esc(a['ticker'])}</strong></a> "
            f"<span class='muted' style='color:var(--muted)'>{_esc(a['name'])}</span>"
            f"<div style='font-size:12.5px;color:var(--muted);margin-top:2px'>{_inline(headline)}</div></td>"
            f"<td class='num'>{_esc(F.price(a['price']))}</td>"
            f"<td class='num'><span class='pill {_pill_class(w_col)}'>{_esc(F.pct(w_ret)) if w_ret is not None else '—'}</span></td>"
            f"{mos_td}{asym_td}"
            f"<td class='num'>{_esc(w_val)} <span style='color:var(--muted)'>{_esc(w_chg)}</span></td>"
            f"<td><span class='pill pill-{_risk_color(d['risk_level'])}'>{_esc(d['risk_level'])} ({risk_cnt})</span></td>"
            f"<td>{st_html}</td>"
            f"<td>{al_html}</td>"
            f"<td><div class='dots'>{''.join(dots)}</div></td>"
            f"</tr>"
        )
    mos_th = "<th class='num'>Margen seg. (sin crec.)</th>" if show_mos else ""
    asym_th = "<th class='num'>Asimetría (bajista)</th>" if show_asym else ""
    risk_th = _esc(framing.get("danger_short_label", "Riesgo"))
    table = ("<div class='table-wrap'><table><thead><tr>"
             "<th class='num'>Puesto</th><th>Empresa y tesis</th><th class='num'>Precio en el corte</th>"
             f"<th class='num'>Rent. ponderada</th>{mos_th}{asym_th}<th class='num'>Valor ponderado</th>"
             f"<th>{risk_th}</th><th>Estado</th><th>Alerta salida</th><th>Preguntas 1–{len(qs)}</th>"
             "</tr></thead><tbody>" + "".join(trs) + "</tbody></table></div>") if trs else "<p>Todavía no hay análisis terminados en este corte.</p>"

    body = (
        f"<section class='card'>"
        f"<h1>DEEP — {_esc(fast.strategy_id)} ({_esc(fast.data_cutoff)})</h1>"
        f"<div class='meta'><span>Estrategia {_esc(fast.strategy_id)} {_esc(fast.strategy_version)}</span>"
        f"<span>{len(entries)} empresa(s) analizada(s)</span>"
        f"<span>Ordenadas por rentabilidad anual implícita ponderada</span></div>"
        f"{table}</section>"
    )
    return _page(f"DEEP — índice {fast.run_dir.name}", body, nav_left=f"Corte {_esc(fast.data_cutoff)}")


def write(conn: sqlite3.Connection, aid: int, fast, d: Optional[Dict[str, Any]] = None,
          text: Optional[Dict[str, str]] = None) -> Path:
    d = d or R._load(conn, aid)
    text = text if text is not None else R.texts(conn, d, fast)
    folder = settings.DATA_DIR / "deep" / fast.run_dir.name
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / f"{d['a']['ticker']}.html"
    out.write_text(company_html(conn, d, fast, text), encoding="utf-8")
    return out


def write_index(conn: sqlite3.Connection, fast) -> Path:
    folder = settings.DATA_DIR / "deep" / fast.run_dir.name
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / "index.html"
    out.write_text(index_html(conn, fast), encoding="utf-8")
    return out
