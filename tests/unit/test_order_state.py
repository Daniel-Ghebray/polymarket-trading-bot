"""Unit tests for the OrderManager and Order state machine.

Covers:
  - Valid and invalid state transitions
  - Redis persistence
  - Duplicate order detection (market+side key)
  - Signal-level deduplication (is_duplicate / mark_signal_seen)
  - Startup reconciliation (stale SUBMITTED/PENDING → EXPIRED)
  - get_active_orders returns only SUBMITTED/PENDING/CONFIRMED
  - Telegram alerts on FAILED and EXPIRED
  - Supabase transition logging on every state change
  - SupabaseUnavailableError is caught and does not propagate
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from src.alerts.telegram import AlertLevel
from src.config.settings import Settings
from src.safety.order_state import (
    TERMINAL_STATES,
    VALID_TRANSITIONS,
    DuplicateOrderError,
    InvalidStateTransitionError,
    Order,
    OrderManager,
    OrderNotFoundError,
    OrderState,
    _validate_transition,
)
from src.storage.redis_client import RedisClient
from src.storage.supabase_client import SupabaseUnavailableError

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def test_settings() -> Settings:
    """Settings with short timeouts for fast tests."""
    return Settings(
        os_order_timeout_seconds=60,
        os_signal_dedup_ttl_seconds=30,
        os_max_open_orders=10,
        os_order_ttl_s=86400,
        os_duplicate_ttl_s=300,
        os_min_fill_ratio=0.8,
        os_max_retries=2,
    )


@pytest.fixture
async def fake_redis() -> RedisClient:
    """In-process Redis backed by fakeredis — no network required."""
    import fakeredis
    import fakeredis.aioredis

    client = RedisClient(url="redis://localhost")
    fake_server = fakeredis.FakeServer()
    client._client = fakeredis.aioredis.FakeRedis(
        server=fake_server,
        decode_responses=True,
    )
    return client


@pytest.fixture
def mock_telegram() -> AsyncMock:
    """Mock TelegramAlerter — records calls without network."""
    alerter = AsyncMock()
    alerter.send = AsyncMock(return_value=True)
    return alerter


@pytest.fixture
def mock_supabase() -> AsyncMock:
    """Mock SupabaseClient — records calls without database."""
    db = AsyncMock()
    db.execute = AsyncMock(return_value="INSERT 0 1")
    return db


@pytest.fixture
async def manager(
    fake_redis: RedisClient,
    mock_supabase: AsyncMock,
    mock_telegram: AsyncMock,
    test_settings: Settings,
) -> OrderManager:
    """Fully-wired OrderManager with in-memory Redis and mocked I/O."""
    return OrderManager(
        redis=fake_redis,
        supabase=mock_supabase,
        telegram=mock_telegram,
        settings=test_settings,
        session_id="test-session-001",
    )


def _new_id() -> str:
    """Generate a unique order ID for tests."""
    return f"order-{uuid.uuid4().hex[:8]}"


async def _create(manager: OrderManager, **kwargs) -> Order:
    """Helper: create an order with sensible defaults."""
    defaults: dict = {
        "market_id": "market-abc",
        "side": "YES",
        "shares": 100,
        "entry_price": 0.55,
        "size_usd": 55.0,
        "order_id": _new_id(),
        "signal_hash": None,
    }
    defaults.update(kwargs)
    return await manager.create_order(**defaults)


# ---------------------------------------------------------------------------
# State machine unit-level tests (pure logic, no I/O)
# ---------------------------------------------------------------------------


class TestValidateTransition:
    """Tests for the _validate_transition helper."""

    def test_valid_created_to_submitted(self) -> None:
        _validate_transition(OrderState.CREATED, OrderState.SUBMITTED)

    def test_valid_submitted_to_pending(self) -> None:
        _validate_transition(OrderState.SUBMITTED, OrderState.PENDING)

    def test_valid_submitted_to_rejected(self) -> None:
        _validate_transition(OrderState.SUBMITTED, OrderState.REJECTED)

    def test_valid_submitted_to_failed(self) -> None:
        _validate_transition(OrderState.SUBMITTED, OrderState.FAILED)

    def test_valid_pending_to_confirmed(self) -> None:
        _validate_transition(OrderState.PENDING, OrderState.CONFIRMED)

    def test_valid_pending_to_failed(self) -> None:
        _validate_transition(OrderState.PENDING, OrderState.FAILED)

    def test_valid_pending_to_expired(self) -> None:
        _validate_transition(OrderState.PENDING, OrderState.EXPIRED)

    def test_valid_confirmed_to_filled(self) -> None:
        _validate_transition(OrderState.CONFIRMED, OrderState.FILLED)

    def test_valid_confirmed_to_partial(self) -> None:
        _validate_transition(OrderState.CONFIRMED, OrderState.PARTIAL)

    def test_valid_confirmed_to_cancelled(self) -> None:
        _validate_transition(OrderState.CONFIRMED, OrderState.CANCELLED)

    def test_valid_partial_to_filled(self) -> None:
        _validate_transition(OrderState.PARTIAL, OrderState.FILLED)

    def test_valid_partial_to_cancelled(self) -> None:
        _validate_transition(OrderState.PARTIAL, OrderState.CANCELLED)

    def test_valid_partial_to_expired(self) -> None:
        _validate_transition(OrderState.PARTIAL, OrderState.EXPIRED)

    def test_valid_created_to_failed(self) -> None:
        _validate_transition(OrderState.CREATED, OrderState.FAILED)

    def test_invalid_filled_to_submitted(self) -> None:
        with pytest.raises(InvalidStateTransitionError):
            _validate_transition(OrderState.FILLED, OrderState.SUBMITTED)

    def test_invalid_rejected_to_pending(self) -> None:
        with pytest.raises(InvalidStateTransitionError):
            _validate_transition(OrderState.REJECTED, OrderState.PENDING)

    def test_invalid_expired_to_confirmed(self) -> None:
        with pytest.raises(InvalidStateTransitionError):
            _validate_transition(OrderState.EXPIRED, OrderState.CONFIRMED)

    def test_invalid_failed_to_created(self) -> None:
        with pytest.raises(InvalidStateTransitionError):
            _validate_transition(OrderState.FAILED, OrderState.CREATED)

    def test_invalid_cancelled_to_filled(self) -> None:
        with pytest.raises(InvalidStateTransitionError):
            _validate_transition(OrderState.CANCELLED, OrderState.FILLED)

    def test_invalid_created_to_confirmed(self) -> None:
        with pytest.raises(InvalidStateTransitionError):
            _validate_transition(OrderState.CREATED, OrderState.CONFIRMED)

    def test_invalid_submitted_to_filled(self) -> None:
        with pytest.raises(InvalidStateTransitionError):
            _validate_transition(OrderState.SUBMITTED, OrderState.FILLED)

    def test_all_terminal_states_block_all_transitions(self) -> None:
        for terminal in TERMINAL_STATES:
            for target in OrderState:
                with pytest.raises(InvalidStateTransitionError):
                    _validate_transition(terminal, target)

    def test_all_documented_valid_transitions_work(self) -> None:
        for from_state, allowed in VALID_TRANSITIONS.items():
            for to_state in allowed:
                _validate_transition(from_state, to_state)


# ---------------------------------------------------------------------------
# Order creation and Redis persistence
# ---------------------------------------------------------------------------


class TestCreateOrder:
    """Tests for create_order()."""

    async def test_creates_order_in_created_state(self, manager: OrderManager) -> None:
        order = await _create(manager)
        assert order.state == OrderState.CREATED

    async def test_order_persisted_in_redis(
        self, manager: OrderManager, fake_redis: RedisClient
    ) -> None:
        await _create(manager, order_id="ord-persist-001")
        fetched = await manager.get_order("ord-persist-001")
        assert fetched is not None
        assert fetched.order_id == "ord-persist-001"
        assert fetched.state == OrderState.CREATED

    async def test_order_added_to_active_set(
        self, manager: OrderManager, fake_redis: RedisClient
    ) -> None:
        await _create(manager, order_id="ord-active-001")
        active_ids = await fake_redis.smembers("orders:active")
        assert "ord-active-001" in active_ids

    async def test_supabase_called_on_create(
        self, manager: OrderManager, mock_supabase: AsyncMock
    ) -> None:
        await _create(manager)
        mock_supabase.execute.assert_called_once()

    async def test_signal_hash_stored(self, manager: OrderManager) -> None:
        order = await _create(manager, signal_hash="sig-abc-123")
        fetched = await manager.get_order(order.order_id)
        assert fetched is not None
        assert fetched.signal_hash == "sig-abc-123"


# ---------------------------------------------------------------------------
# State transitions via transition()
# ---------------------------------------------------------------------------


class TestTransition:
    """Tests for the transition() method."""

    async def test_created_to_submitted(self, manager: OrderManager) -> None:
        order = await _create(manager)
        updated = await manager.transition(
            order.order_id, OrderState.SUBMITTED, reason="sent to API"
        )
        assert updated.state == OrderState.SUBMITTED
        assert updated.submitted_at is not None

    async def test_submitted_timestamp_set(self, manager: OrderManager) -> None:
        order = await _create(manager)
        before = datetime.now(UTC)
        updated = await manager.transition(order.order_id, OrderState.SUBMITTED)
        after = datetime.now(UTC)
        ts = datetime.fromisoformat(updated.submitted_at)  # type: ignore[arg-type]
        assert before <= ts <= after

    async def test_happy_path_full_lifecycle(self, manager: OrderManager) -> None:
        order = await _create(manager)
        order = await manager.transition(order.order_id, OrderState.SUBMITTED)
        order = await manager.transition(order.order_id, OrderState.PENDING)
        order = await manager.transition(order.order_id, OrderState.CONFIRMED)
        order = await manager.transition(order.order_id, OrderState.FILLED)
        assert order.state == OrderState.FILLED
        assert order.filled_at is not None

    async def test_rejection_path(self, manager: OrderManager) -> None:
        order = await _create(manager)
        order = await manager.transition(order.order_id, OrderState.SUBMITTED)
        order = await manager.transition(order.order_id, OrderState.REJECTED)
        assert order.state == OrderState.REJECTED

    async def test_timeout_path(self, manager: OrderManager) -> None:
        order = await _create(manager)
        order = await manager.transition(order.order_id, OrderState.SUBMITTED)
        order = await manager.transition(order.order_id, OrderState.PENDING)
        order = await manager.transition(order.order_id, OrderState.EXPIRED)
        assert order.state == OrderState.EXPIRED

    async def test_failure_from_created(self, manager: OrderManager) -> None:
        order = await _create(manager)
        order = await manager.transition(
            order.order_id, OrderState.FAILED, reason="validation error"
        )
        assert order.state == OrderState.FAILED

    async def test_invalid_transition_raises(self, manager: OrderManager) -> None:
        order = await _create(manager)
        await manager.transition(order.order_id, OrderState.SUBMITTED)
        await manager.transition(order.order_id, OrderState.PENDING)
        await manager.transition(order.order_id, OrderState.CONFIRMED)
        await manager.transition(order.order_id, OrderState.FILLED)
        with pytest.raises(InvalidStateTransitionError):
            await manager.transition(order.order_id, OrderState.SUBMITTED)

    async def test_transition_updates_redis(self, manager: OrderManager) -> None:
        order = await _create(manager)
        await manager.transition(order.order_id, OrderState.SUBMITTED)
        fetched = await manager.get_order(order.order_id)
        assert fetched is not None
        assert fetched.state == OrderState.SUBMITTED

    async def test_transition_removes_from_active_set_on_terminal(
        self, manager: OrderManager, fake_redis: RedisClient
    ) -> None:
        await _create(manager, order_id="ord-term-001")
        await manager.transition("ord-term-001", OrderState.FAILED)
        active_ids = await fake_redis.smembers("orders:active")
        assert "ord-term-001" not in active_ids

    async def test_transition_logs_to_supabase(
        self, manager: OrderManager, mock_supabase: AsyncMock
    ) -> None:
        order = await _create(manager)
        mock_supabase.execute.reset_mock()
        await manager.transition(order.order_id, OrderState.SUBMITTED)
        mock_supabase.execute.assert_called_once()

    async def test_history_appended_on_each_transition(self, manager: OrderManager) -> None:
        order = await _create(manager)
        await manager.transition(order.order_id, OrderState.SUBMITTED)
        await manager.transition(order.order_id, OrderState.PENDING)
        history = await manager.get_order_history(order.order_id)
        assert len(history) == 2
        assert history[0]["from"] == OrderState.CREATED.value
        assert history[0]["to"] == OrderState.SUBMITTED.value
        assert history[1]["from"] == OrderState.SUBMITTED.value
        assert history[1]["to"] == OrderState.PENDING.value

    async def test_order_not_found_raises(self, manager: OrderManager) -> None:
        with pytest.raises(OrderNotFoundError):
            await manager.transition("nonexistent-id", OrderState.SUBMITTED)


# ---------------------------------------------------------------------------
# Duplicate prevention (market+side key)
# ---------------------------------------------------------------------------


class TestDuplicatePrevention:
    """Tests for check_duplicate() and create_order() dedup logic."""

    async def test_first_order_allowed(self, manager: OrderManager) -> None:
        dup_id = await manager.check_duplicate("market-1", "YES")
        assert dup_id is None

    async def test_second_order_blocked_when_first_active(self, manager: OrderManager) -> None:
        await _create(manager, market_id="market-dup-1", side="YES")
        with pytest.raises(DuplicateOrderError):
            await _create(manager, market_id="market-dup-1", side="YES", order_id=_new_id())

    async def test_second_order_allowed_after_first_terminal(self, manager: OrderManager) -> None:
        order = await _create(manager, market_id="market-seq-1", side="YES")
        await manager.transition(order.order_id, OrderState.FAILED)
        # Should not raise
        order2 = await _create(manager, market_id="market-seq-1", side="YES", order_id=_new_id())
        assert order2.state == OrderState.CREATED

    async def test_different_side_not_blocked(self, manager: OrderManager) -> None:
        await _create(manager, market_id="market-sides-1", side="YES")
        # NO side should be independent
        order_no = await _create(manager, market_id="market-sides-1", side="NO", order_id=_new_id())
        assert order_no.state == OrderState.CREATED

    async def test_different_market_not_blocked(self, manager: OrderManager) -> None:
        await _create(manager, market_id="market-A", side="YES")
        order_b = await _create(manager, market_id="market-B", side="YES", order_id=_new_id())
        assert order_b.state == OrderState.CREATED


# ---------------------------------------------------------------------------
# Signal-level deduplication
# ---------------------------------------------------------------------------


class TestSignalDedup:
    """Tests for is_duplicate() and mark_signal_seen()."""

    async def test_unknown_signal_not_duplicate(self, manager: OrderManager) -> None:
        assert not await manager.is_duplicate("hash-new-signal")

    async def test_seen_signal_is_duplicate(self, manager: OrderManager) -> None:
        await manager.mark_signal_seen("hash-abc-123")
        assert await manager.is_duplicate("hash-abc-123")

    async def test_different_signal_hash_not_duplicate(self, manager: OrderManager) -> None:
        await manager.mark_signal_seen("hash-xyz")
        assert not await manager.is_duplicate("hash-abc")

    async def test_mark_seen_sets_ttl(self, manager: OrderManager, fake_redis: RedisClient) -> None:
        await manager.mark_signal_seen("hash-ttl-test")
        ttl = await fake_redis.ttl("signal:seen:hash-ttl-test")
        assert ttl > 0
        assert ttl <= manager._settings.os_signal_dedup_ttl_seconds


# ---------------------------------------------------------------------------
# get_active_orders
# ---------------------------------------------------------------------------


class TestGetActiveOrders:
    """Tests for get_active_orders()."""

    async def test_returns_submitted_orders(self, manager: OrderManager) -> None:
        order = await _create(manager, market_id="m1", side="YES")
        await manager.transition(order.order_id, OrderState.SUBMITTED)
        orders = await manager.get_active_orders()
        assert any(o.order_id == order.order_id for o in orders)

    async def test_returns_pending_orders(self, manager: OrderManager) -> None:
        order = await _create(manager, market_id="m2", side="YES")
        await manager.transition(order.order_id, OrderState.SUBMITTED)
        await manager.transition(order.order_id, OrderState.PENDING)
        orders = await manager.get_active_orders()
        assert any(o.order_id == order.order_id for o in orders)

    async def test_returns_confirmed_orders(self, manager: OrderManager) -> None:
        order = await _create(manager, market_id="m3", side="YES")
        await manager.transition(order.order_id, OrderState.SUBMITTED)
        await manager.transition(order.order_id, OrderState.PENDING)
        await manager.transition(order.order_id, OrderState.CONFIRMED)
        orders = await manager.get_active_orders()
        assert any(o.order_id == order.order_id for o in orders)

    async def test_excludes_terminal_orders(self, manager: OrderManager) -> None:
        order = await _create(manager, market_id="m4", side="YES")
        await manager.transition(order.order_id, OrderState.FAILED)
        orders = await manager.get_active_orders()
        assert not any(o.order_id == order.order_id for o in orders)

    async def test_excludes_created_orders(self, manager: OrderManager) -> None:
        # CREATED is not in the "open" states that need monitoring
        order = await _create(manager, market_id="m5", side="YES")
        orders = await manager.get_active_orders()
        assert not any(o.order_id == order.order_id for o in orders)

    async def test_empty_when_no_active_orders(self, manager: OrderManager) -> None:
        orders = await manager.get_active_orders()
        assert orders == []


# ---------------------------------------------------------------------------
# Partial fill handling
# ---------------------------------------------------------------------------


class TestHandlePartialFill:
    """Tests for handle_partial_fill()."""

    async def test_above_threshold_returns_wait(self, manager: OrderManager) -> None:
        order = await _create(manager, shares=100)
        result = await manager.handle_partial_fill(order.order_id, filled_shares=90)
        assert result == "wait"

    async def test_below_threshold_returns_cancel(self, manager: OrderManager) -> None:
        order = await _create(manager, shares=100)
        result = await manager.handle_partial_fill(order.order_id, filled_shares=50)
        assert result == "cancel"

    async def test_exact_threshold_returns_wait(self, manager: OrderManager) -> None:
        order = await _create(manager, shares=100)
        # 80/100 = 0.8 exactly equals min_fill_ratio=0.8
        result = await manager.handle_partial_fill(order.order_id, filled_shares=80)
        assert result == "wait"

    async def test_filled_shares_updated_in_redis(self, manager: OrderManager) -> None:
        order = await _create(manager, shares=100)
        await manager.handle_partial_fill(order.order_id, filled_shares=75)
        fetched = await manager.get_order(order.order_id)
        assert fetched is not None
        assert fetched.filled_shares == 75

    async def test_not_found_raises(self, manager: OrderManager) -> None:
        with pytest.raises(OrderNotFoundError):
            await manager.handle_partial_fill("does-not-exist", filled_shares=50)


# ---------------------------------------------------------------------------
# Telegram alerts
# ---------------------------------------------------------------------------


class TestTelegramAlerts:
    """Tests that Telegram receives alerts on FAILED and EXPIRED."""

    async def test_alert_on_failed(self, manager: OrderManager, mock_telegram: AsyncMock) -> None:
        order = await _create(manager)
        await manager.transition(order.order_id, OrderState.FAILED, reason="network error")
        mock_telegram.send.assert_called()
        call_args = mock_telegram.send.call_args
        assert "FAILED" in call_args[0][0]

    async def test_alert_on_expired(self, manager: OrderManager, mock_telegram: AsyncMock) -> None:
        order = await _create(manager)
        await manager.transition(order.order_id, OrderState.SUBMITTED)
        await manager.transition(order.order_id, OrderState.PENDING)
        mock_telegram.send.reset_mock()
        await manager.transition(order.order_id, OrderState.EXPIRED, reason="confirmation timeout")
        mock_telegram.send.assert_called()
        call_args = mock_telegram.send.call_args
        assert "EXPIRED" in call_args[0][0]

    async def test_no_alert_on_filled(
        self, manager: OrderManager, mock_telegram: AsyncMock
    ) -> None:
        order = await _create(manager)
        await manager.transition(order.order_id, OrderState.SUBMITTED)
        await manager.transition(order.order_id, OrderState.PENDING)
        await manager.transition(order.order_id, OrderState.CONFIRMED)
        mock_telegram.send.reset_mock()
        await manager.transition(order.order_id, OrderState.FILLED)
        # No alert expected for FILLED
        mock_telegram.send.assert_not_called()

    async def test_alert_level_critical_for_failed(
        self, manager: OrderManager, mock_telegram: AsyncMock
    ) -> None:
        order = await _create(manager)
        await manager.transition(order.order_id, OrderState.FAILED)
        call_args = mock_telegram.send.call_args
        assert call_args[0][1] == AlertLevel.CRITICAL

    async def test_alert_level_warning_for_expired(
        self, manager: OrderManager, mock_telegram: AsyncMock
    ) -> None:
        order = await _create(manager)
        await manager.transition(order.order_id, OrderState.SUBMITTED)
        await manager.transition(order.order_id, OrderState.PENDING)
        mock_telegram.send.reset_mock()
        await manager.transition(order.order_id, OrderState.EXPIRED)
        call_args = mock_telegram.send.call_args
        assert call_args[0][1] == AlertLevel.WARNING


# ---------------------------------------------------------------------------
# Supabase logging
# ---------------------------------------------------------------------------


class TestSupabaseLogging:
    """Tests that every transition is logged to Supabase."""

    async def test_every_transition_logged(
        self, manager: OrderManager, mock_supabase: AsyncMock
    ) -> None:
        order = await _create(manager)
        mock_supabase.execute.reset_mock()
        await manager.transition(order.order_id, OrderState.SUBMITTED)
        await manager.transition(order.order_id, OrderState.PENDING)
        await manager.transition(order.order_id, OrderState.CONFIRMED)
        await manager.transition(order.order_id, OrderState.FILLED)
        assert mock_supabase.execute.call_count == 4

    async def test_create_also_logs_to_supabase(
        self, manager: OrderManager, mock_supabase: AsyncMock
    ) -> None:
        await _create(manager)
        mock_supabase.execute.assert_called_once()

    async def test_supabase_unavailable_error_does_not_propagate(
        self, manager: OrderManager, mock_supabase: AsyncMock
    ) -> None:
        mock_supabase.execute.side_effect = SupabaseUnavailableError("DB down")
        # create_order calls Supabase — must not raise
        order = await _create(manager)
        assert order.state == OrderState.CREATED

        # transition also calls Supabase — must not raise
        result = await manager.transition(order.order_id, OrderState.SUBMITTED)
        assert result.state == OrderState.SUBMITTED

    async def test_supabase_receives_correct_fields(
        self, manager: OrderManager, mock_supabase: AsyncMock
    ) -> None:
        order = await _create(
            manager,
            market_id="market-test",
            side="NO",
            order_id="ord-field-check",
            signal_hash="sig-xyz",
        )
        mock_supabase.execute.reset_mock()
        await manager.transition(order.order_id, OrderState.SUBMITTED, reason="test submit")
        call_args = mock_supabase.execute.call_args[0]
        # Positional args: query, then params
        assert call_args[1] == "ord-field-check"  # order_id
        assert call_args[2] == "sig-xyz"  # signal_hash
        assert call_args[3] == "market-test"  # market_id
        assert call_args[4] == "NO"  # side
        assert call_args[5] == OrderState.CREATED.value  # from_state
        assert call_args[6] == OrderState.SUBMITTED.value  # to_state


# ---------------------------------------------------------------------------
# Startup reconciliation
# ---------------------------------------------------------------------------


class TestReconcileOnStartup:
    """Tests for reconcile_on_startup()."""

    async def test_empty_active_set_returns_clean_summary(self, manager: OrderManager) -> None:
        summary = await manager.reconcile_on_startup("session-reconcile")
        assert summary["checked"] == 0
        assert summary["expired"] == 0
        assert summary["skipped"] == 0

    async def test_stale_submitted_order_marked_expired(
        self, manager: OrderManager, fake_redis: RedisClient
    ) -> None:
        # Create an order and manually age it by rewriting its created_at
        await _create(manager, order_id="ord-stale-sub")
        await manager.transition("ord-stale-sub", OrderState.SUBMITTED)

        # Backdate the order by more than os_order_timeout_seconds
        aged_order = await manager.get_order("ord-stale-sub")
        assert aged_order is not None
        aged_at = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
        aged_order.created_at = aged_at
        await fake_redis.set(
            "order:ord-stale-sub:data",
            aged_order.to_json(),
            ttl_seconds=86400,
        )

        summary = await manager.reconcile_on_startup("session-reconcile")
        assert summary["expired"] == 1

        updated = await manager.get_order("ord-stale-sub")
        assert updated is not None
        assert updated.state == OrderState.EXPIRED

    async def test_stale_pending_order_marked_expired(
        self, manager: OrderManager, fake_redis: RedisClient
    ) -> None:
        await _create(manager, order_id="ord-stale-pend")
        await manager.transition("ord-stale-pend", OrderState.SUBMITTED)
        await manager.transition("ord-stale-pend", OrderState.PENDING)

        aged_order = await manager.get_order("ord-stale-pend")
        assert aged_order is not None
        aged_at = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
        aged_order.created_at = aged_at
        await fake_redis.set(
            "order:ord-stale-pend:data",
            aged_order.to_json(),
            ttl_seconds=86400,
        )

        summary = await manager.reconcile_on_startup("session-reconcile")
        assert summary["expired"] == 1

    async def test_confirmed_order_not_expired_on_startup(
        self, manager: OrderManager, fake_redis: RedisClient
    ) -> None:
        await _create(manager, order_id="ord-confirmed")
        await manager.transition("ord-confirmed", OrderState.SUBMITTED)
        await manager.transition("ord-confirmed", OrderState.PENDING)
        await manager.transition("ord-confirmed", OrderState.CONFIRMED)

        # Manually add back to active set (transition removes terminal ones)
        await fake_redis.sadd("orders:active", "ord-confirmed")

        summary = await manager.reconcile_on_startup("session-reconcile")
        assert summary["expired"] == 0

    async def test_recent_submitted_order_not_expired(self, manager: OrderManager) -> None:
        await _create(manager, order_id="ord-recent")
        await manager.transition("ord-recent", OrderState.SUBMITTED)
        # Order is fresh (just created) — should not be expired
        summary = await manager.reconcile_on_startup("session-reconcile")
        assert summary["expired"] == 0

    async def test_terminal_orders_skipped(self, manager: OrderManager) -> None:
        await _create(manager, order_id="ord-terminal")
        await manager.transition("ord-terminal", OrderState.FAILED)
        # Manually put it back in active set to simulate stale state
        await manager._redis.sadd("orders:active", "ord-terminal")

        summary = await manager.reconcile_on_startup("session-reconcile")
        assert summary["expired"] == 0

    async def test_reconcile_sends_telegram_summary(
        self, manager: OrderManager, mock_telegram: AsyncMock
    ) -> None:
        mock_telegram.send.reset_mock()
        await manager.reconcile_on_startup("session-reconcile")
        mock_telegram.send.assert_called_once()
        call_text = mock_telegram.send.call_args[0][0]
        assert "reconciliation" in call_text.lower()


# ---------------------------------------------------------------------------
# Order serialisation roundtrip
# ---------------------------------------------------------------------------


class TestOrderSerialisation:
    """Tests for Order.to_json() and Order.from_json()."""

    def test_roundtrip_preserves_all_fields(self) -> None:
        order = Order(
            order_id="ord-serial-001",
            session_id="sess-001",
            market_id="market-xyz",
            side="YES",
            shares=50,
            entry_price=0.65,
            size_usd=32.5,
            state=OrderState.PENDING,
            created_at="2024-03-25T12:00:00+00:00",
            signal_hash="sig-abc",
            submitted_at="2024-03-25T12:00:01+00:00",
            confirmed_at=None,
            filled_at=None,
            filled_shares=0,
            fill_price=None,
            tx_hash="0xdeadbeef",
            error=None,
            retry_count=1,
        )
        restored = Order.from_json(order.to_json())
        assert restored.order_id == order.order_id
        assert restored.state == order.state
        assert restored.side == order.side
        assert restored.tx_hash == order.tx_hash
        assert restored.retry_count == order.retry_count
        assert restored.signal_hash == order.signal_hash
