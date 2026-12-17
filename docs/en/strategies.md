# The Three Built-In Strategies & Historical Calibration

Honey Money ships with **three preconfigured strategies** plus a **[Strategy Lab](strategy-lab.md)** (`/lab`) where you can clone them or build your own without writing Python.

!!! warning "Transparency on historical results (in-sample calibration)"
    The parameters, quality thresholds, exit rules, and Macro allocation bands of the three built-in strategies (`v1.3.0`) were **designed and refined using the 2012–2026 historical study** (`752` weekly snapshots, survivorship-bias-free U.S. universe with delisted stress tests and trading costs). Because the same historical window helped calibrate the rules, **historical return figures contain inherent in-sample overfitting** and must not be read as a forecast of future returns. Real out-of-sample verification happens forward-only in **Engine Track Record** (`/track-record`).

---

## Side-by-Side Comparison

| Dimension | Value Investing | Compounders | Small Caps |
|---|---|---|---|
| **Market cap** | `≥ $3.6B` | `≥ $3.6B` | `$50M – $4.4B` |
| **Core mandate** | Proven profitability, strong free cash flow after SBC, healthy balance sheet, and attractive price | High returns on capital (`ROIC` / `ROIIC`), multi-year revenue & FCF growth, reinvestment runway | Smaller, under-covered growing companies with strong cash discipline and upside asymmetry |
| **FAST weights** | `65%` Quality · `35%` Valuation | `85%` Quality · `15%` Valuation | `75%` Quality · `25%` Valuation |
| **Discount rate (DCF)** | `9%` | `10%` | `11%` |
| **Tranche expiry** | `8 weeks` | `4 weeks` | `8 weeks` |
| **Deterioration exit (`v1.3.0`)** | FAST `combined < 75` or mandate breach | `S2`: `2Q` persistence **or** single-quarter drop `ΔQ ≥ 18` pts | `S2` or agile `1Q` double confirmation + solvency guard |
| **Overextension exit (2 steps)** | Valuation stretch + weekly technical break | `vProf < 35` + weekly `SMA 30w` (50%) & `SMA 50w` (50%) | `vProf < 50` + weekly `SMA 20w` (60%) & `SMA 40w` (40%) |

---

## 2012–2026 Historical Calibration Summary (`v1.3.0`)

Measured weekly from 2012 to 2026 (including delisted companies under stress testing and realistic commission/slippage assumptions, compared against `SPY` at `13.9%` CAGR):

- **Value Investing:** `17.0%` CAGR (calibrated in-sample).
- **Compounders:** `17.6%` CAGR with the `S2` deterioration filter (`2Q` or `ΔQ ≥ 18`) and `SMA 30w/50w` 2-step exit.
- **Small Caps:** `17.8%` CAGR with agile `1Q` deterioration confirmation and `SMA 20w/40w` 2-step exit.
- **Combined Macro Bands portfolio:** `19.1%` CAGR (equal weight `A1`) / `21.2%` CAGR (conviction-weighted `A2`) vs. `13.9%` `SPY`.

You can inspect the full interactive charts, stress tests (`0%`, `−50%`, `−100%` terminal values for missing delisted prices), and weekly forward-only live performance directly inside the app under **Engine Track Record** (`/track-record`).

---

## Want different rules?

You are never locked into these three strategies. Open **[Strategy Lab](strategy-lab.md)** (`/lab`) to clone any of them, change thresholds, swap accounting metrics, auto-calibrate scoring curves, and compare your custom rules side-by-side in the same 2012–2026 simulator.
