# The Three Built-In Strategies & Historical Calibration

Honey Money ships with **three preconfigured strategies** plus a **[Strategy Lab](strategy-lab.md)** (`/lab`) where you can clone them or build your own without writing Python.

!!! warning "Transparency on historical results (in-sample calibration)"
    The parameters, quality thresholds, exit rules, and Macro allocation bands of the three built-in strategies (`v1.3.0`) were **designed and refined using the 2012–2026 historical study** (`777` weekly snapshots, trading costs and separate delisting stress tests). Because the same historical window helped calibrate the rules, **historical return figures contain inherent in-sample overfitting** and must not be read as a forecast of future returns. Real out-of-sample verification happens forward-only in **Engine Track Record** (`/track-record`).

---

## Side-by-Side Comparison

| Dimension | Value Investing | Compounders | Small Caps |
|---|---|---|---|
| **Market cap** | `≥ $3.6B` | `≥ $3.6B` | `$50M – $4.4B` |
| **Core mandate** | Proven profitability, strong free cash flow after SBC, healthy balance sheet, and attractive price | High returns on capital (`ROIC` / `ROIIC`), multi-year revenue & FCF growth, reinvestment runway | Smaller, under-covered growing companies with strong cash discipline and upside asymmetry |
| **FAST weights** | `65%` Quality · `35%` Valuation | `85%` Quality · `15%` Valuation | `75%` Quality · `25%` Valuation |
| **Discount rate (DCF)** | `9%` | `10%` | `11%` |
| **Tranche expiry** | `8 weeks` | `4 weeks` | `8 weeks` |
| **Deterioration exit** | FAST `combined < 75` or mandate breach | Two consecutive financial periods with quality `< 60` or mandate failure, or a quality drop of `≥ 18` points since entry | One failed FAST quality or mandate check, cross-group deterioration or a solvency warning |
| **Overextension exit (2 steps)** | Included in the combined score rule | `vProf < 35` + weekly `SMA 30w` (50%) & `SMA 50w` (50%) | `vProf < 50` + weekly `SMA 20w` (60%) & `SMA 40w` (40%) |

---

## 2012–2026 Historical Calibration Summary (`v1.3.0`)

Zero or negative enterprise value cannot serve as a denominator or support an implied return. The valuation floor applies only to positive values. Search for an exact symbol in FAST to see the first exclusion. Possible sales inflections are shown separately and do not qualify a company for DEEP.

These are the **original reference figures**, not a new reconstruction or a forecast. Track Record distinguishes study thresholds (85/80/80) from automatic FAST thresholds (90/85/85). Passing the mandate alone does not qualify a company. Hover over its name in FAST to see distances to thresholds, penalties and pillar changes.

For Compounders, only distinct 10-Q and 10-K periods published after entry count. The first breach starts a watch; the next consecutive breach confirms it. Amendments correct the same period. Missing quarters cannot bridge a gap and recovery resets the streak. A drop of at least 18 points from a known entry score triggers independently, even above 60. The 360° view separates run date, fiscal close and filing date. Undocumented historical periods do not confirm deterioration.

The weekly reconstruction uses recoverable prices and a reconstructed universe. GDP without dated revisions uses the latest vintage with an estimated publication lag. The documentary 10-K check is not simulated. Technical alerts are not trades. Without a complete weekly average, support is context only. Fixed and ATR-adjusted reductions are separate experiments. Original 2027 predictions must mature before they can be assessed.

The approved policy in `strategy_comparison v1.3.0` (revision `2d7d807`) covers January 6, 2012 through November 20, 2026. A1 holds idle cash in `BIL` and A2 in `SPY`. The base curves use listed stocks with price histories. Separate stress tests model missing delisting returns, so survivorship bias remains possible. `SPY` returned `13.9%` annualized in this simulation.

- **Value Investing:** `15.7%` CAGR in A1 at a threshold of `85`.
- **Compounders:** `20.1%` CAGR in A1 at `80`.
- **Small Caps:** `19.1%` CAGR in A1 at `80` with the agile deterioration rule and `SMA 20w/40w` exit.
- **Combined Macro Bands portfolio:** `19.1%` CAGR (`A1`) / `21.2%` CAGR (`A2`) vs. `13.9%` `SPY`.

You can inspect the full interactive charts, stress tests (`0%`, `−50%`, `−100%` terminal values for missing delisted prices), and weekly forward-only live performance directly inside the app under **Engine Track Record** (`/track-record`).

---

## Study vs automatic thresholds

`strategy_comparison 1.4.0` · 2012-01-06 – 2026-11-20 · 777 Fridays

Reconstructed universe with residual survivorship bias. No documentary 10-K check.

| Strategy | Gate | A1 CAGR | A2 CAGR | A1 exposure | Mean positions | Cash-only weeks |
|---|---|---:|---:|---:|---:|---:|
| Value Investing | Automatic ≥ 90 | 9.69% | 16.19% | 51.8% | 4.07 | 0 |
| Value Investing | Study ≥ 85 | 15.78% | 17.05% | 93.4% | 9.56 | 0 |
| Mid/Large Compounders | Automatic ≥ 85 | 10.14% | 17.62% | 41.9% | 3.12 | 0 |
| Mid/Large Compounders | Study ≥ 80 | 20.12% | 22.06% | 85.5% | 8.01 | 0 |
| Small & Micro Caps | Automatic ≥ 85 | 4.24% | 15.66% | 8.8% | 0.75 | 392 |
| Small & Micro Caps | Study ≥ 80 | 21.66% | 26.86% | 70.7% | 6.31 | 0 |

Generated by `honey_money study compare --offline --rebuild` (`guide.en.md` alongside `results.json`). This compares thresholds, not personal decisions or document review. Exposure is the average share invested in companies. The higher Small Caps threshold left the portfolio entirely in the cash vehicle for 392 of 777 Fridays. No thresholds were picked based on performance.

## Want different rules?

You are never locked into these three strategies. Open **[Strategy Lab](strategy-lab.md)** (`/lab`) to clone any of them, change thresholds, swap accounting metrics, auto-calibrate scoring curves, and compare your custom rules side-by-side in the same 2012–2026 simulator.
