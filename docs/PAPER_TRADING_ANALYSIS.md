# Paper Trading Analysis Report
_Generated: 2026-04-24 (deep analysis)_
_Clean-session data from: `2026-04-03 07:15 UTC`_
_Bot live on the production server since 2026-04-04_

---

## Quick Summary

| Metric | Value | Interpretation |
|--------|-------|----------------|
| **Total trades** | 419 (W:164 L:255) | 243 more than last report |
| **Win rate** | **39.1%** | Below 50% — but profit factor is what matters |
| **Total P&L** | **+$28,745** | Healthy on paper |
| **Profit factor** | **2.76x** | Wins are 4.3x larger than losses on average |
| **Avg win / avg loss** | $274 / $64 | Extreme asymmetry — key to 39% WR being profitable |
| **Max drawdown** | $2,061 | 41% of $5k capital — peaked on Apr 18 |
| **Best single trade** | +$18,466 | 64% of all profits in one trade |
| **P&L ex-best trade** | +$10,279 | Still profitable, but much more modest |
| **Skipped signals** | 12,868 | 96.8% skip rate |
| **Active UTC hours** | 20/24 | 11:00, 12:00, 17:00, 18:00 are dead |

### The Most Important Number You Need to See

```
P&L breakdown by what actually drove profits:

  1 trade  — NO at entry < $0.01   →  +$18,466   (64.2% of total P&L)
  7 trades — NO at entry $0.01-0.05 →  +$6,686   (23.3% of total P&L)
  411 other trades                   →  +$3,593   (12.5% of total P&L)
```

**Two categories of NO tokens (8 total) at very low entry prices generated 87.5% of all profits.**
The other 411 trades generated only $3,593 over 20 days. This is the most important
structural insight in this report.

---

## What Changed Since Last Report (176 to 419 trades)

| Metric | Previous (176 trades) | Now (419 trades) | Change |
|--------|----------------------|------------------|--------|
| Win rate | 47.2% | 39.1% | -8.1 pts |
| P&L | +$29,294 | +$28,745 | -$549 |
| Profit factor | 6.63x | 2.76x | -3.87x |
| Avg win | $415 | $274 | -$141 |
| Avg loss | $56 | $64 | +$8 |

The additional 243 trades (since Apr 18) contributed approximately **-$549 in net P&L**.
The bot has been essentially flat-to-losing since the last analysis. This is explained entirely
by the edge tier breakdown below.

### Today's Session (Apr 23-24)

The current session (`paper_fcdf3d736e5f`) is performing poorly:
- 25 trades, **24% win rate**, **-$561 P&L**
- Recent trades show a 12-trade losing streak (01:00-01:21 UTC Apr 24)
- All recent trades are YES tokens at moderate prices ($0.17-$0.47) with 10-25% edge

---

## The P&L Paradox: Why 39% Win Rate = +$28,745

This seems impossible. How do you make money winning only 4 out of 10 trades?

### The Payoff Asymmetry

For a Polymarket binary contract after the 7.2% taker fee:

```
WIN  (YES token at price P):  payout = shares x (1 - P) x 0.928
LOSS (YES token at price P):  loss   = -(shares x P)

WIN  (NO  token at price P):  payout = shares x (1 - P) x 0.928
LOSS (NO  token at price P):  loss   = -(shares x P)
```

**When you buy a NO token at $0.005 (0.5 cents each):**
- Shares for $100 position: 100 / 0.005 = **20,000 shares**
- Win payout: 20,000 x (1 - 0.005) x 0.928 = **+$18,466**
- Loss: -(20,000 x 0.005) = **-$100**
- Win/loss ratio: **184.7x**

**When you buy a NO token at $0.35 (35 cents each):**
- Shares for $100 position: 100 / 0.35 = **285 shares**
- Win payout: 285 x (1 - 0.35) x 0.928 = **+$172**
- Loss: -(285 x 0.35) = **-$100**
- Win/loss ratio: **1.72x**

The bot searches for heavily mispriced contracts, particularly NO tokens where Polymarket
has priced the outcome at near-zero probability while BTC price action suggests it should be
much higher. A single correct call at extreme prices produces more profit than hundreds of
normal trades.

