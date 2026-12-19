# Strategy Lab & Custom Strategies (`/lab`)

One of Honey Money's core design goals is that **strategies are pure data**, not hardcoded Python. Every strategy—both built-in and user-created—lives as JSON configuration, registers automatically in SQLite, and works seamlessly across FAST, DEEP, Technical, Watchlist, Portfolio, Macro, and Engine Track Record.

![Strategy Lab in Honey Money](images/demo_lab.png)

---

## Five tabs in the Strategy Lab

1. **Strategies.** Start a draft or clone an existing strategy.
2. **Scoring & Filter.** Choose the market capitalization range, FF12 sectors, mandate, metrics and weights. Calibrate P10–P98 curves against the local universe. Switching tabs or selecting Test today saves edits first. On error, correct the draft before reloading.
3. **DEEP Profile & Exit Rules:** pick the growth horizon (calibrated short-term trend vs. long-term 3-path model), `FCF − SBC` margin engine, discount rate, deterioration exit rule, and 2-step overextension weekly moving averages.
4. **Test today:** run your draft instantaneously on the local SEC cache to see how many real U.S. companies meet the mandate today, inspect their Quality/Valuation scores, and check why borderline companies passed or failed. It applies the same steps as FAST, including the distress block and the accounting penalties when the documentary snapshot of that cutoff is on disk. Only the 10-K contrast, which FAST runs on automatic candidates, is left out.
5. **History (2012–2026) & Activation:** launch a **weekly point-in-time backtest**. Quick mode simulates FAST-only entries with annual filings; full mode adds quarterly filings and a mechanical DEEP entry variant. Both apply your draft's own exit rules, as the app's monitoring does: deterioration, quality drop, the Small Caps agile rule and the one- or two-step overextension exit. Full mode also applies the lethal-alert entry veto when you enable it. The trading cost is the one of the strategy you cloned in the historical study (15 bp for Value and Compounders, 40 bp for Small Caps). Missing daily prices are downloaded once. The reference rows are each strategy's approved policy in the saved study, with its own entry threshold and mechanical DEEP: to measure one change, test the untouched clone first and then change a single rule. When satisfied, click **Save & Activate**—the strategy immediately appears across the entire app with zero Python edits. A draft whose id, key or alias matches an installed strategy cannot be activated, and re-activating it with different rules publishes a new version, so every FAST cutoff records which rules it used.

---

Activation saves the strategy in `data/custom_strategies/` and its DEEP profile in `data/custom_deep_strategies/`. The portable ZIP includes both directories.

## Guarding Against Overfitting

Building strategies with a historical simulator makes it tempting to tweak thresholds until the backtest curve looks perfect. Follow four simple guardrails:

- **Start with an economic thesis first:** every filter or scoring metric should have a clear business reason *before* you look at the backtest.
- **Keep rule counts small:** 4–7 robust metrics with sensible `P10 → P98` curves generalize far better than 20 tightly fitted cutoffs.
- **Check sensitivity.** Compare the draft with an untouched clone and vary one threshold at a time. Quick mode uses annual filings and cannot confirm adjacent quarters. Full mode adds quarterly filings, a mechanical DEEP check and separate delisting stress tests (`0%`, `−50%`, `−100%`). These are assumed returns, not recovered prices. Both modes retain survivorship bias and omit the documentary 10-K check.
- **Track out-of-sample going forward:** once activated, let **Engine Track Record** record weekly live cohorts so you can verify performance on unseen future data.

---

## Advanced: CLI & JSON Files

Use the draft slug for the backtest and the activated strategy key for FAST. The last command runs the built-in comparison.

```bash
honey_money lab backtest --slug your-draft-slug --mode full
honey_money run --strategy your-custom-slug
honey_money study compare
```
