# Edge Validator — Component Spec
### docs/specs/edge-validator.md
### The MVP — validates whether the latency arbitrage edge exists

---

## Purpose
Observe and measure the price lag between Binance crypto prices and Polymarket contract probabilities in real time. Does NOT trade — only watches, measures, and logs. This is the go/no-go tool that determines whether the trading bot is worth building.

---

## How It Works — Plain English

1. Connect to Binance WebSocket → receive real-time BTC price every ~100ms
2. On every price update → calculate what the Polymarket contract SHOULD be priced at (true probability)
3. Fetch what Polymarket ACTUALLY has the contract priced at
4. Compare: edge = true_prob - market_prob
5. If edge > minimum threshold → log it as a detected opportunity
6. After 3-5 days of data → analyze: is the edge real, big enough, and frequent enough?

---

## Inputs

### Binance WebSocket Feed
- **Stream:** `wss://stream.binance.com:9443/ws/btcusdt@trade`
- **Data:** Real-time BTC/USDT trade price with exchange timestamp
- **Frequency:** Multiple messages per second
- **Format:**
```json
{
  "e": "trade",
  "s": "BTCUSDT",
  "p": "89240.50",
  "T": 1711389781000
}
```
- `p` = price, `T` = exchange timestamp in milliseconds

### Polymarket Contract Data
- **Source:** Polymarket CLOB API (REST polling)
- **Data:** Current best bid/ask prices for target contracts
- **Frequency:** Poll every 500ms–1s (stay well within rate limits)
- **Target contracts:** Crypto price contracts (e.g., "BTC above $X at time Y")
- **What we need:** Contract mid-price (best_bid + best_ask) / 2 as the market probability

### Configuration
- `MIN_EDGE_THRESHOLD`: 0.03 (3%) — log edges above this for analysis
- `OBSERVATION_LOG_THRESHOLD`: 0.01 (1%) — log ALL edges above 1% for complete data
- `POLYMARKET_POLL_INTERVAL_MS`: 500 — how often to check Polymarket prices
- `TARGET_MARKETS`: list of Polymarket market IDs to monitor

---

## Outputs

### Edge Observation Record (logged to Supabase)
```json
{
  "timestamp": "2026-03-29T14:23:01.087Z",
  "observation_id": "obs_abc123",
  "session_id": "session_xyz",
  
  "market": {
    "id": "polymarket-market-id",
    "question": "Will BTC be above $87,000 at 3pm ET?",
    "resolution_time": "2026-03-29T15:00:00Z",
    "time_to_resolution_minutes": 36.8
  },
  
  "binance": {
    "price": 89240.50,
    "exchange_timestamp_ms": 1711389781000,
    "received_at_ms": 1711389781012
  },
  
  "polymarket": {
    "best_bid": 0.44,
    "best_ask": 0.46,
    "mid_price": 0.45,
    "fetched_at_ms": 1711389781050
  },
  
  "edge": {
    "true_prob": 0.67,
    "market_prob": 0.45,
    "edge_size": 0.22,
    "edge_direction": "YES",
    "above_min_threshold": true
  },
  
  "latency": {
    "binance_receive_latency_ms": 12,
    "polymarket_fetch_latency_ms": 38,
    "total_observation_latency_ms": 50
  }
}
```

### Console Output (real-time during observation)
```
[14:23:01.087] EDGE DETECTED | BTC: $89,240 | True: 67% | Market: 45% | Edge: 22% | Direction: YES | Age: 50ms
[14:23:01.340] edge below threshold | BTC: $89,235 | True: 66% | Market: 64% | Edge: 2%
[14:23:05.120] EDGE DETECTED | BTC: $89,380 | True: 71% | Market: 52% | Edge: 19% | Direction: YES | Age: 45ms
```

