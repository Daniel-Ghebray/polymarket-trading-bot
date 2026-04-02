# Rich Logging and Learning — Component Spec
### Concern 12 | Priority: Paper Trading (must-have before any trading)

---

## Purpose

Not just logging that something happened — logging enough context to understand exactly WHY, and learn from it systematically. Every trade, every skip, every error produces a structured record that feeds the learning loop. Without rich logging, the bot cannot improve.

---

## Three Event Types

### 1. Trade Log — every order placed

The full 40+ field schema, logged to Supabase on every trade.

```json
{
  "timestamp": "2026-04-02T14:23:01.087Z",
  "event_type": "trade",
  "session_id": "session_abc123",
  "trading_mode": "paper",

  "market": {
    "id": "btc-updown-5m-1743609600",
    "slug": "btc-updown-5m-1743609600",
    "type": "crypto_price_5m",
    "resolution_time": "2026-04-02T15:00:00Z",
    "time_to_resolution_minutes": 36.8
  },

  "signal": {
    "detected_at": "2026-04-02T14:23:01.000Z",
    "signal_age_ms": 87,
    "binance_price": 89240.50,
    "polymarket_prob": 0.45,
    "true_prob": 0.67,
    "edge_at_detection": 0.22,
    "edge_at_submission": 0.19,
    "edge_decay": 0.03
  },

  "order": {
    "order_id": "ord_xyz789",
    "side": "YES",
    "shares": 100,
    "entry_price": 0.451,
    "expected_price": 0.45,
    "slippage": 0.001,
    "position_size_usd": 45.10,
    "kelly_fraction": 0.11,
    "applied_fraction": 0.02,
    "confidence_multiplier": 1.0,
    "cap_reason": "hard_cap_applied"
  },

  "execution": {
    "execution_latency_ms": 87,
    "gas_fee_usd": 0.0,
    "gas_price_gwei": 0,
    "tx_hash": null,
    "rpc_used": "paper",
    "clock_offset_ms": 0
  },

  "safety": {
    "circuit_breaker_status": "TRADING",
    "rate_limit_headroom_binance": 1195,
    "rate_limit_headroom_polymarket": 9,
    "duplicate_check": "PASSED",
    "slippage_check": "NOT_IMPLEMENTED",
    "resolution_risk_check": "NOT_IMPLEMENTED"
  },

  "outcome": {
    "resolved_at": null,
    "resolution": null,
    "exit_price": null,
    "pnl_usd": null,
    "signal_was_correct": null,
    "hold_time_minutes": null,
    "actual_vs_expected_edge": null
  }
}
```

---

### 2. Skip Log — every signal NOT traded

Equally important as trades. Skips reveal missed opportunities and validate safety systems.

```json
{
  "timestamp": "2026-04-02T14:24:15.230Z",
  "event_type": "skip",
  "session_id": "session_abc123",
  "trading_mode": "paper",

  "market": {
    "id": "btc-updown-5m-1743609600",
    "type": "crypto_price_5m"
  },

  "signal": {
    "detected_at": "2026-04-02T14:24:15.100Z",
    "signal_age_ms": 130,
    "binance_price": 89180.25,
    "polymarket_prob": 0.52,
    "true_prob": 0.55,
    "edge_at_detection": 0.03
  },

  "skip_reason": "edge_below_threshold",
  "skip_details": "Edge 3.0% below minimum 5.0%",

  "safety_snapshot": {
    "circuit_breaker_status": "TRADING",
    "daily_pnl_pct": -0.5,
    "total_exposure_pct": 12.0,
    "active_orders": 2
  }
}
```

**Standard skip reasons:**
- `edge_below_threshold` — edge < 5%
- `edge_decay` — edge dropped below minimum after recalculation
- `signal_too_old` — signal age > max_signal_age_ms
- `circuit_breaker_halted` — any breaker tripped
- `daily_loss_limit` — position sizer daily limit hit
- `exposure_limit` — total exposure at 20% cap
- `rate_limited` — couldn't acquire rate limit slot
- `duplicate_order` — active order already exists for this market+side
- `resolution_risk` — too close to contract expiry (future — Concern 9)
- `slippage_too_high` — expected slippage exceeds tolerance (future — Concern 3)

---

### 3. Outcome Log — when a trade resolves

Added to the original trade record when the market resolves.

```json
{
  "order_id": "ord_xyz789",
  "event_type": "outcome",
  "resolved_at": "2026-04-02T15:00:00Z",
  "resolution": "YES",
  "exit_price": 1.00,
  "pnl_usd": 54.90,
  "signal_was_correct": true,
  "hold_time_minutes": 36.8,
  "actual_vs_expected_edge": "BETTER"
}
```

---

## Supabase Tables

### trade_logs