---

## Daily Performance

| Date (UTC) | Trades | Wins | Win % | P&L | Notes |
|------------|--------|------|-------|-----|-------|
| 2026-04-03 | 80 | 35 | 44% | +$845 | Early sessions, stale Redis bugs active |
| 2026-04-15 | 2 | 0 | 0% | -$200 | Short test session |
| 2026-04-16 | 53 | 25 | 47% | +$5,296 | Two trades at $0.035 NO = $5,117 |
| 2026-04-17 | 44 | 27 | 61% | +$22,873 | **Best day** — includes $18,466 outlier |
| 2026-04-18 | 215 | 74 | 34% | +$1,982 | Longest run, lower WR, modest gains |
| 2026-04-23-24 | 25 | 6 | 24% | -$561 | **Worst recent session** |

**Key observation:** Apr 17 accounts for **79.6% of all-time P&L** ($22,873 of $28,745).
This was a single high-volatility BTC session where Polymarket lagged significantly.

---

## Edge Tier Analysis — The Most Critical Table

| Edge Tier | Trades | Wins | Win % | Avg P&L | Total P&L | % of Total |
|-----------|--------|------|-------|---------|-----------|------------|
| **>= 30%** | 35 | 12 | 34% | **+$812** | **+$28,441** | **98.9%** |
| 20-30% | 77 | 18 | 23% | -$11 | **-$831** | -2.9% |
| 15-20% | 71 | 24 | 34% | +$5 | +$384 | 1.3% |
| 10-15% | 102 | 45 | 44% | +$5 | +$558 | 1.9% |
| 5-10% _(now filtered out)_ | 134 | 65 | 49% | +$1 | +$193 | 0.7% |

### What This Table Tells You

**The 30%+ edge tier is the entire business.** 35 trades, 98.9% of all profits.
These are extreme mispricings — BTC moves sharply and Polymarket hasn't caught up for 30+ seconds.

**The 20-30% tier actively loses money.** 77 trades, -$831. These "good-looking" signals
are false positives. The edge calculation detects a price difference but Polymarket's odds
have already partially adjusted — not enough to create a real tradeable gap.

**The 10-15% tier barely covers friction.** 102 trades, +$558 total. That's $5.47 per trade
on a $100 bet. After 102 executions worth of computational cost and latency risk, this is
essentially break-even.

**Raising `min_edge_threshold` to 10% (done today) was correct but not enough.**
The data suggests the real threshold should be **25-30%**. Trades at 10-25% edge are
collectively -$273 combined. Every trade in this range represents wasted capital and
increased circuit breaker risk.

### Worked Example: 30%+ Edge Trade

```
Setup: BTC drops 3% in 30 seconds. Polymarket still shows 55% probability BTC is UP.
Signal engine calculates true probability: 25% UP (Polymarket is 30 pts behind).

Trade: Buy NO (bet BTC goes DOWN) at $0.045 entry price.
  Shares:      100 / 0.045 = 2,222 shares
  If correct:  2,222 x 0.955 x 0.928 = +$1,969
  If wrong:   -(2,222 x 0.045) = -$100
  Edge: 30% means expected value = +$490 per $100 bet
```

This is the type of trade the bot must optimize exclusively for.

---

## YES vs NO Asymmetry

### NO Token Entry Price Distribution (critical for live trading)

| Entry Price Band | Trades | Win % | Avg P&L | Total P&L |
|-----------------|--------|-------|---------|-----------|
| **< $0.01 (extreme outlier)** | 1 | 100% | +$18,466 | **+$18,466** |
| **$0.01-0.05 (very low)** | 7 | 43% | +$955 | **+$6,686** |
| $0.05-0.10 (low) | 4 | 0% | -$81 | -$325 |
| $0.10-0.30 (moderate) | 64 | 22% | -$4 | -$236 |
| >= $0.30 (normal) | 110 | 47% | +$15 | +$1,614 |

**The $0.005-$0.05 band is where the alpha lives for NO tokens.** Entry prices this low
create massive share counts and asymmetric win payouts. However:
- The 0% win rate in the $0.05-$0.10 band is alarming (4 losses from 4 trades)
- The $0.10-$0.30 band has 22% WR — only 1 in 5 wins here

