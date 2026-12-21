# Recommended Routines

Honey Money is built so you do not have to watch markets every day. Calm weeks take 5–10 minutes on the weekend; volatile weeks follow a clear, disciplined checklist.

---

## Routine 1: Normal Week (5–10 Minutes on the Weekend)

1. **Open the app and let the startup refresh finish.**
   - Honey Money automatically runs a zero-LLM **General Update** (Macro + followed companies) in the background when launched.
2. **Scan Home (`/`) in two quick passes:**
   - Under **Needs Your Attention**, separate price moves and context headlines from actionable items like **Review DEEP** or dividend confirmations.
   - Check **Since Your Last Review** and click *Mark as reviewed* when done.
3. **Check Portfolio and Watchlist:**
   - In **Portfolio**, verify position concentration (amber alert at **12%**, red at **15%**; sector alert at **35%**) and check for active deterioration or overextension signals.
   - In **Watchlist**, spot studied companies approaching or trading below their DEEP ceiling.
4. **Check Next 15 Days / Calendar:**
   - See upcoming earnings (distinguishing *Confirmed* vs. *Estimated* dates), dividends, and DEEP milestones.
5. **Explore new ideas only when you want to:**
   - Check **Macro** allocation guidance and open **FAST** or **Strategy Lab** (`/lab`). Home will also suggest refreshing FAST when the Macro regime shifts or earnings season closes.
6. **Exit cleanly** via **Close app** in the sidebar (or close all browser tabs to auto-shutdown cleanly).

---

## Routine 2: Volatile Market Weeks (High VIX / Broad Selloffs)

1. **Check the Macro Alert Level:**
   - **Level 1 · Watch:** `VIX ≥ 22`, sharp HY credit widening, or index correction (`S&P 500 ≤ −10%`, `Nasdaq-100 ≤ −15%`, `Russell 2000 ≤ −10%`). Standard **50% / 50%** tranches stay active.
   - **Level 2 · Tension:** `VIX ≥ 28`, inverted volatility curve (`VIX/VIX3M ≥ 1.02`), or credit stress with index drawdown. If enabled in Settings, entries automatically shift to **3 prudent tranches (`34% / 33% / 33%`)**.
   - **Level 3 · Panic:** `VIX ≥ 40` or `S&P 500 ≤ −20%` with `VIX ≥ 28`. Use prudent tranches only on businesses with intact theses.
2. **Separate market selloffs from broken theses:**
   - Open the **360° Company View**: never average down on a weakened (`Level 1` with rule breach) or broken (`Level ≥ 2`) thesis.
3. **Evaluate cash in New Money Assistant (`/allocate`):**
   - Enter your available EUR or USD amount. The assistant ranks eligible companies (intact thesis, price under DEEP ceiling, weight room available) by live expected annual return, surfacing concentration, sector, and correlation warnings (`≥ 0.70` / `0.85`). Holding cash is always valid when nothing clears your criteria.
4. **Confirm Technical levels before placing broker orders:**
   - Review the **Technical** tab for the DEEP ceiling, 2-tranche support zones, expiry window, and 5-day earnings pause, then log executed trades in **Portfolio**.
   - Only executed trades can be logged (no future dates). To fix a mistake, **void** the trade: Honey Money refuses to void a buy or log a back-dated sale when a later sale would be left without shares, and refuses to reopen a closed position while another one of the same company is open. If you pay with more cash than you declared, the difference counts as new money.
   - A dividend you record by hand replaces the automatic one with the same ex-date, even if you had already confirmed it: that is how you correct the amount without counting it twice. Without that day's EUR/USD rate, the rate of your last trade in the company is used, never parity.
   - When confirming a dividend, the «Add … net to cash» box starts unticked: your declared cash only changes if you tick it, and repeating, correcting or dismissing the dividend adjusts it once. A sale states whether its net euros add to your cash or stay outside it, and a trade dated before others already recorded is flagged.
   - Amounts accept a decimal comma or point (`12,5` or `12.5`; `1.234,56` or `1,234.56`). An ambiguous amount such as `1.234` is refused, showing both possible readings.
   - A default commission an earlier version saved in dollars is still applied in dollars until you confirm your euro preference in **Settings**; the page explains the change and shows the equivalent. Commissions already recorded do not change.
   - **Technical**, alerts and **New Money** state what decides each plan today (with its figure and date), the cause of a pause, the next unlock and how far the weekly close is from the plan's averages.