```sql
CREATE TABLE trade_logs (
    id UUID DEFAULT gen_random_uuid() PRIMARY KEY,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT now(),
    event_type TEXT NOT NULL,              -- 'trade' | 'skip' | 'outcome'
    session_id TEXT NOT NULL,
    trading_mode TEXT NOT NULL DEFAULT 'paper',
    order_id TEXT,                          -- null for skips
    
    -- Market
    market_id TEXT,
    market_type TEXT,
    resolution_time TIMESTAMPTZ,
    time_to_resolution_minutes FLOAT,
    
    -- Signal
    signal_detected_at TIMESTAMPTZ,
    signal_age_ms FLOAT,
    binance_price FLOAT,
    polymarket_prob FLOAT,
    true_prob FLOAT,
    edge_at_detection FLOAT,
    edge_at_submission FLOAT,
    edge_decay FLOAT,
    
    -- Order (null for skips)
    side TEXT,
    shares INT,
    entry_price FLOAT,
    expected_price FLOAT,
    slippage FLOAT,
    position_size_usd FLOAT,
    kelly_fraction FLOAT,
    applied_fraction FLOAT,
    confidence_multiplier FLOAT,
    cap_reason TEXT,
    
    -- Execution (null for skips and paper trades)
    execution_latency_ms FLOAT,
    gas_fee_usd FLOAT,
    gas_price_gwei FLOAT,
    tx_hash TEXT,
    rpc_used TEXT,
    clock_offset_ms FLOAT,
    
    -- Safety snapshot
    circuit_breaker_status TEXT,
    rate_limit_headroom_binance INT,
    rate_limit_headroom_polymarket INT,
    duplicate_check TEXT,
    slippage_check TEXT,
    resolution_risk_check TEXT,
    
    -- Skip fields (null for trades)
    skip_reason TEXT,
    skip_details TEXT,
    daily_pnl_pct FLOAT,
    total_exposure_pct FLOAT,
    active_orders_count INT,
    
    -- Outcome fields (null until resolved)
    resolved_at TIMESTAMPTZ,
    resolution TEXT,
    exit_price FLOAT,
    pnl_usd FLOAT,
    signal_was_correct BOOLEAN,
    hold_time_minutes FLOAT,
    actual_vs_expected_edge TEXT,
    
    -- Full JSON for anything not in columns
    raw_data JSONB NOT NULL DEFAULT '{}',
    
    created_at TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX idx_tl_timestamp ON trade_logs(timestamp);
CREATE INDEX idx_tl_event_type ON trade_logs(event_type);
CREATE INDEX idx_tl_session_id ON trade_logs(session_id);
CREATE INDEX idx_tl_order_id ON trade_logs(order_id);
CREATE INDEX idx_tl_market_id ON trade_logs(market_id);
CREATE INDEX idx_tl_skip_reason ON trade_logs(skip_reason) WHERE event_type = 'skip';
CREATE INDEX idx_tl_pnl ON trade_logs(pnl_usd) WHERE event_type = 'outcome';
```

---

## File Structure

```
src/storage/trade_logger.py         ← Main implementation
tests/unit/test_trade_logger.py     ← Unit tests
scripts/setup_db.py                 ← Add trade_logs table
docs/specs/rich-logging.md          ← This spec
```

---

## Class Design

```python
@dataclass
class MarketContext:
    id: str
    type: str
    slug: str | None = None
    resolution_time: str | None = None
    time_to_resolution_minutes: float | None = None

@dataclass
class SignalContext:
    detected_at: str
    signal_age_ms: float
    binance_price: float
    polymarket_prob: float
    true_prob: float
    edge_at_detection: float
    edge_at_submission: float | None = None
    edge_decay: float | None = None

@dataclass
class OrderContext:
    order_id: str
    side: str
    shares: int
    entry_price: float
    expected_price: float
    slippage: float
    position_size_usd: float
    kelly_fraction: float
    applied_fraction: float
    confidence_multiplier: float
    cap_reason: str

@dataclass
class ExecutionContext:
    execution_latency_ms: float
    gas_fee_usd: float = 0.0
    gas_price_gwei: float = 0.0
    tx_hash: str | None = None
    rpc_used: str = "paper"
    clock_offset_ms: float = 0.0

@dataclass
class SafetySnapshot:
    circuit_breaker_status: str
    rate_limit_headroom_binance: int
    rate_limit_headroom_polymarket: int
    duplicate_check: str
    slippage_check: str = "NOT_IMPLEMENTED"
    resolution_risk_check: str = "NOT_IMPLEMENTED"

@dataclass
class OutcomeContext:
    resolved_at: str
    resolution: str                    # "YES" | "NO"
    exit_price: float
    pnl_usd: float
    signal_was_correct: bool
    hold_time_minutes: float
    actual_vs_expected_edge: str       # "BETTER" | "WORSE" | "AS_EXPECTED"


class TradeLogger:
    def __init__(self, supabase_client, settings):
        ...

    async def log_trade(
        self,
        session_id: str,
        market: MarketContext,
        signal: SignalContext,
        order: OrderContext,
        execution: ExecutionContext,
        safety: SafetySnapshot,
    ) -> str:
        """Log a trade event. Returns the trade log ID."""

    async def log_skip(
        self,
        session_id: str,
        market: MarketContext,
        signal: SignalContext,
        skip_reason: str,
        skip_details: str,
        safety_snapshot: dict,
    ) -> str:
        """Log a skipped signal. Returns the log ID."""

    async def log_outcome(
        self,
        order_id: str,
        outcome: OutcomeContext,
    ) -> str:
        """Log trade outcome when market resolves. Returns the log ID."""

    async def get_recent_trades(self, limit: int = 20) -> list[dict]:
        """Fetch recent trade logs for dashboard."""

    async def get_session_summary(self, session_id: str) -> dict:
        """Returns summary stats for a session: trade count, win rate, P&L, etc."""

    async def get_skip_summary(self, session_id: str) -> dict:
        """Returns skip reason breakdown for a session."""
```

