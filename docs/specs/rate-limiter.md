# Rate Limiting — Component Spec
### Concern 2 | Priority: Paper Trading (must-have before any trading)

---

## Purpose

Prevents the bot from exceeding API request limits on any exchange. Exceeding limits results in temporary blocks, IP bans, or permanent account suspension. Rate limiting must be invisible to the trading logic — it simply waits or rejects, never crashes.

---

## Known API Limits

| Exchange | Endpoint Type | Limit | Window |
|---|---|---|---|
| Binance | Price/market data | 1,200 requests | per minute |
| Binance | Orders | 10 requests | per second |
| Polymarket | Orders (CLOB) | 10 requests | per second |
| Polymarket | Market data | 20 requests | per second |

These are starting values. The bot must be configured to handle different limits per exchange and per endpoint type.

---

## Architecture

### Per-Exchange, Per-Endpoint Counters

Each exchange+endpoint pair gets its own independent Redis counter. Binance limits never affect Polymarket. Order limits never affect price data limits.

```
Redis key pattern: rate:{exchange}:{endpoint_type}
TTL: matches the window (1s for per-second, 60s for per-minute)

Examples:
  rate:binance:market_data   → TTL 60s, limit 1200
  rate:binance:orders        → TTL 1s,  limit 10
  rate:polymarket:orders     → TTL 1s,  limit 10
  rate:polymarket:market_data → TTL 1s, limit 20
```

---

## Request Flow

```
Before every API request:
  1. Build key: rate:{exchange}:{endpoint_type}
  2. GET current count from Redis
  3. IF count >= limit:
       → Calculate wait time (TTL remaining on key)
       → IF wait time < max_wait (default 2s): sleep and retry
       → IF wait time >= max_wait: reject request, return RateLimitExceeded
       → Log: "RATE_LIMITED: {exchange}:{endpoint} at {count}/{limit}"
  4. IF count < limit:
       → INCR counter (with TTL set on first increment)
       → Proceed with request
       → Return result
```

---

## Exponential Backoff on 429 Responses

Even with local rate limiting, the exchange may return HTTP 429 (Too Many Requests). Handle gracefully:

```
On HTTP 429 response:
  attempt = 1
  WHILE attempt <= 5:
    wait_seconds = 2 ^ (attempt - 1)    # 1, 2, 4, 8, 16
    Log: "429 from {exchange}: retry {attempt}/5, waiting {wait_seconds}s"
    SLEEP wait_seconds
    Retry request
    IF success: return result
    attempt += 1
  
  After 5 failures:
    → Trigger circuit breaker (via callback)
    → Telegram: "🚨 RATE LIMIT CRITICAL: 5 consecutive 429s from {exchange}"
    → Return RateLimitExhausted error
```

---

## Hourly Hit Tracking

Track how often rate limits are hit. If too frequent, the bot is too aggressive.

```
Redis key: rate:hits:{exchange} (TTL 3600s)

On every rate limit hit (local or 429):
  INCR rate:hits:{exchange}
  
  IF rate:hits:{exchange} > 10:
    → Telegram: "⚠️ RATE LIMIT WARNING: {count} hits on {exchange} in last hour"
    → Log warning
    → Only alert once per hour (use rate:hits:{exchange}:alerted flag with TTL 3600s)
```

---

## Redis Keys

| Key | Type | TTL | Purpose |
|---|---|---|---|
| `rate:{exchange}:{endpoint}` | INT | Window size (1s or 60s) | Current request count |
| `rate:hits:{exchange}` | INT | 3600s | Hourly rate limit hit counter |
| `rate:hits:{exchange}:alerted` | FLAG | 3600s | Prevents duplicate hourly alerts |

---

## File Structure

```
src/safety/rate_limiter.py         ← Main implementation
tests/unit/test_rate_limiter.py    ← Unit tests
docs/specs/rate-limiter.md         ← This spec
```

---

## Class Design

