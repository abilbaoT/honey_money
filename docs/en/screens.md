# Screen-by-Screen Guide

Honey Money organizes the entire workflow into four clean sidebar groups, with a **1-click ES / EN language switcher** in the top bar.

---

## Overview

- **Home (`/`):** prioritized dashboard showing **Needs Your Attention** (actionable triggers vs. info-only context), one FAST proposal per strategy grouping its causes (earnings season closed, 45 days, new strategy version, or a complete Macro reading that raised its weight), 15-day event preview, portfolio snapshot, and **Since Your Last Review** diff.
- **Portfolio (`/portfolio`):** open and closed holdings, real TWR vs. S&P 500 and IRR, capital allocation charts, concentration/sector warnings, 1-click dividend confirmation, separate unstudied external positions section, and **1-click CSV export** (Excel or Portfolio Performance format). The **wealth bridge** reconciles contributions, withdrawals, price, currency, dividends and commissions with a visible residual; a dividend collected after selling adds to the result but not to the TWR.
- **Watchlist (`/watchlist`):** FAST+DEEP studied candidates ranked by distance to DEEP ceiling and live expected annual return, with quick technical plan launch and multi-strategy awareness.
- **New Money Assistant (`/portfolio?tab=dinero-nuevo`):** enter an EUR or USD amount to see every candidate currently meeting all thesis, valuation, and portfolio-limit rules, plus an explicit *"Why others are excluded today"* panel.

## Explore

- **Macro (`/macro`):** Treasury yields, credit spreads, VIX structure, index drawdowns, Macro alert level, and indicative allocation bands across strategies.
- **FAST (`/fast`):** dynamic multi-strategy screening table with Quality, Valuation, and Combined scores, gate labels (*Automatic*, *Manual*, *Blocked*), 10-K cross-check details, and 1-click DEEP launch.
- **DEEP (`/deep`):** completed and queued deep research reports, mechanical vs. LLM provenance badges, and one-click version comparison.
- **Strategy Lab (`/lab`):** 5-tab visual studio to clone or design custom strategies from 155 SEC/market metrics, auto-calibrate `P10 → P98` curves, preview today's U.S. passes, run 2012–2026 historical backtests, and activate new strategies with zero Python edits.

## 360° Company View (`/company/{ticker}`)

Every company opens a unified **6-tab dossier** (with a strategy switcher at the top if studied under multiple strategies):

1. **Overview & FAST:** company timeline, Quality/Valuation breakdown, metric scores, penalties, and 10-K cross-check.
2. **DEEP Report:** 10 questions, business model, moat, thesis/antithesis, verbatim SEC quotes, and risks/strengths.
3. **Scenarios:** dedicated interactive view for the calibrated 3-path growth engine, `FCF − SBC` margin projection, Bear/Base/Bull DCF value ranges, expected annual return charts, and sensitivity matrix.
4. **Technical.** Review the price, DEEP ceiling and tranche conditions.
5. **Tracking.** Review thesis milestones and FAST changes.
6. **Updates.** Find SEC filings and recent company news.

## Follow-Up & System

- **Calendar (`/journal?tab=calendario`):** upcoming earnings (*Confirmed* vs. *Estimated*), dividends, technical tranche expiries, and DEEP milestones.
- **Journal (`/journal`):** global filterable investment journal across all companies, with every sale (partial or final) followed 6 and 12 months from its own date against the S&P 500, dividends and splits included, averages weighted by the euros sold.
- **Engine Track Record (`/track-record`):** interactive 2012–2026 historical study (`strategy_comparison 1.4.0`), explicit in-sample overfitting warning, weekly forward-only live cohorts, and DEEP projection calibration tracking.
- **Settings (`/settings`):** ES/EN language preference, LLM vs. Mechanical mode, subscription assistant selection (**Codex**, **Antigravity**, **Claude Code**), tranche defaults, cache size limit, and SQLite and portable ZIP backups.
