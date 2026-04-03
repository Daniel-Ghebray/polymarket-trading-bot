"""Order State Management — full lifecycle tracking for every order.

Implements Concern 8 from the bot safety checklist. Tracks every order
through a strict state machine from CREATED to a terminal state. Redis is
the live primary store; Supabase logs every transition permanently.

State machine:
    CREATED → SUBMITTED → PENDING → CONFIRMED → FILLED
                       ↘ REJECTED      ↘ FAILED    ↘ PARTIAL → FILLED
                       ↘ FAILED              ↘ EXPIRED  ↘ CANCELLED
                                                         ↘ EXPIRED

Terminal states: FILLED, CANCELLED, REJECTED, EXPIRED, FAILED
Active states:   CREATED, SUBMITTED, PENDING, CONFIRMED, PARTIAL

Spec: docs/specs/order-state.md
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from src.alerts.telegram import AlertLevel, TelegramAlerter
from src.storage.supabase_client import SupabaseClient, SupabaseUnavailableError

if TYPE_CHECKING:
    from src.config.settings import Settings
    from src.storage.redis_client import RedisClient

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Redis key constants
# ---------------------------------------------------------------------------
_KEY_ORDER_STATE = "order:{order_id}:state"
_KEY_ORDER_DATA = "order:{order_id}:data"
_KEY_ORDER_HISTORY = "order:{order_id}:history"
_KEY_DUP = "dup:{market_id}:{side}"
_KEY_ORDERS_ACTIVE = "orders:active"
_KEY_SIGNAL_SEEN = "signal:seen:{signal_hash}"

# ---------------------------------------------------------------------------
# Supabase INSERT
# ---------------------------------------------------------------------------
_INSERT_TRANSITION = """
INSERT INTO order_state_transitions
    (order_id, signal_hash, market_id, side, from_state, to_state,
     reason, context, size_usd, entry_price, session_id)
VALUES
    ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10, $11)