```python
@dataclass
class RateLimitConfig:
    exchange: str           # "binance" | "polymarket"
    endpoint_type: str      # "orders" | "market_data"
    max_requests: int       # e.g. 10
    window_seconds: int     # e.g. 1 or 60
    max_wait_seconds: float # max time to wait if limited (default 2.0)


class RateLimiter:
    def __init__(self, redis_client, telegram, settings):
        self._configs: dict[str, RateLimitConfig] = {}
        # Pre-register all known limits from settings
        ...

    def register_limit(self, config: RateLimitConfig) -> None:
        """Register a rate limit for an exchange+endpoint pair."""

    async def acquire(self, exchange: str, endpoint_type: str) -> AcquireResult:
        """Check if request is allowed. Waits briefly if near limit.
        
        Returns:
          AcquireResult(allowed=True, waited_ms=0)
          AcquireResult(allowed=True, waited_ms=150)  # waited for window
          AcquireResult(allowed=False, reason="rate_limited")
        """

    async def record_429(self, exchange: str, endpoint_type: str) -> BackoffResult:
        """Called when exchange returns 429. Handles exponential backoff.
        
        Returns:
          BackoffResult(should_retry=True, wait_seconds=2)
          BackoffResult(should_retry=False, trigger_circuit_breaker=True)
        """

    async def get_headroom(self, exchange: str, endpoint_type: str) -> int:
        """Returns how many requests remain in the current window.
        Used by trade logger for the 'rate_limit_headroom' field."""

    async def get_stats(self) -> dict:
        """Returns rate limit stats for dashboard/logging."""


@dataclass
class AcquireResult:
    allowed: bool
    waited_ms: float = 0.0
    reason: str | None = None
    headroom: int = 0          # remaining requests in window


@dataclass  
class BackoffResult:
    should_retry: bool
    wait_seconds: float = 0.0
    attempt: int = 0
    trigger_circuit_breaker: bool = False
```

---

## Settings (added to src/config/settings.py)

```python
# Rate Limiting
RL_BINANCE_MARKET_DATA_LIMIT: int = 1200      # per minute
RL_BINANCE_MARKET_DATA_WINDOW: int = 60        # seconds
RL_BINANCE_ORDERS_LIMIT: int = 10              # per second
RL_BINANCE_ORDERS_WINDOW: int = 1              # seconds

RL_POLYMARKET_ORDERS_LIMIT: int = 10           # per second
RL_POLYMARKET_ORDERS_WINDOW: int = 1            # seconds
RL_POLYMARKET_MARKET_DATA_LIMIT: int = 20      # per second
RL_POLYMARKET_MARKET_DATA_WINDOW: int = 1       # seconds

RL_MAX_WAIT_SECONDS: float = 2.0               # max wait before rejecting
RL_MAX_429_RETRIES: int = 5                     # max exponential backoff retries
RL_HOURLY_HIT_ALERT_THRESHOLD: int = 10        # alert after this many hits/hour
```

---

## Testing Requirements

1. **Basic acquire tests:**
   - First request → allowed, headroom = limit - 1
   - Request at limit → blocked (allowed = False)
   - Request after TTL expires → allowed again

2. **Per-exchange isolation:**
   - Binance at limit → Polymarket still allowed
   - Polymarket at limit → Binance still allowed
   - Orders at limit → market_data still allowed

3. **Wait behavior:**
   - Near limit with short TTL remaining → waits and succeeds
   - Near limit with long TTL → rejects immediately

4. **429 backoff tests:**
   - First 429 → wait 1s, retry
   - Second 429 → wait 2s, retry
   - Fifth 429 → trigger circuit breaker, no retry

5. **Hourly hit tracking:**
   - 10 hits in an hour → Telegram alert sent
   - 11th hit → no duplicate alert (alerted flag set)
   - After 1 hour → alert can fire again

6. **Headroom reporting:**
   - Fresh window → headroom = max_requests
   - After 5 requests → headroom = max_requests - 5

---

## Integration Points

- **Binance WebSocket** → `acquire("binance", "market_data")` before REST fallbacks
- **Polymarket client** → `acquire("polymarket", "orders")` before every order
- **Polymarket client** → `acquire("polymarket", "market_data")` before every price fetch
- **Order Manager** → calls `record_429()` on HTTP 429 responses
- **Circuit Breaker** → rate limiter triggers CB after 5 consecutive 429s
- **Trade Logger** → logs `headroom` from `get_headroom()` in trade record
- **Dashboard** → calls `get_stats()` for display

---

## Important Note for Paper Trading

During paper trading, we don't actually submit orders to Polymarket — but we DO fetch prices and market data from both Binance and Polymarket APIs. Rate limiting on market data endpoints is still critical. The order rate limiters will be exercised with simulated orders but won't hit real APIs until live trading.

---

*Rate limiting is invisible when working correctly. You only notice it when it's missing — and by then you're banned.*
