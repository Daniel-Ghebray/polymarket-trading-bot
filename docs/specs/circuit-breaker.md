# Circuit Breaker — Component Spec
### Concern 6 | Priority: Paper Trading (must-have before any trading)

---

## Purpose

Automatic kill switch that halts all trading when something is wrong — runaway bugs, degraded signals, excessive losses, or infrastructure slowdown. Protects capital by stopping fast, not by being smart.

---

## Four Independent Breakers

Each breaker operates independently. **Any one** can halt trading. They do not interfere with each other.

### 1. VELOCITY BREAKER — "Too many trades too fast"

| Parameter | Value | Redis Key |
|---|---|---|
| Max trades per minute | 10 | `cb:velocity:minute` |
| Max trades per hour | 50 | `cb:velocity:hour` |
| Auto-reset after | 15 minutes | `cb:velocity:reset_at` |
| Requires manual reset | No | — |

**Trigger logic:**
```
On every trade placed:
  INCR cb:velocity:minute (TTL 60s)
  INCR cb:velocity:hour (TTL 3600s)
  
  IF cb:velocity:minute > 10 OR cb:velocity:hour > 50:
    → TRIP velocity breaker
    → Set cb:velocity:reset_at = now + 15min
    → Telegram: "🚨 VELOCITY BREAKER: {count} trades in {window}"
    → Log to Supabase: circuit_breaker_events table
```

---

### 2. LOSS BREAKER — "Too much money lost too fast"

| Parameter | Value | Redis Key |
|---|---|---|
| Max hourly loss | -2% of capital | `cb:loss:hourly_pnl` |
| Max daily loss | -5% of capital | `cb:loss:daily_pnl` |
| Max total drawdown | -10% of capital | `cb:loss:total_drawdown` |
| Auto-reset | No — manual only | — |
| Requires manual reset | Yes | `cb:loss:manual_reset` |

**Trigger logic:**
```
On every trade outcome (fill or close):
  Update cb:loss:hourly_pnl (TTL 3600s)
  Update cb:loss:daily_pnl (TTL 86400s)
  Update cb:loss:total_drawdown (no TTL — tracks peak-to-trough)
  
  IF hourly_pnl < -(capital * 0.02)
     OR daily_pnl < -(capital * 0.05)
     OR total_drawdown < -(capital * 0.10):
    → TRIP loss breaker
    → Telegram: "🚨 LOSS BREAKER: Down {pct}% {period}. Manual reset required."
    → Log to Supabase
    → Bot will NOT resume until human calls reset_loss_breaker()
```

---

### 3. ACCURACY BREAKER — "Signal quality degraded"

| Parameter | Value | Redis Key |
|---|---|---|
| Window size | Last 20 trades | `cb:accuracy:outcomes` (Redis list) |
| Min win rate | 30% | — |
| Auto-reset | No — manual only | — |
| Requires manual reset | Yes | `cb:accuracy:manual_reset` |

**Trigger logic:**
```
On every trade outcome:
  RPUSH cb:accuracy:outcomes "WIN" or "LOSS"
  LTRIM cb:accuracy:outcomes to last 20 entries
  
  IF len(outcomes) >= 20:
    win_rate = count("WIN") / 20
    IF win_rate < 0.30:
      → TRIP accuracy breaker
      → Telegram: "🚨 ACCURACY BREAKER: Win rate {pct}% last 20 trades"
      → Log to Supabase
      → Requires manual reset
```

---

### 4. LATENCY BREAKER — "System too slow to trade safely"

| Parameter | Value | Redis Key |
|---|---|---|
| Max execution latency | 500ms | — |
| Consecutive failures to trip | 3 | `cb:latency:consecutive_slow` |
| Auto-reset after | 5 minutes | `cb:latency:reset_at` |
| Requires manual reset | No | — |

**Trigger logic:**
```
On every trade execution:
  Record execution_latency_ms
  
  IF execution_latency_ms > 500:
    INCR cb:latency:consecutive_slow
  ELSE:
    SET cb:latency:consecutive_slow = 0
  
  IF cb:latency:consecutive_slow >= 3:
    → TRIP latency breaker
    → Set cb:latency:reset_at = now + 5min
    → Telegram: "🚨 LATENCY BREAKER: {latency}ms (3 consecutive)"
    → Log to Supabase
```

---

## Global State

```
Redis key: cb:status = "TRADING" | "HALTED"

Before EVERY trade attempt:
  1. GET cb:status
  2. If "HALTED" → skip trade, log reason
  3. If "TRADING" → check individual breaker states → proceed if all clear

When ANY breaker trips:
  SET cb:status = "HALTED"
  SET cb:tripped_by = "{breaker_name}"
  SET cb:tripped_at = "{timestamp}"
```

---

## Reset Logic

| Breaker | Reset Type | How |
|---|---|---|
| Velocity | Auto | After 15min timeout expires |
| Loss | Manual | Call `reset_breaker("loss")` — requires human |
| Accuracy | Manual | Call `reset_breaker("accuracy")` — requires human |
| Latency | Auto | After 5min timeout expires |