### Daily Summary (Telegram alert at end of each day)
```
📊 Edge Validator Daily Report
━━━━━━━━━━━━━━━━━━━━━━━━━━
Period: 2026-03-29
Runtime: 23h 47m (uptime: 99.2%)

Total edges observed: 1,247
Edges > 5% threshold: 189
Edges > 10% threshold: 47

Edge size (>5% only):
  Mean: 8.2%  |  Median: 6.8%  |  Max: 31%

Edge duration estimate:
  Mean: 320ms  |  Median: 260ms

Estimated tradeable edges: 142/day
Polymarket fetch latency: p50=35ms p95=82ms

Status: PROMISING — edge appears real
```

---

## Behavior — Step by Step

### Startup Sequence
1. Load settings from environment
2. Connect to Redis — verify connection
3. Connect to Supabase — verify connection
4. Send Telegram startup message: "Edge Validator starting"
5. Create `edge_observations` table in Supabase if it doesn't exist
6. Discover active Polymarket crypto price contracts
7. Connect to Binance WebSocket for BTC/USDT
8. Begin observation loop

### Main Observation Loop
```
LOOP (runs continuously):
  1. Receive Binance price update via WebSocket
  2. Record receive timestamp (local clock)
  3. For each monitored Polymarket contract:
     a. Calculate true probability from Binance price
     b. Get cached Polymarket price (from polling loop)
     c. Calculate edge = |true_prob - market_prob|
     d. Determine direction: YES if true_prob > market_prob, NO otherwise
     e. If edge > OBSERVATION_LOG_THRESHOLD (1%):
        → Log full observation record to Supabase (async, non-blocking)
     f. If edge > MIN_EDGE_THRESHOLD (3%):
        → Print to console with EDGE DETECTED highlight
        → Increment daily counter in Redis
  4. Continue to next price update
```

### Polymarket Polling Loop (separate async task)
```
LOOP (runs every 500ms):
  1. Fetch current order book for each monitored contract
  2. Extract best bid, best ask, calculate mid price
  3. Store in memory cache (dict, not Redis — speed matters)
  4. Record fetch latency
  5. If fetch fails:
     → Log error
     → Use last known price (mark as stale)
     → If stale > 5 seconds: alert
```

### True Probability Calculation
This is the core math. For a contract "BTC above $X at time T":

```python
def calculate_true_probability(
    current_price: float,
    strike_price: float,
    time_to_resolution_minutes: float,
    volatility: float = 0.02  # BTC typical short-term vol
) -> float:
    """
    Simplified probability model for crypto price contracts.
    
    For the MVP, we use a basic model:
    - If current_price is far above strike → probability near 1.0
    - If current_price is far below strike → probability near 0.0
    - The "buffer zone" depends on volatility and time remaining
    
    More sophisticated models (Black-Scholes, Monte Carlo) 
    can be added later based on edge validation data.
    """
    # Distance from strike as a percentage
    distance_pct = (current_price - strike_price) / strike_price
    
    # Volatility-adjusted threshold
    # More time remaining = more uncertainty = wider buffer
    vol_adjustment = volatility * (time_to_resolution_minutes / 60) ** 0.5
    
    # Simple sigmoid-like mapping
    # z-score: how many "volatility units" away from strike
    if vol_adjustment == 0:
        return 1.0 if distance_pct > 0 else 0.0
    
    z_score = distance_pct / vol_adjustment
    
    # Convert to probability using standard normal CDF approximation
    # This is equivalent to a simplified Black-Scholes for binary options
    from math import erf, sqrt
    probability = 0.5 * (1 + erf(z_score / sqrt(2)))
    
    return round(probability, 4)
```

**Example calculations:**
| BTC Price | Strike | Time Left | True Prob | Intuition |
|-----------|--------|-----------|-----------|-----------|
| $89,240   | $87,000 | 60 min   | 0.67      | Well above, but 1 hour of volatility |
| $89,240   | $87,000 | 5 min    | 0.95      | Well above, almost no time for drop |
| $87,100   | $87,000 | 60 min   | 0.52      | Just barely above, could go either way |
| $86,500   | $87,000 | 60 min   | 0.38      | Below strike, likely stays below |
| $90,000   | $87,000 | 30 min   | 0.92      | Far above, short time, very likely YES |

