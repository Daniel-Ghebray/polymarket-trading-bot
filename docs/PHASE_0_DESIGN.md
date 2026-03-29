# Phase 0 — Formal Design Session
### Polymarket Latency Arbitrage Bot
### Date: 2026-03-29

---

## The 10 Intake Questions — Answered

### 1. What are we building?
A latency arbitrage bot that detects and trades price lag between Polymarket prediction markets and Binance crypto prices.

### 2. Who is it for?
A solo developer-trader running the bot with personal capital ($300 starting). No team, no external users, no multi-tenancy.

### 3. What problem does it solve?
When crypto prices move on Binance, Polymarket contract probabilities take 50–500ms to adjust. This creates a brief window where the true probability (derived from Binance price) diverges from the market probability (Polymarket contract price). The bot detects and trades this mispricing before the market corrects.

### 4. What does success look like in 30 days?
Two milestones, in order:
1. **Day 7–10:** Edge validation complete — we have hard data proving (or disproving) that the price lag exists, its typical size, duration, and frequency. Data-driven go/no-go decision.
2. **Day 21–30:** Paper trading running with all 6 safety concerns active, processing real signals, logging full trade records, and generating performance data.

### 5. What are our top 3 constraints?

**Constraint 1 — Latency (sub-100ms execution)**
This is a speed game. If our signal-to-order pipeline exceeds 100ms, other bots will close the edge before our order arrives. Every architectural decision prioritizes latency on the critical path.

**Constraint 2 — Budget ($0–$20/month infrastructure)**
Free tiers for everything: Supabase (PostgreSQL), Upstash (Redis), GitHub Actions (CI). Telegram is free. The only potential cost is a cloud VM for 24/7 operation when we go live — smallest tier available.

**Constraint 3 — Solo developer**
One person building, operating, and monitoring. This means:
- Automation is critical — the bot must be self-monitoring with Telegram alerts
- Simplicity wins — no microservices, no Kubernetes, single-process async Python
- Context rot defense is mandatory — CLAUDE.md, docs/, short sessions

### 6. What is the riskiest assumption?
**"The price lag exists and is large enough to trade profitably after accounting for gas fees, slippage, and platform fees."**

The operator has visually observed the lag, but we have no quantitative data on:
- Average edge size (needs to be > 5% to be tradeable)
- Edge duration (needs to last > 100ms for us to capture it)
- Edge frequency (needs to occur often enough to generate meaningful returns)
- Edge after costs (edge - gas - slippage - fees must still be positive)

This assumption must be validated BEFORE building trading infrastructure. Building safety systems for an edge that doesn't exist wastes weeks.

### 7. What is the MVP?
**The Edge Validator** — a lightweight observation tool that:
1. Connects to Binance WebSocket (real-time BTC price)
2. Polls Polymarket API (current contract probabilities)
3. Calculates true probability from Binance price
4. Computes edge = true_prob - polymarket_prob
5. Logs every detected edge with: timestamp, size, duration, market conditions
6. Does NOT trade — only observes and measures
7. Runs for 3–5 days collecting data

**Success criteria for the MVP:**
- Average edge size > 5% (our minimum threshold)
- Edges detected at least 10+ times per day
- Edge duration > 100ms (enough time for our pipeline)
- Estimated edge-after-costs > 2% (accounting for gas + slippage estimates)

**If MVP fails:** Project is killed or pivoted before any trading code is built. Total cost: ~1 week of development time. No financial risk.

**If MVP passes:** We have real data to calibrate every trading parameter, and confidence to invest in the full safety and trading infrastructure.

### 8. What is the right stack?
Confirmed and justified in DECISIONS.md (ADR-001 through ADR-007). Summary:
- Python 3.12+ with asyncio (trading bot ecosystem, async native)
- Supabase PostgreSQL + TimescaleDB (permanent storage, us-east-1)
- Upstash Redis (real-time state, us-east-1)
- Telegram Bot API (critical alerts)
- Docker (reproducible environments)
- GitHub Actions (CI/CD)

No changes needed from previous decisions.

### 9. Which of the 12 Bot Concerns apply?
All 12. This is a trading bot handling real money. No exceptions. But the implementation sequence is adjusted — edge validation comes before safety systems.

### 10. How does this connect to Git?
Repository: `polymarket-trading-bot` on GitHub (private)
Branch protection: enabled on `main`
Workflow: feature branches → PR → CI passes → merge
Scaffold: complete and pushed
CLAUDE.md: in repo root, production-grade

