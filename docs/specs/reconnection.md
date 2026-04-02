# Reconnection Logic — Component Spec
### Concern 4 | Priority: Paper Trading (must-have before any trading)

---

## Purpose

WebSocket connections drop silently. Without reconnection logic, the bot goes blind — no prices, no signals, no trades — while appearing to run normally. This is one of the most dangerous failure modes because everything looks fine from the outside.

---

## Two Independent Monitors

Each data feed has its own independent reconnection handler. A Binance disconnect must never affect Polymarket, and vice versa.

| Feed | Connection Type | Heartbeat Timeout | Max Reconnect Attempts |
|---|---|---|---|
| Binance BTC price | WebSocket | 5 seconds | 10 |
| Polymarket midpoint | HTTP polling | 10 seconds | 10 |

---

## Heartbeat Monitor

Each feed reports its last message timestamp to the monitor. If no message arrives within the timeout, the connection is considered dead.

```
For each registered feed:
  Every 1 second:
    time_since_last = now() - last_message_timestamp
    
    IF time_since_last > heartbeat_timeout:
      → Mark feed as DISCONNECTED
      → Log: "HEARTBEAT_MISS: {feed} no message for {time_since_last}s"
      → Trigger reconnection
    
    IF time_since_last <= heartbeat_timeout:
      → Feed is HEALTHY
```

### Redis Keys for Heartbeat

| Key | Type | Purpose |
|---|---|---|
| `feed:{name}:last_message` | STRING (timestamp) | Last message time |
| `feed:{name}:status` | STRING | `CONNECTED` / `DISCONNECTED` / `RECONNECTING` |
| `feed:{name}:uptime_start` | STRING (timestamp) | When current uptime streak began |
| `feed:{name}:disconnect_count` | INT (TTL 86400s) | Daily disconnect counter |

---

## Reconnection with Exponential Backoff

When a feed is detected as disconnected:

```
attempt = 0
max_attempts = 10

WHILE attempt < max_attempts:
    wait_seconds = min(2 ^ attempt, 60)    # 1, 2, 4, 8, 16, 32, 60, 60, 60, 60
    
    Log: "RECONNECT: {feed} attempt {attempt+1}/{max_attempts}, waiting {wait_seconds}s"
    SET feed:{name}:status = "RECONNECTING"
    
    SLEEP wait_seconds
    
    TRY:
        reconnect to feed
        verify first message received
        
        → SET feed:{name}:status = "CONNECTED"
        → SET feed:{name}:last_message = now()
        → SET feed:{name}:uptime_start = now()
        → Log: "RECONNECTED: {feed} after {attempt+1} attempts"
        → Telegram: "✅ {feed} reconnected after {total_downtime}s"
        → RETURN success
    
    EXCEPT:
        attempt += 1
        Log: "RECONNECT_FAILED: {feed} attempt {attempt}/{max_attempts}"

After max_attempts:
    → SET feed:{name}:status = "DISCONNECTED"
    → Telegram: "🚨 CRITICAL: Cannot reconnect to {feed} after {max_attempts} attempts. Trading paused."
    → Trigger circuit breaker (via callback)
    → INCR feed:{name}:disconnect_count
```

---

## Post-Reconnect Validation

After a successful reconnection, do NOT immediately resume trading. First verify data freshness:

```
After reconnect:
  1. Wait for first message from feed
  2. Check message timestamp is within 2 seconds of now
     → IF stale: disconnect and retry (data source may be lagging)
  3. For Binance: verify price is within 5% of last known price
     → IF huge gap: log warning, proceed cautiously
  4. Update Redis with fresh price data
  5. Log: "VALIDATED: {feed} data is fresh, resuming"
  6. Resume trading signals from this feed
```

---

## Uptime Tracking

Track daily uptime per feed. Alert if below 99%.

```
On every heartbeat check (1 second):
  IF feed is CONNECTED:
    INCR feed:{name}:uptime_seconds (TTL 86400s)
  
  total_seconds_today = time since midnight UTC
  uptime_pct = feed:{name}:uptime_seconds / total_seconds_today
  
  IF uptime_pct < 0.99 AND NOT already_alerted_today:
    → Telegram: "⚠️ UPTIME WARNING: {feed} at {uptime_pct}% today (target 99%)"
    → SET feed:{name}:uptime_alerted = 1 (TTL until midnight)
```

---

## Feed Registration

The reconnection manager doesn't know how to connect to specific feeds — that's the job of each feed client (binance.py, polymarket.py). Instead, each feed registers a reconnect callback.

```python
# In binance.py startup:
reconnection_manager.register_feed(
    name="binance_btc",
    heartbeat_timeout_s=5.0,
    reconnect_callback=self._reconnect,    # async function that reconnects
    validate_callback=self._validate_data,  # async function that checks data freshness
)

# In polymarket.py startup:
reconnection_manager.register_feed(
    name="polymarket_midpoint",
    heartbeat_timeout_s=10.0,
    reconnect_callback=self._reconnect,
    validate_callback=self._validate_data,
)
```

---

## Disconnect Event Logging

Every disconnect and reconnect is logged to Supabase for post-mortem analysis.

### Supabase Table: connection_events

