# LLM Assistant vs Mechanical Mode

Honey Money runs in two modes—and you can switch between them at any time under **Settings**:

- **With your subscription LLM assistant** (no paid per-token API keys)
- **Pure Mechanical mode** (100% deterministic Python, zero LLM calls)

---

## Subscription LLM Mode (Zero Paid API Keys)

Honey Money never asks for paid API keys. When an analysis needs qualitative reading, the app writes structured prompts to a local queue and invokes your already-installed subscription CLI in the background:

- **Codex** (ChatGPT subscription)
- **Antigravity** (Google subscription)
- **Claude Code** (Claude subscription)

### Clear separation of responsibilities
- **What the LLM does:** reads real SEC filings (10-K, 10-Q, 8-K) and context headlines, extracts facts with **verified verbatim quotes**, writes the 10-question DEEP report in your selected language (**English or Spanish**), builds thesis and antithesis arguments, flags qualitative risks (customer concentration, patent cliffs, management turnover), and proposes reasoned growth and margin assumptions.
- **Python calculations.** The application computes discounted cash flows, reverse DCF, probabilities, technical plans, portfolio metrics and monitoring triggers from accepted inputs. Review the assumptions and their effect on the range.

---

## Checking sources in a DEEP report

Python checks that a quotation appears in the passage the assistant read and checks structured figures against their units and scale. A quotation can support only part of a statement. If you see **“Review citations”**, open the source and check the company, period, column and units. A table may give its scale only in the heading. The warning can also indicate an incomplete quotation.

**“Incomplete reading”** identifies documents or sections with insufficient evidence. **“No verified document evidence”** means the report contains no verified facts or data from filings. Numerical signals remain available. Issues such as customer concentration and litigation still need checking. For older reports, the app warns when neither the thesis nor the counterargument cites documentary evidence. These warnings leave the saved analysis unchanged.

Before the thesis, the app counts by filing, section and chunk what the assistant returned and what passed the checks. If a needed section (business, risks, MD&A, 8-K body or earnings release) or the whole set has no verified facts, it asks for a **targeted re-read** of those chunks, with their table headers and a number of attempts set in the configuration. Chunks that are already valid are never asked again. If the re-read confirms, with a reason, that a chunk holds nothing relevant, it is declared as a gap without inventing a risk.

### Permission for new entries and add-ons

The report shows whether a new entry or add-on is allowed and what needs attention. Check the reason in Technical, Watchlist, alerts and New Money. If a review fails on newer financial statements, the previous report becomes a historical reference. A failed retry on the same statements can leave the existing report in force. You can still record a completed trade in Portfolio.

The engine looks for loans, customer funds, financial income and reconciliation items. The initial materiality threshold is **10% of trailing twelve-month revenue**. This configurable precaution has yet to be calibrated. When material financial activity is detected, DEEP retains the diagnosis and withholds the ceiling, no-growth value and entry permission. It displays the issuer’s reconciliation when available. The issuer’s adjusted cash flow may include financing.

### Where each figure comes from

In the DEEP tab of the 360° view, “Provenance of each figure by question” separates the signals computed by Python (value, date, unit and formula), the document citations (filing, section, date, heading, context and link) and the pending questions. In Scenarios you will see which assumption moves the ceiling most, which data would contrast it, the effect of missing or prorated items, the plausibility review (proposed figure, figure in force and reason) and, in a collapsible block, “What the price discounts”. A one-off only adjusts the starting margin when its quote proves a cash payment in the period; otherwise it is shown as a sensitivity with a zero adjustment.

Resuming a task reuses valid answers to identical requests. Switching languages changes the instructions and may require another reading. A forced review keeps the completed report available while the new one is in progress. If the assistant executable is missing, the request stays pending.

---

## Mechanical Mode (Zero LLM)

When you turn off LLM mode in **Settings**:

- **Strategy Lab, FAST, Portfolio, Watchlist, New Money Assistant, Calendar, News, and General Update** work identically because they never use an LLM.
- **Macro and Technical** compute every quantitative metric, alert level, allocation band, and 2-tranche plan normally, simply omitting the narrative commentary block.
- **DEEP in Mechanical mode:** computes all financial signals, red flags, and strengths, and uses the calibrated growth and `FCF − SBC` margin model (P25, P50 and P75) when available. It falls back to historical base rates when possible. Python computes probabilities and the DCF. The full three-way comparison requires document analysis.

### Understanding the "Mechanical · low reliability" badge
Mechanical DEEP analyses always carry a **low reliability** badge because quantitative models cannot read footnotes, assess competitive disruption, spot patent expiries, or judge management execution. Use mechanical scores as a fast quantitative baseline—not as a substitute for reading the business.

---

## Switching Modes Mid-Workflow

- **LLM → Mechanical:** existing LLM DEEP reports remain intact and numeric monitoring continues running; any mid-flight LLM job pauses cleanly without downgrading.
- **Mechanical → LLM:** any active mechanical report displays a **Review DEEP with LLM** button in the 360° Company View.
- **Precedence rule:** fresher financial periods always win; for the same financial period, an LLM-backed analysis always takes precedence over a mechanical one while keeping full history.
