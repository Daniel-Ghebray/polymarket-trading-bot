# Bot Safety — The 12 Critical Concerns

Implementation status and details for every safety mechanism. Updated as each concern is built and tested.

---

## Implementation Priority

### Phase A — Paper Trading Prerequisites
All six must be complete and tested before paper trading begins.

| # | Concern | Status | Spec Written | Code Complete | Tests Pass | Completed |
|---|---------|--------|:---:|:---:|:---:|:---:|
| 6 | Circuit Breaker | ✅ Complete | ✅ | ✅ | ✅ | 2026-04-02 |
| 5 | Position Sizing | ✅ Complete | ✅ | ✅ | ✅ | 2026-04-02 |
| 4 | Reconnection Logic | ✅ Complete | ✅ | ✅ | ✅ | 2026-04-02 |
| 8 | Order State Management | ✅ Complete | ✅ | ✅ | ✅ | 2026-04-02 |
| 12 | Rich Logging | ✅ Complete | ✅ | ✅ | ✅ | 2026-04-02 |
| 2 | Rate Limiting | ✅ Complete | ✅ | ✅ | ✅ | 2026-04-02 |

### Phase B — Live Trading Prerequisites
All four must be complete before real money is at risk.

| # | Concern | Status | Spec Written | Code Complete | Tests Pass | Simulation Tested |
|---|---------|--------|:---:|:---:|:---:|:---:|
| 3 | Slippage Checks | ⬜ Not started | ⬜ | ⬜ | ⬜ | ⬜ |
| 11 | Signal Decay Validation | ⬜ Not started | ⬜ | ⬜ | ⬜ | ⬜ |
| 9 | Resolution Risk | ⬜ Not started | ⬜ | ⬜ | ⬜ | ⬜ |
| 1 | Gas Fee Optimization | ⬜ Not started | ⬜ | ⬜ | ⬜ | ⬜ |

### Phase C — Optimization
Built after live trading is stable.

| # | Concern | Status | Spec Written | Code Complete | Tests Pass | Simulation Tested |
|---|---------|--------|:---:|:---:|:---:|:---:|
| 7 | Clock Synchronization | ⬜ Not started | ⬜ | ⬜ | ⬜ | ⬜ |
| 10 | Blockchain TX Handling | ⬜ Not started | ⬜ | ⬜ | ⬜ | ⬜ |

---

## Concern Details

### 1. Gas Fee Optimization
**Priority:** Live trading
**Redis keys:** `signal:{hash}` (duplicate prevention), `gas:daily_spend` (budget tracking)
**Spec file:** `docs/specs/gas-tracker.md`
**Key rules:**
- Track gas fee for every transaction
- Include gas in edge calculation: `real_edge = detected_edge - slippage - gas_fee - platform_fee`
- Never trade if gas > 10% of expected profit
- Dynamic gas pricing via oracle
- Monitor daily cumulative gas spend

### 2. Rate Limiting
**Priority:** Paper trading
**Redis keys:** `rate:{exchange}:{endpoint}` with TTL-based sliding window
**Spec file:** `docs/specs/rate-limiter.md`
**Key rules:**
- Binance: 1,200 price requests/min, 10 orders/sec
- Polymarket: 10 order requests/sec
- Exponential backoff on 429 responses (1s → 2s → 4s → 8s → 16s)
- Separate limiters per exchange
- Circuit breaker after 5 consecutive 429s
- Alert if rate limits hit > 10 times/hour

### 3. Slippage Checks
**Priority:** Live trading
**Redis keys:** Order book snapshots, market liquidity scores
**Spec file:** `docs/specs/slippage-checker.md`
**Key rules:**
- Check order book depth before every order
- Max slippage tolerance: 0.5% (configurable)
- If expected slippage > tolerance → cancel
- Track rolling average slippage per market
- Blacklist markets with consistently high slippage
- Auto-reduce position size if rolling slippage > 1%

### 4. Reconnection Logic
**Priority:** Paper trading
**Redis keys:** `heartbeat:{feed_name}` (last message timestamp)
**Spec file:** `docs/specs/reconnection.md`
**Key rules:**
- Heartbeat timeout: 5 seconds of silence = dead connection
- Exponential backoff: 1s → 2s → 4s → 8s → 16s
- Max 10 reconnection attempts → pause trading + Telegram alert
- Separate handlers per feed (Binance disconnect ≠ Polymarket disconnect)
- On reconnect: verify prices fresh, re-sync position state, confirm before resume
- Track uptime per feed — alert if < 99%/day

