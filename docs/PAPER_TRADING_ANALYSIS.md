# Paper Trading Analysis Report

_Generated: 2026-04-17 19:21 UTC_  
_Clean-session data from: `2026-04-03 07:15 UTC`_  
_This report is annotated with explanations and worked examples to support strategic review._

---

## Table of Contents

1. [Quick Summary](#1-quick-summary)
2. [The P&L Paradox Explained](#2-the-pl-paradox-explained)
3. [Daily Performance](#3-daily-performance)
4. [Hourly Patterns](#4-hourly-patterns)
5. [Win Rate by Edge Tier](#5-win-rate-by-edge-tier)
6. [YES vs NO Asymmetry](#6-yes-vs-no-asymmetry)
7. [Position Size Buckets](#7-position-size-buckets)
8. [Skip Reasons — Biggest Bottleneck](#8-skip-reasons--biggest-bottleneck)
9. [Signal Quality](#9-signal-quality)
10. [Execution Latency](#10-execution-latency)
11. [Strategic Recommendations](#11-strategic-recommendations)

---

## 1. Quick Summary

| Metric | Value | What it means |
|---|---|---|
| Completed trades | **176** | Positions opened and resolved |
| Win rate | **47.2%** | 83 wins, 93 losses — below 50% |
| Total P&L | **$+29,293.96** | On $5,000 starting capital = +586% paper return |
| Profit factor | **6.63x** | Every $1 lost was offset by $6.63 in wins |
| Avg win | **$415.58** | Average winning trade payout |
| Avg loss | **$55.91** | Average losing trade payout |
| Best single trade | **$+18,466.28** | One trade on Apr 17 |
| Signals skipped | **10,397** | 98.3% of all signals were blocked before trading |
| Active UTC hours | **12/24** | Markets only exist half the day |

**The headline:** The bot loses more trades than it wins (47.2%), but when it wins, it wins very large, and when it loses, it loses small. This is a classic asymmetric payoff structure — the same logic as an options strategy.

---

## 2. The P&L Paradox Explained

**Why does a 47% win rate produce a +586% return?**

The key is the _size_ of wins vs losses, not how often you win.

### The math

```
Gross profit:  $34,493  (83 wins × avg $415.58 each)
Gross loss:     $5,199  (93 losses × avg $55.91 each)
Net P&L:       $29,294

Profit factor = $34,493 / $5,199 = 6.63x
```

Even if the bot had a 30% win rate, it would still be profitable here, because each win pays out ~7.4× what each loss costs.

### Why wins are so large: the payoff formula

This bot buys binary outcome tokens on Polymarket. The contract pays either $1.00 (win) or $0.00 (loss). The payout depends on what price you paid:

```
WIN P&L  = shares × (1.00 - entry_price) × (1 - 0.072 taker fee)
LOSS P&L = shares × entry_price × -1
```

**Example — a $100 position at a high-confidence NO signal:**

Suppose Polymarket thinks BTC will go UP in the next 5 minutes with 99.5% probability. The NO token (betting BTC goes DOWN) costs only $0.005 per share.

```
Position size: $100
Entry price:   $0.005  (NO token, 0.5 cents each)
Shares bought: $100 / $0.005 = 20,000 shares

If NO wins (BTC drops):
  P&L = 20,000 × (1.00 - 0.005) × 0.928 = +$18,470

If NO loses (BTC rises):
  P&L = 20,000 × 0.005 × -1 = -$100
```

That is: **you risk $100 to potentially win $18,470.** This explains the $18,466.28 best trade. The bot found a moment where Polymarket had BTC priced as a near-certainty to go up, the Binance signal said otherwise, and the bot bet $100 on NO — and was right.

### The critical caveat for live trading

This payoff only works in **paper trading**, where orders fill instantly at any price. In live trading:
- 20,000 shares at $0.005 may not exist in the order book
- Even partial fills would be at worse prices, reducing the payout dramatically
- Gas fees on Polygon would eat into tiny-priced positions

**The $18,466 trade would likely be worth far less (or impossible to fill) in live trading.** This is the single most important live-trading risk to address.

---

## 3. Daily Performance

| Date (UTC) | Trades | Wins | Win % | P&L | Notes |
|---|---|---|---|---|---|
| 2026-04-03 | 80 | 37 | 46% | $+845.24 | First clean session, bot running well |
| 2026-04-15 | 2 | 0 | 0% | $-199.81 | Breaker tripped after 2 losses, halted all day |
| 2026-04-16 | 51 | 23 | 45% | $+5,320.83 | Recovered, included a $1,610 NO win |
| 2026-04-17 | 43 | 23 | 53% | $+23,327.69 | $18,466 single trade dominates |

**Apr 17 dominates:** 79% of all profit came from a single day, and one trade on that day ($18,466) was 63% of all profit ever. This is extreme concentration.

**Apr 15 is instructive:** Two trades, both losses, daily loss limit triggered, bot halted for the rest of the day. This is the exact bug we fixed (daily_pnl Redis key had a stale value from the previous session). Those 2 losses were only -$100 each — the halt was caused by the stale key, not actual bad performance.

---

## 4. Hourly Patterns

_UTC hour-of-day, aggregated across all 4 days. Only hours with any trades shown in detail._

| Hour (UTC) | Trades | Win % | P&L | Verdict |
|---|---|---|---|---|
| 04:00 | 15 | **60%** | $+3,469.67 | ✅ Best consistent hour |
| 05:00 | 7 | 57% | $+147.37 | ✅ Solid |
| 06:00 | 6 | 67% | $+218.83 | ✅ Good (small sample) |
| 07:00 | 26 | 35% | **$-334.56** | ⚠️ Worst by win rate |
| 08:00 | 23 | 52% | $+532.39 | ✅ Acceptable |
| 09:00 | 15 | 40% | **$-307.26** | ⚠️ Loss-making |
| 10:00 | 10 | **20%** | **$-512.92** | 🚫 Worst hour |
| 13:00 | 8 | 75% | **$+21,101.03** | ⚠️ Outlier (see below) |
| 14:00 | 18 | 56% | $+1,923.52 | ✅ Strong |
| 15:00 | 32 | 41% | $+547.94 | ✅ Acceptable |
| 16:00 | 15 | 47% | $+538.73 | ✅ Slight positive |
| 19:00 | 1 | 100% | $+1,969.23 | ⚠️ Outlier (1 trade) |

**Zero-trade hours (12 of 24):** `00:00–03:00, 11:00–12:00, 17:00–18:00, 20:00–23:00`  
These hours have no BTC Up/Down markets available on Polymarket. Nothing to trade.

### The 13:00 UTC outlier

The $21,101 at 13:00 is almost entirely the $18,466 best trade. This is a single contract where Polymarket priced BTC near-certainly going UP, the bot detected a DOWN signal, and bought NO at $0.005. **One lucky trade should not influence strategy.** At 8 total trades in that hour across all days, this is not a statistically meaningful window.

### The 07:00–10:00 problem

These four hours show consistently poor performance:
- 07:00: 35% win rate, -$334 total
- 09:00: 40% win rate, -$307 total
- 10:00: 20% win rate, -$513 total

**Why might this be?** These hours overlap with European market open (08:00–09:00 UTC is London open, 09:00–10:00 UTC is peak European activity). BTC volatility increases, but Polymarket pricing may adjust more quickly to incorporate news, narrowing the lag the bot exploits.

**Example — what a 10:00 UTC losing trade looks like:**
```
10:14 UTC: Binance BTC = $73,400 (up $200 in last 30s)
Signal engine: true_prob(UP) = 0.72
Polymarket:    market_prob  = 0.55 (lagging)
Edge detected: 72% - 55% = 17% → BUY YES

Outcome: BTC drops to $73,200 before 5m contract resolves
YES loses → P&L = -(shares × 0.55) = -$55
```

The signal was directionally correct at detection but BTC reversed within the 5-minute window. At 10:00 UTC, the market is more volatile and reversals are common.

---

## 5. Win Rate by Edge Tier

| Edge Tier | Trades | Win % | Avg P&L | Total P&L | Interpretation |
|---|---|---|---|---|---|
| **15%+ edge** | 60 | 40% | $+476.79 | **$+28,607** | Most of the money — low win rate, huge wins |
| **10–15% edge** | 42 | 48% | $+9.69 | $+407 | Break-even territory |
| **5–10% edge** | 74 | 53% | $+3.78 | $+280 | Highest win rate, smallest payouts |

This is the most counter-intuitive finding: **the highest-edge trades have the LOWEST win rate but make 98% of the profits.**

### Why does higher edge mean lower win rate?

High-edge signals come from extreme mispricings — when Polymarket's price is far from the true probability. These situations tend to occur when Polymarket has a very strong directional bias (e.g., 95% confident BTC will go UP). Because the entry price is so extreme, the payout is huge if correct.

**But:** Extreme mispricings also tend to attract contrarian signals that are more likely to be reversals or noise rather than genuine lag. The higher "edge" is partially an artifact of the extreme price rather than a more reliable signal.

**Example: High-edge (15%+) trade anatomy**

```
Binance: BTC up 0.8% in 60 seconds
Signal engine: true_prob(UP) = 0.78
Polymarket: market_prob(UP) = 0.30  ← extreme mispricing
Edge = 78% - 30% = 48%

Entry: BUY YES at $0.30 entry price
Shares: $100 / $0.30 = 333 shares

IF WIN: 333 × 0.70 × 0.928 = $216
IF LOSE: 333 × 0.30 = $100 lost

Payoff ratio: 2.16:1 (better than break-even at 31.6% win rate)
Actual win rate at 15%+ tier: 40% ✓ → profitable
```

**Example: Low-edge (5–10%) trade anatomy**

```
Binance: BTC up 0.1% in 60 seconds  
Signal engine: true_prob(UP) = 0.58
Polymarket: market_prob(UP) = 0.51
Edge = 58% - 51% = 7%

Entry: BUY YES at $0.51 entry price
Shares: $100 / $0.51 = 196 shares

IF WIN: 196 × 0.49 × 0.928 = $89
IF LOSE: 196 × 0.51 = $100 lost

Payoff ratio: 0.89:1 (need >53% win rate just to break even)
Actual win rate at 5–10% tier: 53% ✓ → barely profitable
```

**Conclusion:** Low-edge trades win more often but barely cover costs. High-edge trades win less often but each win is large. The current `min_edge_threshold = 0.05` (5%) is worth reviewing — 5–10% trades contribute almost nothing ($280 total on 74 trades).

---

## 6. YES vs NO Asymmetry

| Side | Trades | Win % | Avg P&L | Total P&L | % of profit |
|---|---|---|---|---|---|
| **NO** | 76 | 42% | $+345.44 | **$+26,253** | **90%** |
| **YES** | 100 | 51% | $+30.41 | $+3,041 | **10%** |

**NO positions generate 90% of profits despite having a lower win rate.** This is the most important strategic finding.

### Why NO positions are more profitable

The bot's strategy: Binance detects BTC moving up → calculate true probability of UP → compare to Polymarket.

**When the bot buys YES:** Polymarket is pricing BTC UP at, say, 40%, but the bot thinks it's actually 60%. Entry price is 40 cents → modest upside.

**When the bot buys NO:** Polymarket is pricing BTC UP at, say, 95%, but Binance is showing BTC heading DOWN. The NO token (betting DOWN) costs only 5 cents. Entry price is 5 cents → enormous upside if correct.

```
YES example (symmetric case):
  Polymarket prob:  0.40 → YES costs $0.40
  Bot true prob:    0.60
  Edge:             20%
  Shares ($100):    250
  Win payout:       250 × 0.60 × 0.928 = $139

NO example (asymmetric extreme):
  Polymarket prob:  0.95 → NO costs $0.05
  Bot true prob:    0.70 (DOWN likely)
  Edge:             70% - 5% = 65%
  Shares ($100):    2,000
  Win payout:       2,000 × 0.95 × 0.928 = $1,763
```

The NO payout is 12× larger for the same $100 bet. This is why NO positions dominate despite winning less often — when Polymarket is near-certain about UP and BTC actually goes DOWN, the payout is massive.

### What this means for strategy

The bot generates strong alpha specifically when it **catches Polymarket over-confident in the UP direction**. Signals where Polymarket prices UP at 90%+ are the most valuable opportunities — these produce the extreme NO payouts.

---

## 7. Position Size Buckets

| Size | Trades | Win % | Avg P&L | Total P&L |
|---|---|---|---|---|
| **$75+** | 55 | 44% | $+523.07 | **$+28,769** |
| $50–75 | 43 | 47% | $+8.20 | $+353 |
| $25–50 | 73 | 52% | $+2.88 | $+211 |
| $10–25 | 4 | 25% | $-8.17 | -$33 |
| <$10 | 1 | 0% | $-5.17 | -$5 |

98% of profits came from the $75+ bucket. The Half-Kelly formula correctly sizes up on high-confidence signals, which are the same signals that have asymmetric NO payouts.

**Example: How the position sizer sizes up for a high-edge signal**

```
Signal edge: 30% (high confidence tier)
Entry price: $0.05 (NO token, Polymarket 95% confident UP)
Side: NO
Starting capital: $5,000

Kelly calculation:
  odds (for NO) = 0.05 / (1 - 0.05) = 0.0526
  full kelly = 0.30 / 0.0526 = 5.7 → capped to 1.0
  half kelly = 0.5
  hard cap: 2% of $5,000 = $100
  → applied = min($250, $100) = $100

Confidence multiplier (30% edge = HIGH tier): 1.0×
Final size: $100 × 1.0 = $100 → $75+ bucket
```

The $100 hard cap ($75+ bucket) is what produces the outsized wins. You're risking $100 to win potentially thousands when the NO price is extreme.

---

## 8. Skip Reasons — Biggest Bottleneck

| Reason | Count | % | What happened |
|---|---|---|---|
| `circuit_breaker_halted` | **4,825** | **46.4%** | Breaker was tripped, all signals blocked |
| `daily_loss_limit` | **2,978** | **28.6%** | Daily P&L below limit, position sizer blocked |
| `duplicate_order` | **2,594** | **24.9%** | Already have an open position on this market |

**74% of all skips were caused by breakers we've now fixed.** This is the most actionable finding.

### The circuit_breaker_halted problem (46% of skips)

Nearly half of all detected signals were blocked because the circuit breaker was tripped. From the Apr 15 incident: the loss breaker fired based on a stale `pos:daily_pnl` Redis key that was carrying -$199.81 from a previous session. Once tripped, the bot stayed halted and blocked ~5,000 signals throughout the day.

**Fixes already applied:**
- `clear_state()` on every session start wipes all stale Redis keys
- Loss breaker now uses peak-to-trough drawdown (not cumulative gross losses)
- Accuracy breaker now uses profit factor (not win rate)

### The daily_loss_limit problem (29% of skips)

The position sizer's `pos:daily_pnl` key also persisted across sessions, causing the daily loss limit to trigger in new sessions that hadn't actually lost anything yet.

**Fix applied:** `clear_state()` deletes `pos:daily_pnl` on every startup.

### The duplicate_order skips (25%) are expected

When the bot already has an open position on the BTC 5m contract, it correctly skips new signals for the same market until the position resolves (~5 minutes). 25% duplicate skips = bot is actively holding positions frequently, which is healthy.

---

## 9. Signal Quality

### Traded signals

| Metric | Value | What it means |
|---|---|---|
| Avg edge at detection | **14.7%** | 14.7 percentage points between true prob and market prob |
| Avg signal age | **10ms** | Signal was only 10ms old when the bot acted on it |
| Max signal age | **60ms** | Never came close to the 200ms stale-signal limit |
| Stale signals (>200ms) | **0** | Zero signals discarded for age |

**10ms signal age is excellent.** The Binance WebSocket delivers a price update, the signal engine processes it, and the bot places the trade within 10ms on average. The latency limit of 200ms exists as a safety net but is never approached.

### Skipped signals have higher edge (23.1% avg)

The signals we *skipped* had an average edge of **23.1%**, versus **14.7%** for traded signals. This seems backwards — why are we skipping higher-edge signals?

The answer is timing: the most extreme mispricings (highest edge) tend to occur right when Polymarket is transitioning between contracts or during fast moves, which is also when the circuit breaker was most likely to be tripped. Fixing the breaker stickiness issues should unlock access to more of these high-edge signals.

---

## 10. Execution Latency

| Percentile | Latency |
|---|---|
| p50 (median) | **182ms** |
| p95 | **305ms** |
| p99 | **469ms** |
| Max | **852ms** |
| Mean | **203ms** |

**Interpretation for paper trading:** The "latency" here is the time from signal detection to the order being logged in Supabase. For paper trading, this doesn't affect outcomes (paper orders fill instantly at the detected price), but it predicts what live execution would look like.

**What each percentile means in practice:**
- 182ms p50: Half your orders complete within 182ms. For a 5-minute contract, this is fine.
- 305ms p95: 1 in 20 orders takes over 300ms. Still within acceptable range.
- 469ms p99: 1 in 100 orders takes ~0.5 seconds. Near the latency circuit breaker threshold (500ms).
- 852ms max: The slowest order. This could miss the signal window in live trading.

**The 203ms mean is elevated for a reason:** The execution path includes Redis (Upstash REST API, ~50ms round trip), Supabase logging (~100ms), and Telegram alert (~50ms). In live trading, only the blockchain transaction matters for execution timing. Redis and Supabase run in parallel afterward.

---

## 11. Strategic Recommendations

These are ordered by estimated impact.

---

### Rec 1: Add a time-of-day filter to skip 07:00–10:00 UTC

**Evidence:**
- 07:00: 35% win rate, -$334
- 09:00: 40% win rate, -$307
- 10:00: 20% win rate, -$512

**Combined: 51 trades, $-1,154 lost across 3 hours.**

All other hours in the dataset are profitable or neutral. These three hours are consistently loss-making and coincide with European market open when BTC is most volatile and Polymarket pricing likely adjusts faster to real moves.

**Implementation:** Add a `trading_blackout_hours: list[int] = [7, 8, 9, 10]` setting and check it at the top of `_safety_gate` before entering any position.

**Expected impact:** If the 49 trades in these hours had simply not happened, total P&L would have been $+30,448 instead of $+29,294 — and a lot of unnecessary risk would have been avoided.

---

### Rec 2: Raise `min_edge_threshold` from 5% to 10%

**Evidence from edge tier analysis:**

| Tier | Trades | Total P&L | P&L per trade |
|---|---|---|---|
| 15%+ | 60 | $+28,607 | $+476 |
| 10–15% | 42 | $+407 | $+10 |
| **5–10%** | 74 | $+280 | **$+4** |

The 5–10% tier produces $4 per trade. After gas fees in live trading ($5–10 per transaction), this tier is **loss-making in live conditions**. Cutting it removes 74 trades that contribute nearly nothing and frees up the duplicate_order protection for higher-quality signals.

**Current setting:** `min_edge_threshold = 0.05`  
**Suggested change:** `min_edge_threshold = 0.10`

---

### Rec 3: Investigate and cap extremely low-priced NO positions

**Evidence:** The $18,466 best trade came from buying NO at ~$0.005 entry price. In live trading, this is unlikely to fill at that price — or if it does, slippage will eat the profit.

**Implementation (Concern 3 — Slippage Checks):** When calculating position size for a NO trade at entry price < $0.02, cap shares to a maximum (e.g., 5,000 shares maximum regardless of Kelly). This prevents unrealistic paper-trading outsized wins from setting false expectations.

**Example:** NO at $0.005, $100 position = 20,000 shares. Cap at 5,000 shares = $25 max bet. Win payout = 5,000 × 0.995 × 0.928 = $4,617. Still large, but more realistic for live liquidity.

---

### Rec 4: Investigate why signals stop appearing after 10:00 UTC

**Evidence:** Nearly all trading happens 04:00–10:00 UTC and 13:00–16:00 UTC. Hours 11:00, 12:00, and 17:00–23:00 have zero trades despite the bot running.

This isn't a bug — it reflects when BTC Up/Down contracts are available on Polymarket. The market discovery script only finds contracts that resolve within the next 4 hours. When no contracts are available in the discovery window, the bot idles.

**Action:** Query Polymarket directly at each zero-trade hour to confirm whether markets exist but aren't being discovered, or whether there genuinely are no contracts available. If markets exist and aren't being discovered, extend `discovery_max_resolution_hours`.

---

### Rec 5: Do not read too much into Apr 17 results

$23,327 of the total $29,294 came from April 17. $18,466 of that was one trade. The "good day" is dominated by one statistical outlier, not repeatable performance. 

The more reliable signal is the **base rate across many trades:** 47% win rate, $4–10 per trade in the 10–15% and 5–10% edge tiers, and the consistent pattern that extreme NO mispricings (15%+ edge tier) produce the strategy's alpha. That pattern is observable in the Apr 3 data too ($845 in 80 trades), which predates the large-win contamination.

**Realistic baseline:** Without the $18,466 outlier, the 176-trade dataset shows $10,827 in P&L — still strong at +216% paper return, but a more honest picture of what the strategy does in the absence of extreme events.

---

## Raw Data Tables

### Win Rate by Edge Tier

| Edge Tier | Trades | Wins | Win % | Avg P&L | Total P&L |
|---|---|---|---|---|---|
| 15%+ | 60 | 24 | 40% | $+476.79 | $+28,607.20 |
| 10–15% | 42 | 20 | 48% | $+9.69 | $+406.96 |
| 5–10% | 74 | 39 | 53% | $+3.78 | $+279.80 |

### Win Rate by Side

| Side | Trades | Wins | Win % | Avg P&L | Total P&L |
|---|---|---|---|---|---|
| NO | 76 | 32 | 42% | $+345.44 | $+26,253.24 |
| YES | 100 | 51 | 51% | $+30.41 | $+3,040.72 |

### Win Rate by Position Size

| Size Bucket | Trades | Wins | Win % | Avg P&L | Total P&L |
|---|---|---|---|---|---|
| $75+ | 55 | 24 | 44% | $+523.07 | $+28,768.72 |
| $50–75 | 43 | 20 | 47% | $+8.20 | $+352.51 |
| $25–50 | 73 | 38 | 52% | $+2.88 | $+210.57 |
| $10–25 | 4 | 1 | 25% | $-8.17 | $-32.67 |
| <$10 | 1 | 0 | 0% | $-5.17 | $-5.17 |

### Skip Reasons

| Reason | Count | % of skips |
|---|---|---|
| circuit_breaker_halted | 4,825 | 46.4% |
| daily_loss_limit | 2,978 | 28.6% |
| duplicate_order | 2,594 | 24.9% |

### Execution Latency

| Percentile | Latency (ms) |
|---|---|
| p50 | 182 |
| p95 | 305 |
| p99 | 469 |
| Max | 852 |
| Mean | 203 |

---

_Report generated by `scripts/run_analysis.py` and annotated manually · 2026-04-17 19:21 UTC_
