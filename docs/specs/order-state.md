# Order State Management — Component Spec
### Concern 8 | Priority: Paper Trading (must-have before any trading)

---

## Purpose

Tracks every order through its complete lifecycle from creation to terminal state. Prevents duplicate orders, detects stuck transactions, handles partial fills, and ensures the bot always knows its true position. Without this, the bot is blind to what it owns.

---

## Order State Machine

```
                    ┌──────────┐
                    │ CREATED  │  ← Decision made, order prepared
                    └────┬─────┘
                         │
                    ┌────▼─────┐
               ┌────│SUBMITTED │────┐
               │    └────┬─────┘    │
               │         │          │
          ┌────▼───┐ ┌───▼────┐ ┌──▼─────┐
          │REJECTED│ │PENDING │ │ FAILED │
          └────────┘ └───┬────┘ └────────┘
                         │
                    ┌────▼─────┐
                    │CONFIRMED │  ← On blockchain, waiting for fill
                    └────┬─────┘
                         │
               ┌─────────┼──────────┐
               │         │          │
          ┌────▼───┐ ┌───▼────┐ ┌──▼──────┐
          │PARTIAL │ │ FILLED │ │CANCELLED│
          └────┬───┘ └────────┘ └─────────┘
               │
          ┌────▼───┐
          │EXPIRED │  ← Timed out waiting for full fill
          └────────┘
```

**Terminal states** (order is done, no more transitions): `FILLED`, `CANCELLED`, `REJECTED`, `EXPIRED`, `FAILED`

**Active states** (order still in progress): `CREATED`, `SUBMITTED`, `PENDING`, `CONFIRMED`, `PARTIAL`

---

## Valid State Transitions

| From | To | Trigger |
|---|---|---|
| CREATED | SUBMITTED | Order sent to Polymarket API |
| CREATED | FAILED | Error before submission (validation, rate limit) |
| SUBMITTED | PENDING | API accepted, returned order ID |
| SUBMITTED | REJECTED | API rejected (insufficient funds, market closed) |
| SUBMITTED | FAILED | Network error, timeout on submission |
| PENDING | CONFIRMED | Transaction on blockchain |
| PENDING | FAILED | Blockchain transaction failed |
| PENDING | EXPIRED | Confirmation timeout (30s) |
| CONFIRMED | FILLED | Fully filled |
| CONFIRMED | PARTIAL | Partially filled |
| CONFIRMED | CANCELLED | Cancelled by bot or exchange |
| PARTIAL | FILLED | Remaining shares filled |
| PARTIAL | CANCELLED | Remainder cancelled (below min_fill_ratio) |
| PARTIAL | EXPIRED | Timeout waiting for remaining fill |

**Invalid transitions are rejected** — any attempt to go from a terminal state to another state raises an error and logs it.

---

## Duplicate Order Prevention

Before placing any order, check Redis for existing orders on the same market + side that are in active (non-terminal) states.

```
Duplicate check key: dup:{market_id}:{side}

Before every order:
  1. GET dup:{market_id}:{side}
  2. IF exists AND value is an active-state order_id:
     → Verify the order is truly still active (GET order:{order_id}:state)
     → IF active: SKIP new order, log "DUPLICATE_PREVENTED"
     → IF terminal: clean up stale key, proceed with new order
  3. IF not exists:
     → SET dup:{market_id}:{side} = new_order_id (TTL 300s)
     → Proceed with order
```

---

## Order Timeout / Confirmation Polling

After submission, poll for confirmation:

```
After SUBMITTED → PENDING:
  Poll every 2 seconds for up to 30 seconds
  
  IF confirmed within 30s:
    → Transition to CONFIRMED
  IF not confirmed after 30s:
    → Transition to EXPIRED
    → Telegram: "⚠️ ORDER EXPIRED: {order_id} not confirmed after 30s"
    → Clean up duplicate prevention key
```

---

## Partial Fill Handling

```
On PARTIAL fill:
  filled_ratio = filled_shares / total_shares
  
  IF filled_ratio >= min_fill_ratio (default 0.8):
    → Wait for remainder (up to 30s more)
  IF filled_ratio < min_fill_ratio:
    → Cancel remainder
    → Log: "PARTIAL_CANCEL: filled {filled}/{total} ({ratio}%)"
  
  Update position tracking with actual filled amount
```

