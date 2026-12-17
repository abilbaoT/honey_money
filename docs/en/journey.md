# Company Journey

Honey Money works as an **ordered funnel**: it starts by checking the market regime, screens thousands of U.S. companies using objective accounting metrics, studies only a handful in depth, and follows each open position with explicit rules until exit.

---

## The Seven Stages

| Stage | What you see in the app | What you decide |
|---|---|---|
| **1. Macro** | Market climate (Treasury yields, credit spreads, VIX volatility, index drawdowns) and indicative allocation bands for **new money** across strategies. | Which strategy has the best tailwind today and how much cash to keep. Macro never tells you to exit existing holdings. |
| **2. FAST** | Screened list of U.S. companies meeting strategy hygiene and mandate rules, with **Quality**, **Valuation**, and **Combined** scores (0–100) plus a gate label (*Automatic*, *Manual*, or *Blocked*). | Which candidates deserve deep study. *Automatic* marks default passes; *Manual* lets you inspect runners-up that still meet quality, data coverage, and 10-K cross-checks. |
| **3. DEEP** | Full research organized around **ten questions before investing**: business model, moat, market-implied expectations, risks and strengths, bear/base/bull value ranges, expected annual return, and monitoring rules. | Whether you understand the business, agree with the assumptions, and see an adequate margin of safety. |
| **4. Technical** | Current price vs. the **DEEP valuation ceiling**, support/resistance zones, weekly trend, upcoming earnings dates, and a **2-tranche entry map with expiry**. | When to enter and how to stage your capital without ever paying above the DEEP ceiling. |
| **5. Watchlist & Portfolio** | **Watchlist** tracks FAST+DEEP studied companies waiting for price. **Portfolio** records real broker trades (requiring FAST + DEEP + Technical for studied holdings, plus a separate section for unstudied external positions). | Which names to watch for a better price and which real broker trades to log. Adding to Portfolio is gated when price exceeds the DEEP ceiling. |
| **6. Monitoring** | **General Update** (zero LLM) refreshes prices, FX, technical tranche alerts, new SEC filings, insider trades (Form 4 / 13D), headlines, and quarterly rule/milestone checks. | Whether a move is just price noise or whether an objective event justifies clicking **Review DEEP**. |
| **7. Exit** | Clear alerts separating **business deterioration** (mandate loss or broken thesis rules) from **price overextension** (extreme valuation paired with weekly technical weakness). | Whether the original reason for holding remains valid or it is time to trim or close. Logging an exit asks for a Journal reason so you can review past decisions. |

---

## How DEEP and Technical Connect

To ensure fundamental and technical signals never contradict each other, DEEP scenarios automatically define hard boundaries for the technical plan:

- **Maximum acceptable price (DEEP ceiling):** the lower of the lower bound of the base scenario and the probability-weighted value. The technical plan will **never** propose opening a tranche, averaging down, or pyramiding above this ceiling.
- **Attractive range:** from the midpoint of the bear scenario up to 80% of the probability-weighted value (never above the ceiling).
- **2-tranche entry plan with expiry:** by default, entries split **50% / 50%** of target position weight with a strategy-specific expiry window (**4 weeks** in *Compounders*, **8 weeks** in *Value* and *Small Caps*) so cash does not sit idle indefinitely. Under Macro *Tension* or *Panic* (if enabled in Settings) or extreme falling-knife volatility (`52w drawdown ≤ −30%` and `ATR ≥ 2.7%`), entries shift to **3 prudent tranches (`34% / 33% / 33%`, 4 & 8 weeks)**.
- **2-step technical exit:** when a position triggers overextension criteria, the technical plan outlines two disciplined exit steps linked to weekly trend levels (`SMA 30w/50w` `50/50` in *Compounders*; `SMA 20w/40w` `60/40` in *Small Caps*).

---

## Discipline Rules: Averaging Down, Pyramiding, and Double Confirmation

### Averaging down
- **Intact thesis (Level 0):** allowed at valid support zones below the DEEP ceiling.
- **Intact thesis with mild caution (Level 1):** allowed in prudent tranche mode below the DEEP ceiling.
- **Weakened thesis (Level 1) or broken thesis (Level ≥ 2), or pending DEEP review:** averaging down and opening new tranches are **blocked** until the review confirms business health.

### Pyramiding (adding on strength)
Enabled only when **all three** hold simultaneously:
1. Fundamental confirmation: **reinforced** thesis (milestones met) and alert **Level 0**.
2. Technical confirmation: healthy uptrend or range without extreme overextension.
3. Price still **below the DEEP ceiling** with room under your target position weight.

### Cross-group double confirmation
Every DEEP analysis tracks company-specific metrics split into two groups: **Demand** and **Profitability/Cash**.

- Breaking **one group** triggers a caution alert and sets the thesis to *weakened* (pausing averaging down without forcing a premature exit).
- Breaking **both Demand and Profitability/Cash** simultaneously (**cross-group double confirmation**) escalates to **Level 3 (`broken thesis`)**—or **Level 4** when combined with missed milestones or consecutive quarters below the bear path.

---

## Multi-Strategy Companies

A company can pass FAST and hold DEEP + Technical records under **more than one strategy** at the same time:

- The **360° Company View** lets you switch strategies cleanly at the top without mixing valuations or monitoring rules.
- In **Portfolio**, however, only **one open position per company** is allowed, assigned to a single dominant strategy that governs position weight and exit criteria.