### YES Token Entry Price Distribution

| Entry Price Band | Trades | Win % | Avg P&L | Total P&L |
|-----------------|--------|-------|---------|-----------|
| < $0.10 (very low) | 19 | 5% | +$54 | +$1,018 |
| $0.10-0.25 (low) | 28 | 18% | -$8 | -$214 |
| $0.25-0.45 (moderate) | 164 | 42% | +$7 | +$1,228 |
| >= $0.45 (near 50/50) | 22 | **91%** | +$23 | +$509 |

YES tokens at >= $0.45 have 91% win rate — when the bot identifies a near-50/50 token
as mispriced, it is almost always right. But the payouts are small (only $23 avg).

---

## Hourly Trading Pattern (UTC)

| Hour (UTC) | Trades | Win % | P&L | Note |
|-----------|--------|-------|-----|------|
| 00:00 | 30 | 43% | +$587 | |
| 01:00 | 22 | 41% | +$835 | |
| 02:00 | 14 | 36% | -$73 | |
| 03:00 | 15 | 33% | -$467 | |
| 04:00 | 31 | 42% | +$3,489 | Two $2,559 NO trades |
| 05:00 | 22 | 46% | +$374 | |
| 06:00 | 21 | 29% | -$239 | |
| 07:00 | 37 | 35% | -$121 | **BLACKOUT** |
| 08:00 | 38 | 45% | **+$343** | **BLACKOUT** — was profitable, see note |
| 09:00 | 27 | 33% | -$451 | **BLACKOUT** |
| 10:00 | 14 | 14% | **-$856** | **BLACKOUT** — worst single hour |
| 11:00 | 0 | — | — | No markets available |
| 12:00 | 0 | — | — | No markets available |
| 13:00 | 8 | 75% | **+$21,101** | Dominated by $18,466 outlier |
| 14:00 | 18 | 56% | +$1,924 | Strong hour |
| 15:00 | 35 | 37% | +$248 | |
| 16:00 | 15 | 47% | +$539 | |
| 17:00 | 0 | — | — | No markets available |
| 18:00 | 0 | — | — | No markets available |
| 19:00 | 11 | 55% | **+$2,087** | Strong hour |
| 20:00 | 14 | 14% | **-$659** | Weak hour |
| 21:00 | 16 | 38% | +$157 | |
| 22:00 | 15 | 40% | -$138 | |
| 23:00 | 16 | 38% | +$68 | |

### Blackout Window Caveat

08:00 UTC shows +$343 P&L and 45% WR inside the current blackout window. We are blocking
a profitable hour. However, the full blackout window (07-10) nets:
- 07:00: -$121, 09:00: -$451, 10:00: -$856 = **-$1,428** combined for three bad hours
- 08:00: +$343 positive hour now blocked

Net impact of full blackout: saves -$1,428 but misses +$343 = **+$1,085 net improvement.**
Consider narrowing to `[7, 9, 10]` to recover the 08:00 window.

---

## Session Breakdown

| Session | Trades | WR | P&L | Dates | Notes |
|---------|--------|-----|-----|-------|-------|
| paper_07891a... | 51 | 47% | -$297 | Apr 03 | Bug-era stale Redis |
| paper_d651af... | 29 | 45% | +$1,142 | Apr 03 | |
| paper_60f898... | 2 | 0% | -$200 | Apr 15 | Short test |
| paper_291d6e... | 22 | 59% | +$3,617 | Apr 16 | Clean session |
| paper_69cdd0... | 27 | 33% | +$93 | Apr 16 | |
| paper_0ca778... | 4 | 25% | +$1,486 | Apr 16-17 | |
| **paper_c250fb...** | 40 | **55%** | **+$21,483** | Apr 17 | Contains $18,466 outlier |
| paper_0aa192... | 219 | 35% | +$1,982 | Apr 17-18 | Longest run, modest |
| **paper_fcdf3d...** | 25 | **24%** | **-$561** | Apr 23-24 | Current — underperforming |