---

## Retry Logic

| Error Type | Retryable | Action |
|---|---|---|
| Gas too low | Yes | Retry with higher gas price (1.5× network) |
| Nonce conflict | Yes | Retry with correct nonce |
| Network timeout | Yes | Retry once after 2s |
| Insufficient funds | No | Log + alert, do not retry |
| Market closed | No | Log + alert, do not retry |
| Position limit reached | No | Log + alert, do not retry |
| API rate limited | Yes | Handled by Rate Limiter (Concern 2) |

```
Max retries per order: 2
After 2 failed retries: mark as FAILED, alert, move on
```

---

## Redis Keys

| Key | Type | TTL | Purpose |
|---|---|---|---|
| `order:{order_id}:state` | STRING | 86400s (24h) | Current state |
| `order:{order_id}:data` | JSON STRING | 86400s (24h) | Full order data |
| `order:{order_id}:history` | LIST | 86400s (24h) | State transition log |
| `dup:{market_id}:{side}` | STRING (order_id) | 300s (5min) | Duplicate prevention |
| `orders:active` | SET | None | Set of all active order IDs |

---

## Supabase Table: order_state_transitions

```sql
CREATE TABLE order_state_transitions (
    id UUID DEFAULT gen_random_uuid() PRIMARY KEY,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT now(),
    order_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    from_state TEXT NOT NULL,
    to_state TEXT NOT NULL,
    reason TEXT,
    context JSONB NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX idx_ost_order_id ON order_state_transitions(order_id);
CREATE INDEX idx_ost_timestamp ON order_state_transitions(timestamp);
CREATE INDEX idx_ost_session_id ON order_state_transitions(session_id);
```

---

## Startup Reconciliation

On bot startup, before any trading begins:

```
1. GET all members of orders:active set
2. For each active order:
   a. Check actual state on Polymarket API (in live mode)
   b. In paper mode: mark any SUBMITTED/PENDING as EXPIRED
   c. Fix discrepancies: update Redis to match reality
   d. Log every reconciliation action
3. Clean up any stale duplicate prevention keys
4. Telegram: "✅ Startup reconciliation complete: {n} orders reconciled"
```

---

## File Structure

```
src/safety/order_state.py           ← Main implementation
tests/unit/test_order_state.py      ← Unit tests
scripts/setup_db.py                 ← Add order_state_transitions table
docs/specs/order-state.md           ← This spec
```

---

## Class Design

