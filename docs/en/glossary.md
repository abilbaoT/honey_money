# Glossary & Known Limitations

## Short Glossary

- **Asymmetry:** ratio of potential upside in the bull scenario to potential downside in the realistic bear scenario. Key metric in *Small Caps*.
- **CIK:** permanent identifier assigned by the SEC to each U.S. issuer. Unlike tickers, which can change after rebrands or mergers, the CIK always tracks the same legal entity.
- **Combined Score (FAST):** 0–100 composite combining **Quality** and **Valuation** using each strategy's weights (`65/35` Value, `85/15` Compounders, `75/25` Small Caps, or custom weights in Strategy Lab).
- **Cross-group double confirmation:** thesis monitoring rule requiring simultaneous deterioration in both **Demand** and **Profitability/Cash** before escalating to `broken thesis` (Level 3).
- **DCF & Reverse DCF:** **DCF** estimates intrinsic value from projected cash flows and your required discount rate (`9% / 10% / 11%`). **Reverse DCF** asks the opposite question: what growth rate or Year-5 margin is the current market price already pricing in?
- **DEEP ceiling (maximum acceptable price):** lower of the base scenario's lower bound and the probability-weighted value. Technical entry plans never propose entries above this price.
- **Maintenance Cash Flow (after SBC):** operating cash flow minus maintenance capex (capped at depreciation) minus Stock-Based Compensation (`SBC`). Avoids penalizing healthy businesses investing heavily for growth.
- **ROIIC:** approximate return on incremental capital reinvested over the last 3 years.
- **SBC (Stock-Based Compensation):** non-cash share grants that dilute shareholders; Honey Money always deducts SBC from free cash flow.
- **TWR & IRR (MWR):** **TWR** measures investment selection isolating deposit/withdrawal timing (fair comparison vs. S&P 500). **IRR** measures your actual money-weighted return including cashflow timing.
- **vProf:** 0–100 valuation score (lower = more expensive) ranked strictly among profitable companies in the strategy, used to detect overextension (`< 35` Compounders, `< 50` Small Caps).
- **Weekly SMA (SMA 20w / 30w / 40w / 50w):** trailing weekly closing price averages used to stage disciplined 2-step exits when valuation becomes overextended.

---

## Known Limitations

1. **U.S. SEC issuers only (USD quotes / EUR or USD portfolio display):** non-U.S. companies outside SEC EDGAR are not yet supported in FAST/DEEP (they can be tracked only as unstudied external positions).
2. **Free public data sources:** Yahoo Finance, Twelve Data, Finnhub, and SEC XBRL filings can occasionally contain delays, rate limits, or custom company accounting tags. FAST and automated 10-K cross-checks catch most anomalies, but always verify dates before acting.
3. **Simulated history is not a forecast:** the 2012–2026 historical study (`v1.3.0`) was used to calibrate the three built-in strategies and therefore reflects **in-sample calibration**; it also cannot simulate qualitative LLM filing reads. True out-of-sample verification happens forward-only in **Engine Track Record**.
4. **Valuation sensitivity:** small changes in growth, terminal margin, or discount rate move intrinsic value significantly. Honey Money always displays ranges and sensitivity tables rather than a single "exact target price".
5. **Mechanical mode does not read filings:** treat mechanical DEEP valuations (`low reliability`) as a quantitative baseline only.
6. **No tax calculation:** Honey Money exports clean CSVs for external tools but does not compute capital gains tax lots or country-specific wash-sale rules.