---

## Revised Build Order

Based on Phase 0 findings, the build order changes from the original plan. The key change: **validate the edge before building safety systems**.

### Original Plan (before Phase 0):
```
Phase 2 → Build 6 safety concerns
Phase 3 → Build signal engine
Phase 4 → Paper trade
```

### Revised Plan (after Phase 0):
```
Week 1  → Build Edge Validator MVP (signal engine + logging only)
        → Run for 3-5 days, collect edge data
        → Go/no-go decision based on data

Week 2  → Build 6 paper trading safety concerns
        → Connect to signal engine
        → Begin paper trading

Week 3  → Paper trading validation
        → Calibrate parameters from real data
        → Prepare for live trading
```

### Week 1 — Edge Validator MVP (BUILD THIS FIRST)

```
Day 1-2: Foundation
  ├── src/config/settings.py        ← Already scaffolded, flesh out
  ├── src/storage/redis_client.py   ← Async Upstash wrapper
  ├── src/storage/supabase_client.py ← Async Supabase wrapper  
  ├── src/alerts/telegram.py        ← Basic alert capability
  ├── scripts/health_check.py       ← Verify all connections
  └── scripts/setup_db.py           ← Create edge_observations table

Day 2-3: Signal Detection
  ├── src/exchanges/binance.py      ← WebSocket price feed
  ├── src/exchanges/polymarket.py   ← REST polling for contract prices
  ├── src/core/signal_engine.py     ← True probability calculation
  └── src/core/edge_validator.py    ← NEW — observation mode, no trading

Day 3-4: Logging, Analysis & Dashboard
  ├── src/storage/trade_logger.py   ← Log edge observations to Supabase
  ├── scripts/analyze_edges.py      ← NEW — query logged data, generate report
  └── Basic dashboard               ← NEW — simple web page showing:
      ├── Edges detected over time (line chart)
      ├── Edge size distribution (histogram)
      ├── Estimated edge duration
      ├── GO/NO-GO status indicator
      └── Live feed of recent edge detections

Day 4-7: Run & Observe
  ├── Run edge validator 24/7
  ├── Collect edge data
  └── Analyze: size, duration, frequency, estimated profitability
```

**Edge Validator output — the data we need:**
```json
{
  "observation_period": "5 days",
  "total_edges_detected": 847,
  "edges_per_day_avg": 169.4,
  "edge_size": {
    "mean": 0.078,
    "median": 0.062,
    "p95": 0.18,
    "min_observed": 0.02,
    "max_observed": 0.31
  },
  "edge_duration_ms": {
    "mean": 340,
    "median": 280,
    "p95": 820,
    "min_observed": 45,
    "max_observed": 2400
  },
  "edges_above_5pct_threshold": 612,
  "edges_lasting_over_100ms": 780,
  "estimated_tradeable_edges_per_day": 122,
  "estimated_edge_after_costs": {
    "mean": 0.042,
    "viable_percentage": 0.72
  },
  "go_no_go": "GO — edge is real, frequent, and large enough"
}
```

### Week 2 — Safety Systems + Paper Trading

Only built if Week 1 data says GO.

```
Day 8-9: Safety Concerns (Concern 6, 5, 4)
  ├── Circuit Breaker (spec → implement → test)
  ├── Position Sizing (spec → implement → test)
  └── Reconnection Logic (spec → implement → test)

Day 10-11: Safety Concerns (Concern 8, 12, 2)
  ├── Order State Management (spec → implement → test)
  ├── Rich Logging (spec → implement → test)
  └── Rate Limiting (spec → implement → test)

Day 12-14: Integration
  ├── Connect signal engine → safety gate → paper order manager
  ├── Paper trading mode (simulated orders, real signals)
  ├── End-to-end test: signal → safety checks → simulated fill → log
  └── Begin paper trading run
```

### Week 3 — Validation & Calibration

```
Day 15-21: Paper Trading Analysis
  ├── Monitor paper trades
  ├── Analyze: win rate, P&L, slippage estimates, signal accuracy
  ├── Calibrate: min_edge_threshold, max_signal_age, position sizing
  ├── Adjust circuit breaker thresholds from real behavior data
  └── Decision: ready for live trading?
```

---

## Capital & Position Sizing Analysis

