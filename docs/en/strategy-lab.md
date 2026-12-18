# Strategy Lab & Custom Strategies (`/lab`)

One of Honey Money's core design goals is that **strategies are pure data**, not hardcoded Python. Every strategy—both built-in and user-created—lives as JSON configuration, registers automatically in SQLite, and works seamlessly across FAST, DEEP, Technical, Watchlist, Portfolio, Macro, and Engine Track Record.

![Strategy Lab in Honey Money](images/demo_lab.png)

---

## The 6-Tab Visual Builder (`/lab`)

Open **Explore → Strategy Lab** (`/lab`) to clone an existing template or create a strategy from scratch through six structured tabs:

1. **Identity & Universe:** strategy slug, bilingual display names/descriptions, market-cap bounds, excluded sectors, and minimum data coverage.
2. **Hygiene & Mandate:** hard pass/fail gates (e.g., positive FCF after SBC, net debt limits, share dilution ceiling, minimum ROIC or revenue growth) selected from a searchable catalog of **155+ SEC XBRL accounting and market metrics**.
3. **FAST Scoring & Auto-Calibration:** pick Quality and Valuation metrics, assign weights (`Quality % / Valuation %`), and click **Auto-calibrate curves** to compute empirical `P10 → P98` scoring breakpoints directly from the local U.S. universe (avoiding arbitrary hand-picked cutoffs).
4. **DEEP Profile & Exit Rules:** pick the growth horizon (calibrated short-term trend vs. long-term 3-path model), `FCF − SBC` margin engine, discount rate, deterioration exit rule, and 2-step overextension weekly moving averages.
5. **Live Preview (Today):** run your draft instantaneously on the local SEC cache to see how many real U.S. companies meet the mandate today, inspect their Quality/Valuation scores, and check why borderline companies passed or failed. It applies the same steps as FAST, including the distress block and the accounting penalties when the documentary snapshot of that cutoff is on disk. Only the 10-K contrast, which FAST runs on automatic candidates, is left out.
6. **Historical Backtest (2012–2026) & Activation:** launch a **weekly point-in-time backtest**. Quick mode simulates FAST-only entries with annual filings; full mode adds quarterly filings and a mechanical DEEP entry variant. Both apply your draft's own exit rules, as the app's monitoring does: deterioration, quality drop, the Small Caps agile rule and the one- or two-step overextension exit. Full mode also applies the lethal-alert entry veto when you enable it. The trading cost is the one of the strategy you cloned in the historical study (15 bp for Value and Compounders, 40 bp for Small Caps). Missing daily prices are downloaded once. The reference rows are each strategy's approved policy in the saved study, with its own entry threshold and mechanical DEEP: to measure one change, test the untouched clone first and then change a single rule. When satisfied, click **Save & Activate**—the strategy immediately appears across the entire app with zero Python edits. A draft whose id, key or alias matches an installed strategy cannot be activated, and re-activating it with different rules publishes a new version, so every FAST cutoff records which rules it used.

---

## Guarding Against Overfitting

Building strategies with a historical simulator makes it tempting to tweak thresholds until the backtest curve looks perfect. Follow four simple guardrails:

- **Start with an economic thesis first:** every filter or scoring metric should have a clear business reason *before* you look at the backtest.
- **Keep rule counts small:** 4–7 robust metrics with sensible `P10 → P98` curves generalize far better than 20 tightly fitted cutoffs.
- **Check sensitivity.** Vary one threshold at a time. Quick mode uses annual filings for listed companies. Full mode adds quarterly filings and a mechanical DEEP entry check. Both draft curves remain exposed to survivorship bias. Engine Track Record shows separate delisting stress tests for the reference strategies.
- **Track out-of-sample going forward:** once activated, let **Engine Track Record** record weekly live cohorts so you can verify performance on unseen future data.

---

## Advanced: CLI & JSON Files

Use the draft slug for the backtest and the activated strategy key for FAST. The last command runs the built-in comparison.

```bash
honey_money lab backtest --slug your-draft-slug --mode full
honey_money run --strategy your-custom-slug
honey_money study compare
```
