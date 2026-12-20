# Project and roadmap

Honey Money started with a question. If I change one strategy rule, which companies enter or leave the selection, on what date and why? The [Strategy Lab](strategy-lab.md) lets you run that experiment. [Engine Track Record](strategies.md) separates simulations from forecasts you can check later.

## What version 1.2 does

- **Data and strategies.** The engine identifies issuers by CIK and considers share classes and available dates. FAST screens and scores companies. The Lab keeps drafts separate from the three built-in strategies.
- **Research.** DEEP combines Python calculations with optional filing analysis. The 360° view shows sources, assumptions and sensitivity. Even a verified quotation may require interpretation. Check warnings about missing material information before relying on the figures.
- **Monitoring.** Macro checks how current each series is. Technical shows tranches and their conditions. Alerts and portfolio transactions are recorded separately. Honey Money does not place orders.
- **Data control.** The database stays on your computer. Settings can create a portable backup including your own strategies. See [what it contains and what providers receive](data-and-privacy.md).

## How to interpret the tests

The weekly comparison covers 777 Fridays from 2012 to 2026. Compare the study and automatic thresholds and check exposure and cash-only weeks. The historical universe is reconstructed, has gaps and informed the rules. Assumed delisting losses measure sensitivity. Missing prices remain unknown.

To investigate a result, keep the same strategy version, cutoff and sources. Change one rule in a clone. Find the first company and date where the results diverge. More time in cash can change a curve considerably even if the valuation stays the same.

## Next steps

| Priority | Planned work | How to assess it |
|---|---|---|
| High | Strengthen checks when reopening reports or changing settings during a filing review | Incomplete reports explain what is missing and how to resume |
| High | Expand checks for financial cash flows, capitalised software and multiple share classes | Reconcile each item and compare per-share figures on the same basis |
| High | Check original forecasts when the corresponding financial statements become available | Keep interim progress separate from annual errors and retain the original forecast |
| Medium | Improve coverage of delisting prices and historical economic data revisions | Identify what was known at each cutoff |
| Medium | Test the workflow with native screen readers | Create and inspect a strategy and export data using the keyboard |
| Under consideration | Optional local notifications | Measure duplication and usefulness before adding another channel |

Priorities may change. The first annual checks depend on financial statements becoming available in 2027 or later. Broker imports, tax reporting and automated order execution are outside the current scope.

## How to contribute

Try `honey_money demo --lang en` and report the steps, expected result, observed result, version and language on [GitHub](https://github.com/abilbaoT/honey_money/issues). Use fictional examples. Keep databases, backups, keys, personal statements and screenshots of real holdings private.