```sql
CREATE TABLE connection_events (
    id UUID DEFAULT gen_random_uuid() PRIMARY KEY,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT now(),
    session_id TEXT NOT NULL,
    feed_name TEXT NOT NULL,
    event_type TEXT NOT NULL,            -- 'disconnected' | 'reconnecting' | 'reconnected' | 'failed'
    attempt_number INT,
    downtime_seconds FLOAT,
    error TEXT,
    context JSONB NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX idx_ce_feed ON connection_events(feed_name);
CREATE INDEX idx_ce_timestamp ON connection_events(timestamp);
CREATE INDEX idx_ce_session_id ON connection_events(session_id);
```

---

## File Structure

```
src/safety/reconnection.py          ← Main implementation
tests/unit/test_reconnection.py     ← Unit tests
scripts/setup_db.py                 ← Add connection_events table
docs/specs/reconnection.md          ← This spec
```

---

## Class Design

```python
@dataclass
class FeedConfig:
    name: str
    heartbeat_timeout_s: float
    reconnect_callback: Callable[[], Awaitable[bool]]   # Returns True on success
    validate_callback: Callable[[], Awaitable[bool]]     # Returns True if data fresh
    max_reconnect_attempts: int = 10


class ReconnectionManager:
    def __init__(self, redis_client, supabase_client, telegram, settings):
        self._feeds: dict[str, FeedConfig] = {}
        self._running: bool = False
        ...

    def register_feed(self, config: FeedConfig) -> None:
        """Register a feed for heartbeat monitoring."""

    async def report_message(self, feed_name: str) -> None:
        """Called by feed clients on every received message.
        Updates last_message timestamp in Redis."""

    async def start_monitoring(self) -> None:
        """Start the heartbeat check loop. Runs as background asyncio task."""

    async def stop_monitoring(self) -> None:
        """Stop monitoring. Used during shutdown."""

    async def _check_heartbeats(self) -> None:
        """Check all feeds. Trigger reconnection for any that missed heartbeat."""

    async def _reconnect_feed(self, feed_name: str) -> bool:
        """Exponential backoff reconnection for a single feed.
        Returns True if reconnected, False if all attempts exhausted."""

    async def _validate_feed(self, feed_name: str) -> bool:
        """Post-reconnect data freshness check."""

    async def get_feed_status(self) -> dict:
        """Returns status of all feeds for dashboard."""

    async def get_uptime_stats(self) -> dict:
        """Returns uptime percentage per feed for dashboard."""


@dataclass
class FeedStatus:
    name: str
    status: str                  # "CONNECTED" | "DISCONNECTED" | "RECONNECTING"
    last_message_age_ms: float
    uptime_pct_today: float
    disconnect_count_today: int
    current_reconnect_attempt: int | None = None
```

---

## Settings (added to src/config/settings.py)

```python
# Reconnection Logic
RC_HEARTBEAT_CHECK_INTERVAL_S: float = 1.0      # Check heartbeats every 1s
RC_DEFAULT_HEARTBEAT_TIMEOUT_S: float = 5.0      # Default timeout per feed
RC_MAX_RECONNECT_ATTEMPTS: int = 10
RC_MAX_BACKOFF_S: float = 60.0                   # Cap backoff at 60s
RC_UPTIME_ALERT_THRESHOLD: float = 0.99          # Alert below 99%
RC_DATA_FRESHNESS_TOLERANCE_S: float = 2.0       # Max age of first post-reconnect message
```

---

## Testing Requirements

1. **Heartbeat detection tests:**
   - Message within timeout → feed HEALTHY
   - No message for > timeout → feed DISCONNECTED
   - Message resumes → feed back to CONNECTED

2. **Reconnection backoff tests:**
   - Attempt 1 → wait 1s
   - Attempt 2 → wait 2s
   - Attempt 5 → wait 16s
   - Attempt 8 → wait 60s (capped)
   - Successful reconnect → status CONNECTED, Telegram sent

3. **Max attempts exhausted:**
   - 10 failed attempts → status DISCONNECTED
   - Telegram critical alert sent
   - Circuit breaker triggered

4. **Feed isolation:**
   - Binance disconnect → Polymarket still CONNECTED
   - Polymarket disconnect → Binance still CONNECTED

5. **Post-reconnect validation:**
   - Fresh data → validated, trading resumes
   - Stale data → reconnect retried

6. **Uptime tracking:**
   - 100% uptime → no alert
   - Below 99% → alert sent
   - Alert only sent once per day per feed

7. **Event logging:**
   - Disconnect → event logged to Supabase
   - Reconnect → event logged with downtime duration
   - Failed reconnect → event logged with error

---

## Integration Points

- **Binance WebSocket client** → registers feed, calls `report_message()` on every tick
- **Polymarket client** → registers feed, calls `report_message()` on every poll response
- **Circuit Breaker** → reconnection manager triggers CB after max attempts exhausted
- **Trade Logger** → logs disconnect/reconnect events
- **Dashboard** → calls `get_feed_status()` and `get_uptime_stats()`
- **Main bot loop** → calls `start_monitoring()` on startup, `stop_monitoring()` on shutdown

---

*A bot that can't see prices is worse than a bot that's turned off — at least a turned-off bot doesn't make blind trades.*