### 5. Position Sizing
**Priority:** Paper trading
**Redis keys:** `exposure:total` (real-time exposure tracking)
**Spec file:** `docs/specs/position-manager.md`
**Key rules:**
- Hard max per trade: 2% of capital
- Half-Kelly for optimal sizing (Kelly % = Edge / Odds, then halved)
- Max total exposure: 20% of capital in open positions
- Position size scales with signal confidence
- Daily loss limit: -3% → stop all trading, require human review
- Log sizing reasoning for every trade

### 6. Circuit Breaker
**Priority:** Paper trading
**Redis keys:** `circuit_breaker:status`, `circuit_breaker:velocity`, `circuit_breaker:loss:{period}`, `circuit_breaker:accuracy`, `circuit_breaker:latency`
**Spec file:** `docs/specs/circuit-breaker.md`
**Key rules:**
- Four independent breakers: velocity, loss, accuracy, latency
- Any single breaker can halt all trading
- Velocity + latency: auto-reset after timeout
- Loss + accuracy: manual reset required
- State stored in Redis, checked before every trade
- Every trigger logged permanently to Supabase
- Weekly review of all triggers for threshold calibration

### 7. Clock Synchronization
**Priority:** Optimization
**Redis keys:** `clock_offset:{exchange}` (offset in ms)
**Spec file:** `docs/specs/clock-sync.md`
**Key rules:**
- NTP sync on bot startup
- Calculate offset per exchange using request-response timing
- Apply offset to all latency calculations
- Use exchange timestamps for edge calculation — never local clock
- Re-sync every 60 minutes
- Alert + pause if drift > 100ms

### 8. Order State Management
**Priority:** Paper trading
**Redis keys:** `order:{order_id}:state`, `order:{order_id}:data`
**Spec file:** `docs/specs/order-manager.md`
**Key rules:**
- Full state machine: CREATED → SUBMITTED → PENDING → CONFIRMED → PARTIAL → FILLED / CANCELLED / REJECTED / EXPIRED / FAILED
- Unique ID generated before submission
- Duplicate check before every order (is identical order already active?)
- Poll for confirmation every 2s, timeout at 30s
- Distinguish retryable vs permanent failures
- On startup: reconcile Redis state with actual Polymarket positions
- Every state transition logged permanently

### 9. Resolution Risk
**Priority:** Live trading
**Redis keys:** Expiry timers per market
**Spec file:** `docs/specs/resolution-risk.md`
**Key rules:**
- < 5 min to resolution: NEVER trade
- 5–15 min: max 25% of normal position size
- 15–60 min: max 50% of normal position size
- > 60 min: full position size allowed
- Force exit at 5 min remaining regardless of P&L
- Stop-loss at 50% adverse move — exit immediately
- Track resolution outcomes per contract type for learning

### 10. Blockchain TX Handling
**Priority:** Optimization
**Redis keys:** `wallet:nonce` (atomic increment), TX hashes, RPC health
**Spec file:** `docs/specs/blockchain-tx.md`
**Key rules:**
- Nonce managed in Redis — atomic increment, never reuse
- Dynamic gas pricing: `network_price × 1.2` (normal), `× 1.5` (urgent)
- Gas limit: `estimate × 1.3` buffer
- Confirmation polling every 3s, stuck detection at 60s
- RPC failover: Alchemy → Infura → QuickNode
- Log every TX: hash, gas price, gas used, fee in USD, confirmation time

### 11. Signal Decay Validation
**Priority:** Live trading
**Redis keys:** Signal timestamps, edge-at-detection cache
**Spec file:** `docs/specs/signal-decay.md`
**Key rules:**
- Record signal detection with microsecond precision
- Recalculate edge at submission time — not detection time
- Min viable edge at submission: 5% (configurable)
- Max signal age: 200ms (configurable)
- Log: edge_at_detection, edge_at_submission, edge_decay, signal_age_ms
- Weekly analysis: average decay rate, expiration %, losing trade correlation

### 12. Rich Logging
**Priority:** Paper trading
**Redis keys:** Signal + edge cache for fast logging
**Spec file:** `docs/specs/trade-logger.md`
**Key rules:**
- Full 40+ field JSON schema for every trade (see CLAUDE.md for schema)
- Every skipped signal logged with specific reason
- Every circuit breaker trigger logged with full state snapshot
- Every reconnection, rate limit hit, TX failure logged
- Weekly automated analysis queries (see CLAUDE.md for query list)
- Monthly parameter recalibration from logged data

---

## Update Protocol

When a concern's status changes:
1. Update the status table in this file
2. Update the checkbox in CLAUDE.md
3. Update PROGRESS.md
4. Commit all three together

**Legend:**
- ⬜ Not started
- 🔄 In progress
- ✅ Complete
- ❌ Blocked

---

*Last updated: 2026-04-15*