### Starting capital: $300 (confirmed)

| Capital | 2% Max/Trade | Shares at $0.45 | Profit if Correct | Gas as % of Trade |
|---------|-------------|-----------------|-------------------|-------------------|
| $300    | $6.00       | ~13 shares      | ~$7.15            | < 0.2%            |

### Polygon gas reality
- Typical Polygon transaction: $0.001–$0.01
- At $300 capital and $6 max trade, gas is < 0.2% of trade — completely negligible
- Polygon's low gas costs are a key advantage at this capital level

### Position sizing at $300
- 2% hard cap = $6.00 per trade
- Max total exposure (20%) = $60.00 across all open positions
- Daily loss limit (-3%) = $9.00 → stop trading, require human review
- At $0.45 contract price: ~13 shares per trade
- If contract resolves YES ($1.00): profit = $7.15 per winning trade
- Main risk at this size: slippage on thin markets — Edge Validator will measure this

**Paper trading capital: $5,000**
Paper trading uses $5,000 simulated capital. This gives $100 per trade at 2% sizing — large enough for meaningful statistics without confusing paper results with real expectations. When switching to live, capital drops to $300 and all percentages apply to the smaller base automatically.

| Mode | Capital | 2% Per Trade | Max Exposure (20%) | Daily Loss Limit (-3%) |
|------|---------|-------------|-------------------|----------------------|
| Paper | $5,000 | $100 | $1,000 | $150 |
| Live | $300 | $6 | $60 | $9 |

**Parameter settings for $300 live capital:**
- `STARTING_CAPITAL`: 300 (live) / 5000 (paper)
- `BOT_MODE`: "paper" or "live"
- `MAX_POSITION_PCT`: 0.02 (2%)
- `MIN_POSITION_USD`: 2.00 (below this, skip the trade)
- `GAS_PROFIT_MAX_PCT`: 0.10 (10%) — Polygon gas is cheap enough
- Scale up capital if strategy proves profitable in paper trading

---

## Go/No-Go Decision Framework

After Week 1 (Edge Validator data collected), we make a formal decision:

### GO if ALL of these are true:
- [ ] Average edge size > 5%
- [ ] Tradeable edges detected > 50 per day
- [ ] Edge duration median > 100ms
- [ ] Estimated edge-after-costs > 2%
- [ ] No technical blockers (APIs accessible, WebSocket stable)

### NO-GO if ANY of these are true:
- [ ] Average edge < 3% (too small after costs)
- [ ] Fewer than 20 tradeable edges per day (not enough volume)
- [ ] Edge duration median < 50ms (too fast for our infrastructure)
- [ ] Polymarket API is too slow or unreliable for real-time pricing

### PIVOT if:
- [ ] Edge exists but only on specific market types → narrow focus
- [ ] Edge exists but is smaller than expected → lower position size, higher volume
- [ ] Edge exists but decays too fast → investigate co-location / faster infrastructure

---

## Risk Register

| Risk | Likelihood | Impact | Mitigation |
|------|-----------|--------|------------|
| Edge doesn't exist | Medium | Fatal | Validate in Week 1 before building anything else |
| Edge too small after costs | Medium | Fatal | Measure precisely, include ALL costs in calculation |
| Other bots close edge faster | High | High | Optimize latency, accept we won't catch every edge |
| Polymarket API changes | Low | High | Abstract API layer, monitor for breaking changes |
| Gas fee spike on Polygon | Low | Medium | Dynamic gas pricing, daily budget limit |
| Account banned for rate limiting | Low | High | Redis rate limiters enforced from day 1 |
| Capital too small for meaningful returns | Medium | Medium | Start at $200+, scale up if strategy proves profitable |
| Context rot across Claude sessions | Medium | Medium | CLAUDE.md, docs/, short sessions, code review |

---

## Phase 0 Decision

**Status: GO — proceed to Week 1 (Edge Validator MVP)**

**Rationale:** The riskiest assumption (edge exists) can be validated in less than a week with minimal code investment. All infrastructure is in place. The revised build order (validate first, build safety second) eliminates the risk of building a perfect system around a nonexistent opportunity.

**First action:** Write the component spec for the Edge Validator (`docs/specs/edge-validator.md`), then implement Day 1 foundation code.

---

*This document is the formal Phase 0 record. All decisions here are binding unless superseded by a new ADR in DECISIONS.md.*