### Daily Summary Generation
```
At 00:00 UTC each day (or on shutdown):
  1. Query Supabase for all observations in last 24 hours
  2. Calculate statistics: count, mean/median/p95 edge, duration estimates
  3. Format summary message
  4. Send via Telegram
  5. Log summary to Supabase analysis_results table
```

### Shutdown Sequence
1. Close Binance WebSocket cleanly
2. Flush any pending Supabase writes
3. Generate and send daily summary
4. Send Telegram: "Edge Validator stopped — runtime: Xh Ym"

---

## Edge Duration Estimation

We can't directly measure how long an edge lasts (we'd need continuous Polymarket snapshots). Instead, we estimate:

```
Method: Consecutive observation comparison

If observation at T=0 shows edge = 22%
And observation at T=500ms shows edge = 3%
Then estimated edge duration ≈ 500ms (it decayed within our polling interval)

If observation at T=0 shows edge = 22%
And observation at T=500ms shows edge = 18%
And observation at T=1000ms shows edge = 2%
Then estimated edge duration ≈ 1000ms
```

This is approximate but good enough for the go/no-go decision. Precise measurement comes later with faster polling.

---

## Redis Keys Used

| Key | Purpose | TTL |
|-----|---------|-----|
| `edge_validator:session_id` | Current session ID | None |
| `edge_validator:edges_today` | Daily edge counter | Reset at midnight |
| `edge_validator:status` | "running" or "stopped" | None |
| `heartbeat:binance` | Last Binance message timestamp | None |
| `polymarket:cache:{market_id}` | Cached contract price | 5s |

Minimal Redis usage — the Edge Validator is primarily a logging tool.

---

## Error Handling

| Error | Response |
|-------|----------|
| Binance WebSocket disconnects | Reconnect with exponential backoff (1s, 2s, 4s...). Alert after 3 failures. |
| Polymarket API returns error | Log error, use last cached price (mark stale). Alert if stale > 10s. |
| Polymarket API rate limited (429) | Back off, reduce polling frequency to 2s. Alert via Telegram. |
| Supabase insert fails | Log to local file as backup. Retry on next cycle. Never block observation loop. |
| Redis unreachable | Continue without Redis — edge counting is non-critical for observation mode. |
| Invalid price data | Skip observation, log warning. Never calculate edge from bad data. |
| Contract not found | Remove from monitoring list, alert. Discover new contracts. |

**Key rule:** The observation loop must NEVER stop because of a logging or storage failure. Observation continues, data is buffered locally if needed.

---

## Configuration Parameters

```python
# Edge Validator specific settings (add to settings.py)
EDGE_VALIDATOR_MODE: bool = True          # True = observe only, False = disabled
OBSERVATION_LOG_THRESHOLD: float = 0.01   # Log edges above 1%
MIN_EDGE_THRESHOLD: float = 0.03          # Highlight edges above 3%
POLYMARKET_POLL_INTERVAL_MS: int = 500    # Poll Polymarket every 500ms
TARGET_SYMBOLS: list[str] = ["BTCUSDT"]   # Binance symbols to monitor
BTC_VOLATILITY: float = 0.02             # Short-term BTC volatility estimate
DAILY_SUMMARY_HOUR_UTC: int = 0           # When to send daily summary
EDGE_VALIDATOR_LOG_TO_FILE: bool = True   # Backup logging to local file
```

---

## Dependencies

| Component | Status | Needed For |
|-----------|--------|------------|
| settings.py | Scaffolded | Configuration loading |
| redis_client.py | Scaffolded | Heartbeat, edge counting |
| supabase_client.py | Scaffolded | Edge observation logging |
| telegram.py | Scaffolded | Daily summary, alerts |
| binance.py | Scaffolded | WebSocket price feed |
| polymarket.py | Scaffolded | REST polling for contract prices |
| signal_engine.py | Scaffolded | True probability calculation |

All dependencies are already scaffolded. The Edge Validator ties them together.

---

## New Files to Create

| File | Purpose |
|------|---------|
| `src/core/edge_validator.py` | Main observation loop and orchestration |
| `scripts/run_edge_validator.py` | Entry point to start edge validation |
| `scripts/analyze_edges.py` | Query Supabase, generate analysis report |
| `scripts/setup_db.py` (update) | Add `edge_observations` table |

