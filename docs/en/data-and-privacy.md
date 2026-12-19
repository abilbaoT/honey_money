# Data, Privacy & Freshness

The app and your database run **locally on your computer**. Honey Money contacts external data providers. If you enable AI, your subscription assistant receives prompts and evidence and may process them on its servers. Mechanical mode skips assistant requests.

---

## Free Data Sources

| Data type | Primary source | Purpose |
|---|---|---|
| **Financial statements & SEC filings** | SEC EDGAR | Balance sheets, income statements, cash flows (`companyfacts`), 10-K, 10-Q, 8-K, insider Form 4, and activist 13D filings. FAST cross-checks XBRL numbers against the latest 10-K before ranking candidates. |
| **Market prices, splits & dividends** | Yahoo Finance (plus optional free Massive key) | FAST valuation, daily Portfolio & Watchlist marks, stock splits, and 1-click dividend confirmations. |
| **Daily OHLCV for Technical analysis** | Twelve Data (automatic Yahoo Finance fallback) | Support/resistance levels, weekly moving averages, volatility, and weekly S&P 500 beta. |
| **Macro climate & EUR/USD FX** | Federal Reserve Bank of St. Louis (FRED) & Yahoo Finance | 2Y/10Y Treasuries, real yields, credit spreads (HY, BBB, CCC), financial conditions, VIX, SPY/QQQ/IWM, nominal GDP, and EUR/USD. |
| **Headlines & earnings dates** | Finnhub (optional free tier) | Filtered context headlines and confirmed vs. estimated earnings dates. |

---

## Local SQLite Database, Automatic Cleanup & Backups

SQLite (`federales.db`) stores your transactions, analyses and preferences. Lab drafts, custom strategy JSON files, price histories and historical study reports are separate files.

### Always preserved
- All open and closed **Portfolio** positions, trades, dividends, splits, and **Journal** entries.
- Your active **Watchlist** and archived company history.
- Completed **DEEP** analyses for companies in Portfolio or Watchlist, including prior versions for comparison, and cached SEC filing readings.
- Your custom strategies, the latest **FAST** run per strategy and the runs holding the selections shown in the engine's Track Record.
- Every **DEEP** analysis that was ever the current one of its company and strategy, even untracked ones: its projections are the original predictions scored by the Track Record calibration. For each company, strategy and period the first prediction counts; a later review never replaces it and only adds periods nobody had predicted. A re-run on the same cutoff replaces the earlier run.

### Automatic maintenance
- **Database pruning:** after **45 days**, unfollowed historical FAST rows, abandoned DEEP/technical drafts and superseded DEEP analyses of untracked companies are pruned (the current analysis is always kept); after **90 days**, older Macro snapshots are pruned while always keeping the latest snapshot.
- **Weekly disk cache pruning:** once a week, automatic maintenance inspects downloadable disk caches and removes obsolete extraction generations first (2,000 MB target for sec_facts) and reports protected excess in Settings if total size exceeds your configurable limit (default `2,500 MB`), always protecting Portfolio/Watchlist companies and never touching `federales.db`, `companyfacts.zip`, custom strategies, backups, or the data that only comes back by downloading it again (report XBRL, 10-K statements and split history, which an offline FAST needs to repeat a cutoff, and the daily prices of the historical studies and the Lab).

### 1-Click Backup & Restore
In **Settings**, SQLite (.db) includes trades, positions, evidence quotes, prior notes, preferences and accepted quality decisions. Local tags are applied when the catalog loads. To move computers, choose the portable ZIP. It also includes custom strategies, DEEP profiles, Lab drafts and results, and published study results. Keep it private. Credentials, queues, transient tasks, logs and caches are excluded. Recomputing requires the original sources or network access.

Review sizes and missing items before confirming. Stop active tasks. The application validates and migrates a temporary copy first. A ZIP replaces the listed resources, including groups absent from the archive. Automatic backups sit next to federales.db before migrations and restores. Settings lists their dates and sizes and lets you delete them individually.