"""


# ---------------------------------------------------------------------------
# State machine definitions
# ---------------------------------------------------------------------------
class OrderState(StrEnum):
    """All possible states for a Polymarket order."""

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


TERMINAL_STATES: frozenset[OrderState] = frozenset(
    {
        OrderState.FILLED,
        OrderState.CANCELLED,
        OrderState.REJECTED,
        OrderState.EXPIRED,
        OrderState.FAILED,
    }
)

ACTIVE_STATES: frozenset[OrderState] = frozenset(
    {
        OrderState.CREATED,
        OrderState.SUBMITTED,
        OrderState.PENDING,
        OrderState.CONFIRMED,
        OrderState.PARTIAL,
    }
)

VALID_TRANSITIONS: dict[OrderState, frozenset[OrderState]] = {
    OrderState.CREATED: frozenset({OrderState.SUBMITTED, OrderState.FAILED}),
    # EXPIRED added to SUBMITTED to support startup reconciliation in paper mode
    OrderState.SUBMITTED: frozenset(
        {OrderState.PENDING, OrderState.REJECTED, OrderState.FAILED, OrderState.EXPIRED}
    ),
    OrderState.PENDING: frozenset({OrderState.CONFIRMED, OrderState.FAILED, OrderState.EXPIRED}),
    OrderState.CONFIRMED: frozenset({OrderState.FILLED, OrderState.PARTIAL, OrderState.CANCELLED}),
    OrderState.PARTIAL: frozenset({OrderState.FILLED, OrderState.CANCELLED, OrderState.EXPIRED}),
}


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------
class InvalidStateTransitionError(Exception):
    """Raised when a state transition is not permitted by the state machine."""


class DuplicateOrderError(Exception):
    """Raised when a duplicate order is detected for the same market+side."""


class OrderNotFoundError(Exception):
    """Raised when an order_id does not exist in Redis."""


# ---------------------------------------------------------------------------
# Order dataclass
# ---------------------------------------------------------------------------
@dataclass
class Order:
    """Represents a single order and its lifecycle state.

    Attributes:
        order_id: Unique identifier for this order.
        session_id: Bot session that created the order.
        market_id: Polymarket market condition ID.
        side: "YES" or "NO".
        shares: Number of shares to buy/sell.
        entry_price: Target entry price (0–1 probability scale).
        size_usd: Dollar value of the order.
        state: Current state in the state machine.
        created_at: ISO-8601 timestamp of creation.
        signal_hash: Optional hash of the signal that triggered this order.
        submitted_at: ISO-8601 timestamp of submission.
        confirmed_at: ISO-8601 timestamp of blockchain confirmation.
        filled_at: ISO-8601 timestamp of full fill.
        filled_shares: Shares actually filled so far.
        fill_price: Actual average fill price.
        tx_hash: Blockchain transaction hash.
        error: Error message if the order failed.
        retry_count: Number of submission retries attempted.
    """

    order_id: str
    session_id: str
    market_id: str
    side: str
    shares: int
    entry_price: float
    size_usd: float
    state: OrderState
    created_at: str
    signal_hash: str | None = None
    submitted_at: str | None = None
    confirmed_at: str | None = None
    filled_at: str | None = None
    filled_shares: int = 0
    fill_price: float | None = None
    tx_hash: str | None = None
    error: str | None = None
    retry_count: int = 0

    def to_json(self) -> str:
        """Serialise the order to a JSON string for Redis storage.

        Returns:
            JSON string with all fields; OrderState values stored as strings.
        """
        data = asdict(self)
        data["state"] = self.state.value
        return json.dumps(data)

    @classmethod
    def from_json(cls, raw: str) -> Order:
        """Deserialise an Order from a JSON string.

        Args:
            raw: JSON string previously produced by to_json().

        Returns:
            Reconstructed Order instance.
        """
        data = json.loads(raw)
        data["state"] = OrderState(data["state"])
        return cls(**data)


# ---------------------------------------------------------------------------
# OrderManager
# ---------------------------------------------------------------------------
class OrderManager:
    """Manages full order lifecycle with Redis state and Supabase audit log.

    Redis is the primary store for all live state reads and writes.
    Supabase receives a permanent log of every state transition.
    Telegram sends real-time alerts for FAILED and EXPIRED transitions.

    Args:
        redis: Connected RedisClient instance.
        supabase: Connected SupabaseClient for transition logging.
        telegram: TelegramAlerter for real-time critical alerts.
        settings: Application settings (OS_ prefix for order state params).
        session_id: Unique identifier for the current bot session.
    """

    def __init__(
        self,
        redis: RedisClient,
        supabase: SupabaseClient,
        telegram: TelegramAlerter,
        settings: Settings,
        session_id: str,
    ) -> None:
        self._redis = redis
        self._supabase = supabase
        self._telegram = telegram
        self._settings = settings
        self._session_id = session_id

    # -----------------------------------------------------------------------
    # Public API
    # -----------------------------------------------------------------------

    async def create_order(
        self,
        market_id: str,
        side: str,
        shares: int,
        entry_price: float,
        size_usd: float,
        order_id: str,
        signal_hash: str | None = None,
    ) -> Order:
        """Create a new order in CREATED state after duplicate checking.

        Checks open-order cap and duplicate key before creating. Writes
        the order to Redis and adds it to the active set.

        Args:
            market_id: Polymarket market condition ID.
            side: "YES" or "NO".
            shares: Number of shares to buy.
            entry_price: Target entry price (0–1).
            size_usd: Dollar value of the position.
            order_id: Unique order identifier (caller-supplied).
            signal_hash: Optional signal hash for dedup tracking.

        Returns:
            Order in CREATED state.

        Raises:
            DuplicateOrderError: If an active order exists for market+side.
        """
        dup_id = await self.check_duplicate(market_id, side)
        if dup_id is not None:
            raise DuplicateOrderError(
                f"Active order {dup_id} already exists for {market_id}/{side}"
            )

        now = _utc_now()
        order = Order(
            order_id=order_id,
            session_id=self._session_id,
            market_id=market_id,
            side=side,
            shares=shares,
            entry_price=entry_price,
            size_usd=size_usd,
            state=OrderState.CREATED,
            created_at=now,
            signal_hash=signal_hash,
        )

        state_key = _KEY_ORDER_STATE.format(order_id=order_id)
        data_key = _KEY_ORDER_DATA.format(order_id=order_id)

        await self._redis.set(
            state_key, order.state.value, ttl_seconds=self._settings.os_order_ttl_s
        )
        await self._redis.set(data_key, order.to_json(), ttl_seconds=self._settings.os_order_ttl_s)
        await self._redis.sadd(_KEY_ORDERS_ACTIVE, order_id)

        # Set duplicate prevention key
        dup_key = _KEY_DUP.format(market_id=market_id, side=side)
        await self._redis.set(dup_key, order_id, ttl_seconds=self._settings.os_duplicate_ttl_s)

        await self._log_transition(
            order=order,
            from_state=None,
            to_state=OrderState.CREATED,
            reason="Order created",
            context={},
        )

        logger.info(
            "Order created", extra={"order_id": order_id, "market_id": market_id, "side": side}
        )
        return order

    async def transition(
        self,
        order_id: str,
        new_state: OrderState,
        reason: str = "",
        context: dict[str, Any] | None = None,
    ) -> Order:
        """Transition an order to a new state.

        Validates the transition against the state machine, updates Redis,
        logs to history, writes to Supabase, and alerts on terminal failure.

        Args:
            order_id: The order to transition.
            new_state: Target state.
            reason: Human-readable reason for the transition.
            context: Additional context to log in Supabase.

        Returns:
            Updated Order with the new state.

        Raises:
            OrderNotFoundError: If the order does not exist in Redis.
            InvalidStateTransitionError: If the transition is not permitted.
        """
        ctx = context or {}
        order = await self._get_order_or_raise(order_id)
        old_state = order.state

        _validate_transition(old_state, new_state)

        order.state = new_state
        _apply_timestamps(order, new_state)

        state_key = _KEY_ORDER_STATE.format(order_id=order_id)
        data_key = _KEY_ORDER_DATA.format(order_id=order_id)

        await self._redis.set(state_key, new_state.value, ttl_seconds=self._settings.os_order_ttl_s)
        await self._redis.set(data_key, order.to_json(), ttl_seconds=self._settings.os_order_ttl_s)

        history_key = _KEY_ORDER_HISTORY.format(order_id=order_id)
        history_entry = json.dumps(
            {"from": old_state.value, "to": new_state.value, "reason": reason, "at": _utc_now()}
        )
        await self._redis.rpush(history_key, history_entry)

        if new_state in TERMINAL_STATES:
            await self._redis.srem(_KEY_ORDERS_ACTIVE, order_id)
            await self.cleanup_terminal(order_id)

        await self._log_transition(
            order=order,
            from_state=old_state,
            to_state=new_state,
            reason=reason,
            context=ctx,
        )

        await self._alert_on_terminal(order, new_state, reason)

        logger.info(
            "Order transitioned",
            extra={"order_id": order_id, "from": old_state.value, "to": new_state.value},
        )
        return order

    async def check_duplicate(self, market_id: str, side: str) -> str | None:
        """Return the active order_id for market+side if one exists.

        Verifies the order is truly still active (handles stale dup keys).

        Args:
            market_id: Polymarket market condition ID.
            side: "YES" or "NO".

        Returns:
            Active order_id if a duplicate exists, None otherwise.
        """
        dup_key = _KEY_DUP.format(market_id=market_id, side=side)
        existing_id = await self._redis.get(dup_key)
        if existing_id is None:
            return None

        state_key = _KEY_ORDER_STATE.format(order_id=existing_id)
        state_raw = await self._redis.get(state_key)
        if state_raw is None:
            # Stale dup key — original order expired from Redis
            await self._redis.delete(dup_key)
            return None

        state = OrderState(state_raw)
        if state in TERMINAL_STATES:
            await self._redis.delete(dup_key)
            return None

        return existing_id

    async def get_order(self, order_id: str) -> Order | None:
        """Fetch an order from Redis by ID.

        Args:
            order_id: Order identifier.

        Returns:
            Order if found, None if it does not exist in Redis.
        """
        data_key = _KEY_ORDER_DATA.format(order_id=order_id)
        raw = await self._redis.get(data_key)
        if raw is None:
            return None
        return Order.from_json(raw)

    async def get_active_orders(self) -> list[Order]:
        """Return all orders currently in an active (non-terminal) state.

        Reads the active set from Redis, fetches each order, and filters
        to only those in SUBMITTED, PENDING, or CONFIRMED state — the
        states where the order is in-flight and requires monitoring.

        Returns:
            List of active Order objects.
        """
        active_ids = await self._redis.smembers(_KEY_ORDERS_ACTIVE)
        orders: list[Order] = []
        open_states = {OrderState.SUBMITTED, OrderState.PENDING, OrderState.CONFIRMED}

        for oid in active_ids:
            order = await self.get_order(oid)
            if order is not None and order.state in open_states:
                orders.append(order)

        return orders

    async def handle_partial_fill(self, order_id: str, filled_shares: int) -> str:
        """Decide whether to wait for the remaining fill or cancel.

        Compares the filled ratio to the configured minimum. Updates
        filled_shares in Redis regardless of the decision.

        Args:
            order_id: Order identifier.
            filled_shares: Number of shares filled so far.

        Returns:
            "wait" if ratio >= os_min_fill_ratio, "cancel" otherwise.

        Raises:
            OrderNotFoundError: If the order does not exist in Redis.
        """
        order = await self._get_order_or_raise(order_id)
        filled_ratio = filled_shares / order.shares if order.shares > 0 else 0.0

        order.filled_shares = filled_shares
        data_key = _KEY_ORDER_DATA.format(order_id=order_id)
        await self._redis.set(data_key, order.to_json(), ttl_seconds=self._settings.os_order_ttl_s)

        if filled_ratio >= self._settings.os_min_fill_ratio:
            logger.info(
                "Partial fill — waiting for remainder",
                extra={"order_id": order_id, "filled_ratio": filled_ratio},
            )
            return "wait"

        logger.warning(
            "Partial fill below threshold — cancelling remainder",
            extra={
                "order_id": order_id,
                "filled": filled_shares,
                "total": order.shares,
                "ratio": filled_ratio,
            },
        )
        return "cancel"

    async def is_duplicate(self, signal_hash: str) -> bool:
        """Check whether a signal hash has been seen recently.

        Args:
            signal_hash: Hash string identifying the trading signal.

        Returns:
            True if the signal was seen within os_signal_dedup_ttl_seconds.
        """
        key = _KEY_SIGNAL_SEEN.format(signal_hash=signal_hash)
        value = await self._redis.get(key)
        return value is not None

    async def mark_signal_seen(self, signal_hash: str) -> None:
        """Record a signal hash to prevent duplicate signal processing.

        Args:
            signal_hash: Hash string identifying the trading signal.
        """
        key = _KEY_SIGNAL_SEEN.format(signal_hash=signal_hash)
        await self._redis.set(key, "1", ttl_seconds=self._settings.os_signal_dedup_ttl_seconds)

    async def reconcile_on_startup(self, session_id: str) -> dict[str, Any]:
        """Reconcile Redis order state on bot startup.

        In paper mode, marks any SUBMITTED or PENDING orders older than
        os_order_timeout_seconds as EXPIRED. Removes them from the active
        set and sends a summary Telegram message.

        Args:
            session_id: Session ID to use for reconciliation log entries.

        Returns:
            Summary dict with counts: {"checked", "expired", "skipped"}.
        """
        active_ids = await self._redis.smembers(_KEY_ORDERS_ACTIVE)
        checked = len(active_ids)
        expired = 0
        skipped = 0

        stale_states = {OrderState.SUBMITTED, OrderState.PENDING}
        timeout_s = self._settings.os_order_timeout_seconds

        for oid in active_ids:
            order = await self.get_order(oid)
            if order is None:
                await self._redis.srem(_KEY_ORDERS_ACTIVE, oid)
                skipped += 1
                continue

            if order.state not in stale_states:
                skipped += 1
                continue

            age_s = _order_age_seconds(order)
            if age_s >= timeout_s:
                await self.transition(
                    oid,
                    OrderState.EXPIRED,
                    reason=f"Startup reconciliation: order in {order.state.value} "
                    f"for {age_s:.0f}s (timeout {timeout_s}s)",
                    context={"reconciled": True, "age_seconds": age_s},
                )
                expired += 1
            else:
                skipped += 1

        summary = {"checked": checked, "expired": expired, "skipped": skipped}
        logger.info("Startup reconciliation complete", extra=summary)

        await self._telegram.send(
            f"Startup reconciliation complete: {expired} orders expired, "
            f"{skipped} unchanged (checked {checked} total).",
            AlertLevel.INFO,
        )
        return summary

    async def cleanup_terminal(self, order_id: str) -> None:
        """Remove the duplicate prevention key for a terminal order.

        Called automatically in transition() when reaching a terminal state.
        Safe to call multiple times.

        Args:
            order_id: Order identifier.
        """
        order = await self.get_order(order_id)
        if order is None:
            return
        dup_key = _KEY_DUP.format(market_id=order.market_id, side=order.side)
        existing = await self._redis.get(dup_key)
        if existing == order_id:
            await self._redis.delete(dup_key)

    async def get_order_history(self, order_id: str) -> list[dict[str, Any]]:
        """Return the full state transition history for an order.

        Args:
            order_id: Order identifier.

        Returns:
            List of transition dicts in chronological order.
        """
        history_key = _KEY_ORDER_HISTORY.format(order_id=order_id)
        raw_entries = await self._redis.lrange(history_key, 0, -1)
        return [json.loads(entry) for entry in raw_entries]

    # -----------------------------------------------------------------------
    # Internal helpers
    # -----------------------------------------------------------------------

    async def _get_order_or_raise(self, order_id: str) -> Order:
        """Fetch an order from Redis or raise OrderNotFoundError.

        Args:
            order_id: Order identifier.

        Returns:
            Order object from Redis.

        Raises:
            OrderNotFoundError: If the order is not in Redis.
        """
        order = await self.get_order(order_id)
        if order is None:
            raise OrderNotFoundError(f"Order {order_id!r} not found in Redis")
        return order

    async def _log_transition(
        self,
        order: Order,
        from_state: OrderState | None,
        to_state: OrderState,
        reason: str,
        context: dict[str, Any],
    ) -> None:
        """Write a transition row to Supabase. Never raises — errors are logged.

        Args:
            order: The order being transitioned.
            from_state: Previous state (None for initial CREATED).
            to_state: New state.
            reason: Human-readable reason string.
            context: Additional JSONB context data.
        """
        try:
            await self._supabase.execute(
                _INSERT_TRANSITION,
                order.order_id,
                order.signal_hash,
                order.market_id,
                order.side,
                from_state.value if from_state is not None else None,
                to_state.value,
                reason,
                json.dumps(context),
                order.size_usd,
                order.entry_price,
                self._session_id,
            )
        except SupabaseUnavailableError as exc:
            logger.error(
                "Failed to log order state transition to Supabase",
                extra={
                    "order_id": order.order_id,
                    "from_state": from_state.value if from_state else None,
                    "to_state": to_state.value,
                    "error": str(exc),
                },
            )

    async def _alert_on_terminal(self, order: Order, state: OrderState, reason: str) -> None:
        """Send Telegram alerts for FAILED and EXPIRED terminal states.

        Args:
            order: The order that reached a terminal state.
            state: The terminal state reached.
            reason: The reason for the terminal state.
        """
        if state == OrderState.FAILED:
            await self._telegram.send(
                f"ORDER FAILED: {order.order_id} — {reason}",
                AlertLevel.CRITICAL,
            )
        elif state == OrderState.EXPIRED:
            await self._telegram.send(
                f"ORDER EXPIRED: {order.order_id} — {reason}",
                AlertLevel.WARNING,
            )


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------


def _validate_transition(from_state: OrderState, to_state: OrderState) -> None:
    """Raise InvalidStateTransitionError if the transition is not permitted.

    Args:
        from_state: Current order state.
        to_state: Requested next state.

    Raises:
        InvalidStateTransitionError: If the transition is not in VALID_TRANSITIONS.
    """
    if from_state in TERMINAL_STATES:
        raise InvalidStateTransitionError(
            f"Cannot transition from terminal state {from_state.value!r} to {to_state.value!r}"
        )
    allowed = VALID_TRANSITIONS.get(from_state, frozenset())
    if to_state not in allowed:
        raise InvalidStateTransitionError(
            f"Transition {from_state.value!r} → {to_state.value!r} is not permitted. "
            f"Allowed: {[s.value for s in allowed]}"
        )


def _apply_timestamps(order: Order, state: OrderState) -> None:
    """Set lifecycle timestamps on the order when reaching key states.

    Args:
        order: The order to update in-place.
        state: The state being entered.
    """
    now = _utc_now()
    if state == OrderState.SUBMITTED:
        order.submitted_at = now
    elif state == OrderState.CONFIRMED:
        order.confirmed_at = now
    elif state == OrderState.FILLED:
        order.filled_at = now


def _utc_now() -> str:
    """Return the current UTC time as an ISO-8601 string with milliseconds.

    Returns:
        ISO-8601 timestamp string, e.g. '2024-03-25T12:34:56.789000+00:00'.
    """
    return datetime.now(UTC).isoformat()


def _order_age_seconds(order: Order) -> float:
    """Return the age of an order in seconds from its creation timestamp.

    Args:
        order: The order to measure.

    Returns:
        Age in seconds as a float.
    """
    created = datetime.fromisoformat(order.created_at)
    now = datetime.now(UTC)
    return (now - created).total_seconds()