---

## Settings (added to src/config/settings.py)

```python
# Rich Logging
LOG_ENABLED: bool = True                        # Master switch
LOG_SKIP_SIGNALS: bool = True                   # Log skipped signals (can be noisy)
LOG_BATCH_SIZE: int = 1                         # Flush every N logs (1 = immediate)
TRADING_MODE: str = "paper"                     # "paper" | "live"
```

---

## Testing Requirements

1. **Trade logging tests:**
   - Log trade with all fields → record created in Supabase
   - All fields correctly mapped to columns
   - raw_data contains full JSON
   - Returned log ID is valid

2. **Skip logging tests:**
   - Log skip with reason → record created
   - All standard skip reasons produce valid records
   - Safety snapshot captured correctly

3. **Outcome logging tests:**
   - Log outcome → updates existing trade record
   - P&L calculated correctly
   - signal_was_correct derived from resolution vs side

4. **Session summary tests:**
   - Summary returns correct trade count
   - Summary returns correct win rate (wins / total outcomes)
   - Summary returns correct total P&L

5. **Skip summary tests:**
   - Breakdown by skip reason correct
   - Counts per reason correct

6. **Edge cases:**
   - Log with missing optional fields → succeeds with nulls
   - Log with LOG_ENABLED=False → no-op
   - Log with LOG_SKIP_SIGNALS=False → skips not logged

---

## Weekly Analysis Queries (for future automation)

These queries run against the trade_logs table to drive parameter tuning:

```sql
-- Average signal age (latency target)
SELECT AVG(signal_age_ms) FROM trade_logs WHERE event_type = 'trade';

-- Average edge decay (speed priority)
SELECT AVG(edge_decay) FROM trade_logs WHERE event_type = 'trade' AND edge_decay IS NOT NULL;

-- Win rate by time of day (scheduling)
SELECT EXTRACT(HOUR FROM timestamp) AS hour, 
       AVG(CASE WHEN signal_was_correct THEN 1.0 ELSE 0.0 END) AS win_rate
FROM trade_logs WHERE event_type = 'outcome'
GROUP BY hour ORDER BY hour;

-- Skip reason breakdown (safety tuning)
SELECT skip_reason, COUNT(*) FROM trade_logs WHERE event_type = 'skip'
GROUP BY skip_reason ORDER BY COUNT(*) DESC;

-- Daily P&L curve
SELECT DATE(timestamp), SUM(pnl_usd) FROM trade_logs 
WHERE event_type = 'outcome' GROUP BY DATE(timestamp) ORDER BY DATE(timestamp);
```

These will be automated in Phase 7 (Learning & Feedback Loop). For now they can be run manually in Supabase SQL editor.

---

## Integration Points

- **Signal Engine** → calls `log_skip()` when signal doesn't meet threshold
- **Order Manager** → calls `log_trade()` after order placed
- **Paper Trading Engine** → calls `log_outcome()` when simulated market resolves
- **Circuit Breaker** → provides `circuit_breaker_status` for safety snapshot
- **Rate Limiter** → provides `headroom` for safety snapshot
- **Position Sizer** → provides kelly/cap fields for order context
- **Dashboard** → calls `get_recent_trades()` and `get_session_summary()`

---

## Key Principle

> Log wins and losses with identical detail. You learn more from understanding WHY you lost than from celebrating that you won. The skip log is just as valuable as the trade log — it shows what the bot chose NOT to do, and whether that was the right call.

---

*Rich logging is the foundation of the learning loop. Without it, the bot makes the same mistakes forever.*