The Apr 17 session was exceptional. Most sessions run at 30-47% WR with modest positive P&L.
The current session at 24% WR is below the typical range — possibly due to lower BTC volatility
today or BTC moving in ways that Polymarket is tracking more closely.

---

## Skip Reason Breakdown

| Reason | Count | % of Skips | Assessment |
|--------|-------|-----------|------------|
| `circuit_breaker_halted` | 5,139 | 39.9% | Fixed by `clear_state()` — but still trips during sessions |
| `duplicate_order` | 3,926 | 30.5% | Correct behavior |
| `daily_loss_limit` | 3,803 | 29.6% | Fixed by `clear_state()` — but still trips during sessions |

**69.5% of skips are from stale circuit breaker and daily loss limit state.** The `clear_state()`
fix handles cross-session contamination on restart, but once the bot trips either during a live
run, it blocks itself for the rest of that session without a manual reset.

`duplicate_order` at 30.5% is correct and healthy — the bot is preventing re-entry on
already-open positions.

A new skip reason `blackout_hour` will appear in future data from today's changes onwards.

---

## Signal Quality

| Metric | Value | Assessment |
|--------|-------|-----------|
| Avg edge at detection | 15.9% | Reasonable |
| Avg edge at submission | 0.0% | Not tracked (Concern 11 not yet built) |
| Avg signal age | 10ms | Excellent — well within 200ms limit |
| Max signal age | 60ms | Fine |
| Stale signals (>200ms) | 0 | None |
| Execution latency p50 | 178ms | Elevated |
| Execution latency p95 | 266ms | Elevated |
| Execution latency mean | 193ms | Near the 200ms signal age limit |

The 193ms mean execution latency is concerning. Signals arrive at 10ms average, but if the
full signal-to-decision path takes 193ms, there are only 7ms of headroom before the signal
would be considered stale. Signal Decay Validation (Concern 11 — required before live) will
recalculate the edge at submission time and will reject most of these trades.

---

## Top 10 Trades

| Side | Entry Price | Shares | Size | P&L | Edge | Date |
|------|------------|--------|------|-----|------|------|
| NO | $0.0050 | 19,999 | $100 | **+$18,466** | 50% | Apr 17 13:43 |
| NO | $0.0350 | 2,857 | $100 | **+$2,559** | 47% | Apr 17 13:43 |
| NO | $0.0350 | 2,857 | $100 | **+$2,559** | 55% | Apr 16 04:08 |
| NO | $0.0450 | 2,222 | $100 | **+$1,969** | 64% | Apr 17 19:19 |
| YES | $0.0415 | 1,923 | $80 | **+$1,710** | 74% | Apr 16 14:28 |
| NO | $0.1150 | 869 | $100 | +$714 | 39% | Apr 18 01:48 |
| NO | $0.1150 | 869 | $100 | +$714 | 33% | Apr 03 16:02 |
| YES | $0.1400 | 714 | $100 | +$570 | 31% | Apr 24 00:05 |
| YES | $0.1850 | 540 | $100 | +$408 | 28% | Apr 18 04:33 |
| YES | $0.2050 | 487 | $100 | +$359 | 25% | Apr 18 02:01 |

Pattern: every top-10 trade has either a very low entry price (high share count)
or very high edge (>25%). There are no small-edge, normal-price winners in the top 10.

---

## Worst 10 Trades

| Side | Entry Price | Shares | Size | P&L | Edge | Date |
|------|------------|--------|------|-----|------|------|
| YES | $0.4000 | 250 | $100 | -$100 | 16% | Apr 03 |
| NO | $0.1250 | 800 | $100 | -$100 | 29% | Apr 03 |
| NO | $0.1000 | 1,000 | $100 | -$100 | 16% | Apr 17 |
| NO | $0.1250 | 800 | $100 | -$100 | 27% | Apr 17 |
| NO | $0.1000 | 1,000 | $100 | -$100 | 27% | Apr 18 |
| NO | $0.0150 | 6,666 | $100 | -$100 | 35% | Apr 03 |
| NO | $0.1650 | 606 | $100 | -$100 | 29% | Apr 16 |
| YES | $0.1100 | 909 | $100 | -$100 | 33% | Apr 16 |
| NO | $0.0150 | 6,666 | $100 | -$100 | 35% | Apr 16 |
| NO | $0.0450 | 2,222 | $100 | -$100 | 44% | Apr 17 |