```python
class OrderState(str, Enum):
    CREATED = "CREATED"
    SUBMITTED = "SUBMITTED"
    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    PARTIAL = "PARTIAL"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    FAILED = "FAILED"

TERMINAL_STATES = {OrderState.FILLED, OrderState.CANCELLED, OrderState.REJECTED, 
                   OrderState.EXPIRED, OrderState.FAILED}

ACTIVE_STATES = {OrderState.CREATED, OrderState.SUBMITTED, OrderState.PENDING,
                 OrderState.CONFIRMED, OrderState.PARTIAL}

# Valid transitions map
VALID_TRANSITIONS: dict[OrderState, set[OrderState]] = {
    OrderState.CREATED: {OrderState.SUBMITTED, OrderState.FAILED},
    OrderState.SUBMITTED: {OrderState.PENDING, OrderState.REJECTED, OrderState.FAILED},
    OrderState.PENDING: {OrderState.CONFIRMED, OrderState.FAILED, OrderState.EXPIRED},
    OrderState.CONFIRMED: {OrderState.FILLED, OrderState.PARTIAL, OrderState.CANCELLED},
    OrderState.PARTIAL: {OrderState.FILLED, OrderState.CANCELLED, OrderState.EXPIRED},
}


@dataclass
class Order:
    order_id: str
    session_id: str
    market_id: str
    side: str                    # "YES" | "NO"
    shares: int
    entry_price: float
    size_usd: float
    state: OrderState
    created_at: str              # ISO timestamp
    submitted_at: str | None = None
    confirmed_at: str | None = None
    filled_at: str | None = None
    filled_shares: int = 0
    fill_price: float | None = None
    tx_hash: str | None = None
    error: str | None = None
    retry_count: int = 0


class OrderManager:
    def __init__(self, redis_client, supabase_client, telegram, settings):
        ...

    async def create_order(
        self, market_id: str, side: str, shares: int, 
        entry_price: float, size_usd: float, session_id: str
    ) -> Order:
        """Create a new order. Checks for duplicates first.
        Returns Order in CREATED state or raises DuplicateOrderError."""

    async def transition(self, order_id: str, new_state: OrderState, 
                         reason: str = "", context: dict | None = None) -> Order:
        """Transition order to new state. Validates transition is legal.
        Logs to Redis history + Supabase. Returns updated Order."""

    async def check_duplicate(self, market_id: str, side: str) -> str | None:
        """Returns active order_id if duplicate exists, None otherwise."""

    async def get_order(self, order_id: str) -> Order | None:
        """Fetch order from Redis."""

    async def get_active_orders(self) -> list[Order]:
        """Returns all orders in active (non-terminal) states."""

    async def handle_partial_fill(self, order_id: str, filled_shares: int) -> str:
        """Decide whether to wait or cancel remainder.
        Returns 'wait' or 'cancel'."""

    async def reconcile_on_startup(self, session_id: str) -> dict:
        """Reconcile Redis state on startup. Returns summary."""

    async def cleanup_terminal(self, order_id: str) -> None:
        """Remove duplicate prevention key for terminal orders."""
```

---

## Settings (added to src/config/settings.py)

```python
# Order State Management
OS_CONFIRMATION_POLL_INTERVAL_S: float = 2.0     # Poll every 2s
OS_CONFIRMATION_TIMEOUT_S: float = 30.0           # Timeout after 30s
OS_MIN_FILL_RATIO: float = 0.8                    # Cancel remainder if < 80% filled
OS_MAX_RETRIES: int = 2                            # Max retries per order
OS_ORDER_TTL_S: int = 86400                        # 24h TTL for order data in Redis
OS_DUPLICATE_TTL_S: int = 300                      # 5min TTL for duplicate prevention
```

---

## Testing Requirements

1. **State machine tests:**
   - Valid transition CREATED → SUBMITTED succeeds
   - Valid transition SUBMITTED → PENDING succeeds
   - Invalid transition FILLED → SUBMITTED raises error
   - Invalid transition REJECTED → PENDING raises error
   - All valid transitions from the map work
   - Terminal states reject all transitions

2. **Duplicate prevention tests:**
   - First order on market+side → allowed
   - Second order on same market+side with active first → blocked
   - After first order reaches terminal state → second order allowed
   - Different market → allowed (no interference)
   - Different side on same market → allowed

3. **Order lifecycle tests:**
   - Full happy path: CREATED → SUBMITTED → PENDING → CONFIRMED → FILLED
   - Rejection path: CREATED → SUBMITTED → REJECTED
   - Timeout path: CREATED → SUBMITTED → PENDING → EXPIRED
   - Failure path: CREATED → FAILED

4. **Partial fill tests:**
   - 90% filled (above 80% threshold) → wait for remainder
   - 50% filled (below threshold) → cancel remainder
   - Exact threshold (80%) → wait

5. **Reconciliation tests:**
   - Active orders on startup → marked as EXPIRED in paper mode
   - Terminal orders → left unchanged
   - Empty active set → clean reconciliation

6. **History tracking:**
   - Every transition appended to order history list
   - History retrievable for any order
   - Supabase receives every transition

---

## Integration Points

- **Signal Engine** → decides to trade → calls `create_order()`
- **Order Manager** → calls `transition()` through lifecycle
- **Circuit Breaker** → checked before `create_order()`
- **Position Sizer** → provides shares + size_usd to `create_order()`
- **Rate Limiter** → checked before API submission
- **Trade Logger** → logs order state + transitions
- **Dashboard** → calls `get_active_orders()` for live display

---

*If the bot doesn't know what it owns, every other safety system is built on sand.*