**Manual reset** — exposed via:
1. CLI command: `python scripts/reset_breaker.py --breaker loss`
2. Telegram command (future): `/reset loss`

On reset: Telegram confirmation: "✅ {breaker} breaker reset by {method}. Trading resumed."

---

## File Structure

```
src/safety/circuit_breaker.py    ← Main implementation
tests/unit/test_circuit_breaker.py ← Unit tests
scripts/reset_breaker.py          ← Manual reset CLI
docs/specs/circuit-breaker.md     ← This spec (committed to repo)
```

---

## Class Design

```python
class CircuitBreaker:
    def __init__(self, redis_client, telegram, settings):
        ...

    async def check_can_trade(self) -> tuple[bool, str | None]:
        """Check if trading is allowed. Returns (allowed, reason_if_blocked)."""
        # 1. Check global status
        # 2. Check auto-reset timeouts (velocity, latency)
        # 3. Return result

    async def record_trade(self) -> None:
        """Called on every trade placed. Updates velocity counters."""

    async def record_outcome(self, pnl_usd: float, won: bool) -> None:
        """Called on every trade outcome. Updates loss + accuracy breakers."""

    async def record_latency(self, latency_ms: float) -> None:
        """Called on every execution. Updates latency breaker."""

    async def reset_breaker(self, breaker: str) -> bool:
        """Manual reset. Only works for loss and accuracy breakers."""

    async def get_status(self) -> dict:
        """Returns full status of all 4 breakers for dashboard/logging."""

    async def _trip(self, breaker: str, reason: str, context: dict) -> None:
        """Internal: trip a breaker, update Redis, alert Telegram, log to Supabase."""
```

---

## Supabase Table: circuit_breaker_events

```sql
CREATE TABLE circuit_breaker_events (
    id UUID DEFAULT gen_random_uuid() PRIMARY KEY,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT now(),
    session_id TEXT NOT NULL,
    breaker_type TEXT NOT NULL,          -- velocity | loss | accuracy | latency
    event_type TEXT NOT NULL,            -- tripped | reset | auto_reset
    reason TEXT NOT NULL,
    context JSONB NOT NULL DEFAULT '{}', -- full state snapshot
    reset_by TEXT,                       -- cli | telegram | auto | null
    created_at TIMESTAMPTZ DEFAULT now()
);
```

---

## Settings (added to src/config/settings.py)

```python
# Circuit Breaker
CB_VELOCITY_MAX_PER_MINUTE: int = 10
CB_VELOCITY_MAX_PER_HOUR: int = 50
CB_VELOCITY_RESET_SECONDS: int = 900          # 15 minutes

CB_LOSS_MAX_HOURLY_PCT: float = 0.02          # 2%
CB_LOSS_MAX_DAILY_PCT: float = 0.05           # 5%
CB_LOSS_MAX_DRAWDOWN_PCT: float = 0.10        # 10%

CB_ACCURACY_WINDOW: int = 20                   # last N trades
CB_ACCURACY_MIN_WIN_RATE: float = 0.30         # 30%

CB_LATENCY_MAX_MS: float = 500.0
CB_LATENCY_CONSECUTIVE_FAILURES: int = 3
CB_LATENCY_RESET_SECONDS: int = 300            # 5 minutes

PAPER_TRADING_CAPITAL: float = 5000.0          # $5,000 simulated
```

---

## Testing Requirements

1. **Unit tests** (mock Redis, mock Telegram):
   - Velocity breaker trips at 11th trade in 1 minute
   - Velocity breaker trips at 51st trade in 1 hour
   - Loss breaker trips at -2% hourly
   - Loss breaker trips at -5% daily
   - Loss breaker requires manual reset (auto-check still blocked)
   - Accuracy breaker trips when win rate drops below 30%
   - Accuracy breaker doesn't trip with fewer than 20 trades
   - Latency breaker trips after 3 consecutive slow executions
   - Latency breaker resets counter on a fast execution
   - Global status returns HALTED when any breaker is tripped
   - Manual reset works for loss/accuracy, rejected for velocity/latency
   - Auto-reset works after timeout for velocity/latency

2. **Simulation tests** (in paper trading):
   - Simulate rapid-fire trades → velocity breaker trips
   - Simulate losing streak → loss breaker trips
   - Simulate bad signals → accuracy breaker trips
   - Simulate slow network → latency breaker trips

---

## Integration Points

- **Signal Engine** → calls `check_can_trade()` before every order
- **Order Manager** → calls `record_trade()` on every submission
- **Trade Logger** → calls `record_outcome()` on every fill/close
- **Execution Engine** → calls `record_latency()` on every execution
- **Dashboard** → calls `get_status()` for display
- **CLI** → calls `reset_breaker()` for manual intervention

---

*This is the first line of defense. If the circuit breaker doesn't work, nothing else matters.*