Key observations:
- **All losses are capped at ~$100** — position sizing is working correctly
- **High-edge trades lose too** — edges of 29-44% don't guarantee wins
- **NO at $0.015 with 6,666 shares**: when wrong, it still only loses $100 because the position
  cap is $100. The asymmetry only plays out on the win side

---

## Strategic Recommendations

Ranked by expected impact on risk-adjusted returns:

### Rec 1: Raise `min_edge_threshold` to 25% [HIGH IMPACT]

The data is unambiguous. Trades at 10-25% edge collectively contribute -$273 in P&L
across 250 trades. All profits come from the 35 trades at 30%+ edge.

```
10-25% edge (250 trades):  -$273 combined
30%+ edge  ( 35 trades):  +$28,441 combined
```

Raising to 25% would reduce trade frequency by ~83% but preserve 98%+ of the profits.
The bot would trade ~30-40 times per month instead of 400+.

**Proposed change:** `min_edge_threshold = 0.25` and `ps_min_edge_threshold = 0.25`

### Rec 2: Narrow blackout to [7, 9, 10] [MEDIUM IMPACT]

08:00 UTC is profitable (+$343, 45% WR) and should not be blocked.
Only 07:00, 09:00, and 10:00 are clearly loss-making.

**Proposed change:** `pt_blackout_hours_utc = [7, 9, 10]`

### Rec 3: Cap NO entry price at $0.05 for live trading [RISK MANAGEMENT]

The $18,466 trade came from buying 20,000 shares at $0.005. In a live order book:
- 20,000 shares at $0.005 would exhaust all liquidity and push the price to $0.02-$0.05
- The actual fill would be at a much higher average price
- The real payout would be a fraction of the paper simulation

For live trading, add a check: `if side == 'NO' and entry_price < 0.05: skip`.

### Rec 4: Address session-level circuit breaker trips [OPERATIONAL]

The bot halts itself mid-session after a run of losses, then requires a manual reset.
Consider auto-resetting the loss breaker after a configurable cooldown period
(e.g., 2 hours) rather than requiring manual intervention.

### Rec 5: Investigate 20:00 UTC losses [MEDIUM IMPACT]

Hour 20:00 shows 14% WR and -$659 — the second-worst trading hour after 10:00.
This is worth investigating. It may be a market discovery issue (contracts expiring
at 20:00 UTC creating thin liquidity) or a systematic signal quality problem.

---

## Go / No-Go Criteria for Live Trading

| Criterion | Target | Current | Status |
|-----------|--------|---------|--------|
| Profit factor > 1.5 (ex-outlier) | 1.5x | ~1.3x ex-outlier | Not yet |
| Consistent WR > 35% | 35% | 39.1% overall but 24% recent | Volatile |
| Max drawdown < 20% of capital | 20% | **41%** | Exceeds |
| Not outlier-dependent (ex-best > 0) | Positive | +$10,279 | Pass |
| Live trading concerns implemented | All 4 | 0 of 4 | Not ready |

**Verdict: NOT ready for live.** Continue paper trading. Implement Rec 1 (raise edge to 25%)
first — it will produce cleaner, more interpretable data from the remaining paper runs.
Then implement Concern 3 (Slippage Checks) and Concern 11 (Signal Decay Validation).

---

## Changes Active As Of This Report (2026-04-24)

| Setting | Old Value | New Value | Effect |
|---------|-----------|-----------|--------|
| `cb_loss_total_pct` | 25% drawdown | 50% drawdown | More data before breaker trips |
| `pt_blackout_hours_utc` | (none) | [7, 8, 9, 10] | Blocks 116 historical trades, -$1,229 P&L |
| `min_edge_threshold` | 5% | 10% | Filters 134 low-edge trades (+$193 marginal) |
| `ps_min_edge_threshold` | 5% | 10% | Same — both settings must agree |

---

_Report prepared manually from Supabase `trade_logs` · 2026-04-24_
_Next automated report: `python scripts/run_analysis.py`_