### Who can talk to the app
The application runs on your computer, without accounts. It only accepts changes (trades, settings, restores, tasks) sent from its own pages, and only answers requests addressed to `localhost` or an IP address. Another website open in the same browser cannot record trades or download your backup. If you open it from another computer on your network by a host name, add that name to `HONEY_MONEY_ALLOWED_HOSTS` in `.env`.

---

## Freshness Windows & Objective Review Triggers

| Artifact | Indicative freshness |
|---|---:|
| **Macro** | **7 days** |
| **Technical plan** | **14 days** |
| **FAST screen** | **45 days** (one refresh proposal per strategy on Home: earnings season closed, 45 days, new strategy version, or a complete Macro reading that raised its weight) |
| **DEEP** (unfollowed candidate) | **90 days** |
| **DEEP** (Portfolio holding) | **180 days** |
| **DEEP** (Watchlist company) | **365 days** |

### Macro and price freshness

Each Macro series keeps its observation date, estimated publication and download time, and is checked against its own calendar: US equity sessions in New York time for daily series (with each source's publication lag), Fridays for the weekly financial conditions index and quarters for GDP. A holiday or weekend is not a lagging source, and quarterly data is never judged by a daily norm. An intraday download expires at the real session close even within twelve hours.

When the series that decide the alert level (VIX, VIX3M, SPY, QQQ, IWM, HY and CCC spreads) cannot be proven current, the new reading is marked **incomplete**: it is shown, but tranches, alerts, New Money and the FAST proposal keep the last complete reading, shown as historical. Missing data never counts as level zero and an old VIX is never presented as current panic. The «Freshness of each series» table on the Macro page details every source.

FAST and Portfolio warn when a price is more than **5 sessions** old, and Portfolio when the EUR/USD rate is more than **7 days** old or taken from your last trade. New Money still requires a recent close.

Between periodic refreshes, **General Update** automatically checks six deterministic (zero-LLM) triggers:

1. **New SEC financials:** a new `10-K` or **2** new `10-Q` filings since the last DEEP.
2. **Quarterly rule drift:** thesis alert Level ≥ 2, broken invalidation rule, missed milestone, or trajectory slipping toward the bear scenario.
3. **Critical 8-K or activist 13D:** restatement, auditor change, impairment, debt event, major M&A, activist stake (`> 5%`), or sudden CEO/CFO departure.
4. **Discretionary insider selling (Form 4):** outside 10b5-1 plans over 30 days, CEO/CFO selling `≥ 10%` of stake and `≥ $250k` (or `≥ $5M`), other executives `≥ 25%` and `≥ $1M`, or 2+ executives totaling `≥ $1M`.
5. **Sharp relative drawdown vs. S&P 500:** relative drop `≥ 20%` since last DEEP or `≥ 15%` over 30 days.
6. **FAST mandate deterioration** for open Portfolio positions.

Finishing a DEEP review closes that strategy's alerts up to the new analysis date, also when you rerun DEEP from a newer FAST cut or resume an interrupted review. Without AI, or with documents still unread, only the numeric alerts close; 8-K, 13D and insider alerts stay open. Amended reports (`10-K/A`, `10-Q/A`) and passive stakes above 5% (`13G`) are shown as context and never ask for a review. An unreadable 8-K stays pending even after another one is read. Home shows only alerts of companies you follow now (open position or active Watchlist); the others stay on the company page and come back to Home when you follow them again. Dismissing a company alert closes it in every strategy where it was pending; reopen it from the company page history. Two updates never interleave: the second one waits for the first.

Each alert appears once, however often you run the update. When you follow a company under two strategies, a company fact (8-K, 13D or Form 4) is shown once and stays pending for each strategy until you review its DEEP; a strategy whose DEEP is later than the fact is not asked. Insider sales only add up when they fall within 30 days of each other. If the text of a leadership 8-K cannot be read, it shows as «pending reading» and is read again on the next update.

> **Note:** Finnhub news headlines **never** trigger a DEEP review on their own; they serve purely as context.