---

## Database Schema — edge_observations table

```sql
CREATE TABLE edge_observations (
    id                  BIGSERIAL,
    timestamp           TIMESTAMPTZ     NOT NULL,
    observation_id      TEXT            NOT NULL UNIQUE,
    session_id          TEXT            NOT NULL,

    -- Market
    market_id           TEXT            NOT NULL,
    market_question     TEXT,
    resolution_time     TIMESTAMPTZ,
    time_to_resolution_minutes NUMERIC(10,2),

    -- Binance data
    binance_price       NUMERIC(20,8)  NOT NULL,
    binance_timestamp_ms BIGINT        NOT NULL,
    binance_received_ms  BIGINT        NOT NULL,

    -- Polymarket data
    poly_best_bid       NUMERIC(10,8),
    poly_best_ask       NUMERIC(10,8),
    poly_mid_price      NUMERIC(10,8)  NOT NULL,
    poly_fetched_at_ms  BIGINT         NOT NULL,

    -- Edge calculation
    true_prob           NUMERIC(10,8)  NOT NULL,
    market_prob         NUMERIC(10,8)  NOT NULL,
    edge_size           NUMERIC(10,8)  NOT NULL,
    edge_direction      TEXT            NOT NULL,
    above_min_threshold BOOLEAN        NOT NULL,

    -- Latency
    binance_receive_latency_ms  INTEGER,
    polymarket_fetch_latency_ms INTEGER,
    total_observation_latency_ms INTEGER,

    PRIMARY KEY (id, timestamp)
);

SELECT create_hypertable('edge_observations', 'timestamp');

CREATE INDEX idx_edge_obs_market ON edge_observations (market_id, timestamp DESC);
CREATE INDEX idx_edge_obs_size ON edge_observations (edge_size DESC, timestamp DESC);
CREATE INDEX idx_edge_obs_session ON edge_observations (session_id);
CREATE INDEX idx_edge_obs_threshold ON edge_observations (above_min_threshold, timestamp DESC)
    WHERE above_min_threshold = true;
```

---

## Test Scenarios

### Unit Tests
1. **True probability calculation:** Verify calc produces expected probabilities for known inputs (table above)
2. **Edge calculation:** true_prob=0.67, market_prob=0.45 → edge=0.22, direction=YES
3. **Edge calculation (reverse):** true_prob=0.30, market_prob=0.55 → edge=0.25, direction=NO
4. **Threshold filtering:** edge=0.02 with threshold=0.03 → not flagged
5. **Stale price detection:** polymarket cache > 5s old → marked as stale

### Integration Tests
1. **Binance WebSocket connects and receives data** (real connection test)
2. **Polymarket API returns valid contract data** (real API test)
3. **Supabase insert works** for edge observation record
4. **Telegram sends** daily summary message
5. **Redis stores** heartbeat and edge counter

### Observation Mode Test
1. Run edge validator for 5 minutes against real feeds
2. Verify observations are being logged to Supabase
3. Verify console output shows detected edges
4. Verify no trades are placed (observation mode only)
5. Shut down cleanly and verify summary is sent

---

## Go/No-Go Criteria (evaluated after 3-5 days of data)

### GO — proceed to build trading infrastructure:
- Average edge size (above 5% threshold): > 5%
- Tradeable edges per day: > 50
- Edge duration median: > 100ms
- Estimated edge after costs: > 2%
- Binance WebSocket stable: > 99% uptime
- Polymarket API responsive: p95 latency < 100ms

### NO-GO — stop or pivot:
- Average edge < 3%
- Fewer than 20 edges per day
- Edge duration < 50ms
- Polymarket API too slow (p95 > 500ms)

### PIVOT — adjust approach:
- Edge exists only on specific contract types → narrow focus
- Edge smaller than expected → adjust thresholds, increase volume
- Edge decays too fast → investigate faster infrastructure

---

*This spec must be reviewed and approved before implementation begins. Implementation follows this spec exactly — no freestyling.*
