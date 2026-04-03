"""Unit tests for ReconnectionManager (Concern 4 — Reconnection Logic).

Organised by concern:
  1. Feed registration and report_message
  2. Heartbeat detection (_check_heartbeats)
  3. Reconnection backoff (_reconnect_feed)
  4. Max attempts exhausted
  5. Post-reconnect validation
  6. Feed isolation (independent feeds)
  7. Uptime tracking (_track_uptime)
  8. Event logging to Supabase
  9. get_feed_status / get_uptime_stats
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.config.settings import Settings
from src.safety.reconnection import (
    FeedConfig,
    FeedStatus,
    ReconnectionManager,
    _KEY_DISC_COUNT,
    _KEY_LAST_MSG,
    _KEY_STATUS,
    _KEY_UPTIME_ALERT,
    _KEY_UPTIME_SECS,
    _STATUS_CONNECTED,
    _STATUS_DISCONNECTED,
    _STATUS_RECONNECTING,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

pytestmark = pytest.mark.asyncio


def _rc_settings(**overrides) -> Settings:
    defaults = dict(
        rc_heartbeat_check_interval_s=1.0,
        rc_default_heartbeat_timeout_s=5.0,
        rc_max_reconnect_attempts=3,  # keep tests fast
        rc_max_backoff_s=60.0,
        rc_uptime_alert_threshold=0.99,
        rc_data_freshness_tolerance_s=2.0,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _make_callback(success: bool) -> AsyncMock:
    cb = AsyncMock(return_value=success)
    return cb


def _make_callbacks(successes: list[bool]) -> AsyncMock:
    """Callback that returns successive values from the list."""
    results = iter(successes)
    cb = AsyncMock(side_effect=lambda: next(results))
    return cb


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def settings() -> Settings:
    return _rc_settings()


@pytest.fixture
def mock_telegram() -> AsyncMock:
    t = AsyncMock()
    t.send = AsyncMock(return_value=True)
    return t


@pytest.fixture
def mock_supabase() -> AsyncMock:
    db = AsyncMock()
    db.execute = AsyncMock(return_value="INSERT 0 1")
    return db


@pytest.fixture
def mock_cb_trigger() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
async def manager(
    fake_redis,
    mock_supabase: AsyncMock,
    mock_telegram: AsyncMock,
    settings: Settings,
    mock_cb_trigger: AsyncMock,
) -> ReconnectionManager:
    return ReconnectionManager(
        redis_client=fake_redis,
        supabase_client=mock_supabase,
        telegram=mock_telegram,
        settings=settings,
        session_id="test-session-001",
        on_circuit_breaker_trigger=mock_cb_trigger,
    )


def _make_feed(
    name: str = "binance_btc",
    timeout: float = 5.0,
    reconnect_cb: AsyncMock | None = None,
    validate_cb: AsyncMock | None = None,
    max_attempts: int = 3,
) -> FeedConfig:
    return FeedConfig(
        name=name,
        heartbeat_timeout_s=timeout,
        reconnect_callback=reconnect_cb or _make_callback(True),
        validate_callback=validate_cb or _make_callback(True),
        max_reconnect_attempts=max_attempts,
    )


# ---------------------------------------------------------------------------
# 1. Feed registration and report_message
# ---------------------------------------------------------------------------


class TestRegistrationAndReportMessage:
    async def test_register_feed_stores_config(self, manager: ReconnectionManager) -> None:
        feed = _make_feed("binance_btc")
        manager.register_feed(feed)
        assert "binance_btc" in manager._feeds

    async def test_report_message_sets_last_message(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        manager.register_feed(_make_feed("binance_btc"))
        before = time.time()
        await manager.report_message("binance_btc")
        after = time.time()

        stored = await fake_redis.get(_KEY_LAST_MSG.format(name="binance_btc"))
        assert stored is not None
        assert before <= float(stored) <= after

    async def test_report_message_sets_connected_status(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        manager.register_feed(_make_feed("binance_btc"))
        await manager.report_message("binance_btc")
        status = await fake_redis.get(_KEY_STATUS.format(name="binance_btc"))
        assert status == _STATUS_CONNECTED

    async def test_report_message_idempotent_when_already_connected(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        manager.register_feed(_make_feed("binance_btc"))
        await fake_redis.set(_KEY_STATUS.format(name="binance_btc"), _STATUS_CONNECTED)
        # Should not raise
        await manager.report_message("binance_btc")
        status = await fake_redis.get(_KEY_STATUS.format(name="binance_btc"))
        assert status == _STATUS_CONNECTED

    async def test_report_message_survives_redis_failure(
        self, mock_supabase, mock_telegram, settings, mock_cb_trigger
    ) -> None:
        from unittest.mock import AsyncMock
        from src.storage.redis_client import RedisClient, RedisUnavailableError

        bad_redis = AsyncMock(spec=RedisClient)
        bad_redis.set = AsyncMock(side_effect=RedisUnavailableError("down"))
        bad_redis.get = AsyncMock(side_effect=RedisUnavailableError("down"))

        mgr = ReconnectionManager(
            redis_client=bad_redis,
            supabase_client=mock_supabase,
            telegram=mock_telegram,
            settings=settings,
            session_id="sess",
        )
        mgr.register_feed(_make_feed("binance_btc"))
        # Must not raise — Redis failure is swallowed
        await mgr.report_message("binance_btc")


# ---------------------------------------------------------------------------
# 2. Heartbeat detection
# ---------------------------------------------------------------------------


class TestHeartbeatDetection:
    async def test_fresh_message_keeps_connected(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        manager.register_feed(_make_feed("binance_btc", timeout=5.0))
        # Report message just now
        await manager.report_message("binance_btc")

        with patch("asyncio.create_task") as mock_task:
            await manager._check_heartbeats()
            mock_task.assert_not_called()

        status = await fake_redis.get(_KEY_STATUS.format(name="binance_btc"))
        assert status == _STATUS_CONNECTED

    async def test_stale_message_triggers_reconnect(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        manager.register_feed(_make_feed("binance_btc", timeout=5.0))
        # Seed a very old last_message
        stale_ts = str(time.time() - 30)
        await fake_redis.set(_KEY_LAST_MSG.format(name="binance_btc"), stale_ts)
        await fake_redis.set(_KEY_STATUS.format(name="binance_btc"), _STATUS_CONNECTED)

        with patch("asyncio.create_task") as mock_task:
            await manager._check_heartbeats()
            mock_task.assert_called_once()

        assert "binance_btc" in manager._reconnecting

    async def test_stale_message_sets_disconnected(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        manager.register_feed(_make_feed("binance_btc", timeout=5.0))
        stale_ts = str(time.time() - 30)
        await fake_redis.set(_KEY_LAST_MSG.format(name="binance_btc"), stale_ts)
        await fake_redis.set(_KEY_STATUS.format(name="binance_btc"), _STATUS_CONNECTED)

        with patch("asyncio.create_task"):
            await manager._check_heartbeats()

        status = await fake_redis.get(_KEY_STATUS.format(name="binance_btc"))
        assert status == _STATUS_DISCONNECTED

    async def test_no_last_message_skipped(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        """Feed with no last_message (never active) is not flagged dead."""
        manager.register_feed(_make_feed("binance_btc", timeout=5.0))
        # No report_message called — last_message key absent

        with patch("asyncio.create_task") as mock_task:
            await manager._check_heartbeats()
            mock_task.assert_not_called()

    async def test_already_reconnecting_skipped(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        """Feed already in _reconnecting set is not scheduled twice."""
        manager.register_feed(_make_feed("binance_btc", timeout=5.0))
        stale_ts = str(time.time() - 30)
        await fake_redis.set(_KEY_LAST_MSG.format(name="binance_btc"), stale_ts)
        manager._reconnecting.add("binance_btc")

        with patch("asyncio.create_task") as mock_task:
            await manager._check_heartbeats()
            mock_task.assert_not_called()

    async def test_disconnect_logged_to_supabase(
        self, manager: ReconnectionManager, mock_supabase: AsyncMock, fake_redis
    ) -> None:
        manager.register_feed(_make_feed("binance_btc", timeout=5.0))
        await fake_redis.set(_KEY_LAST_MSG.format(name="binance_btc"), str(time.time() - 30))
        await fake_redis.set(_KEY_STATUS.format(name="binance_btc"), _STATUS_CONNECTED)

        with patch("asyncio.create_task"):
            await manager._check_heartbeats()

        mock_supabase.execute.assert_called_once()
        args = mock_supabase.execute.call_args[0]
        assert "disconnected" in args


# ---------------------------------------------------------------------------
# 3. Reconnection backoff
# ---------------------------------------------------------------------------


class TestReconnectionBackoff:
    async def test_successful_reconnect_first_attempt(
        self, manager: ReconnectionManager, fake_redis, mock_telegram: AsyncMock
    ) -> None:
        reconnect_cb = _make_callback(True)
        validate_cb = _make_callback(True)
        manager.register_feed(_make_feed("binance_btc", reconnect_cb=reconnect_cb, validate_cb=validate_cb))

        with patch("asyncio.sleep", new_callable=AsyncMock):
            result = await manager._reconnect_feed("binance_btc", time.time() - 5)

        assert result is True
        reconnect_cb.assert_called_once()

    async def test_status_connected_after_success(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        manager.register_feed(_make_feed("binance_btc"))

        with patch("asyncio.sleep", new_callable=AsyncMock):
            await manager._reconnect_feed("binance_btc", time.time() - 5)

        status = await fake_redis.get(_KEY_STATUS.format(name="binance_btc"))
        assert status == _STATUS_CONNECTED

    async def test_telegram_sent_on_reconnect_above_threshold(
        self, manager: ReconnectionManager, mock_telegram: AsyncMock
    ) -> None:
        """Telegram fires when downtime >= rc_min_alert_downtime_s (60s)."""
        manager.register_feed(_make_feed("binance_btc"))

        with patch("asyncio.sleep", new_callable=AsyncMock):
            await manager._reconnect_feed("binance_btc", time.time() - 120)

        mock_telegram.send.assert_called()
        call_msg = mock_telegram.send.call_args[0][0]
        assert "binance_btc" in call_msg
        assert "reconnected" in call_msg.lower()

    async def test_telegram_suppressed_on_short_reconnect(
        self, manager: ReconnectionManager, mock_telegram: AsyncMock
    ) -> None:
        """Telegram is suppressed when downtime < rc_min_alert_downtime_s (60s)."""
        manager.register_feed(_make_feed("binance_btc"))

        with patch("asyncio.sleep", new_callable=AsyncMock):
            await manager._reconnect_feed("binance_btc", time.time() - 5)

        mock_telegram.send.assert_not_called()

    async def test_backoff_attempt_0_waits_1s(self, manager: ReconnectionManager) -> None:
        """Attempt 0 (first try) → wait min(2^0, 60) = 1s."""
        reconnect_cb = _make_callbacks([False, False, True])
        manager.register_feed(
            _make_feed("binance_btc", reconnect_cb=reconnect_cb, max_attempts=3)
        )
        sleep_calls: list[float] = []

        async def capture_sleep(s: float) -> None:
            sleep_calls.append(s)

        with patch("asyncio.sleep", side_effect=capture_sleep):
            await manager._reconnect_feed("binance_btc", time.time() - 5)

        assert sleep_calls[0] == 1.0

    async def test_backoff_attempt_1_waits_2s(self, manager: ReconnectionManager) -> None:
        reconnect_cb = _make_callbacks([False, False, True])
        manager.register_feed(_make_feed("binance_btc", reconnect_cb=reconnect_cb, max_attempts=3))
        sleep_calls: list[float] = []

        async def capture_sleep(s: float) -> None:
            sleep_calls.append(s)

        with patch("asyncio.sleep", side_effect=capture_sleep):
            await manager._reconnect_feed("binance_btc", time.time() - 5)

        assert sleep_calls[1] == 2.0

    async def test_backoff_attempt_4_waits_16s(self, manager: ReconnectionManager) -> None:
        """Attempt 4 (fifth try) → wait min(2^4, 60) = 16s."""
        # Need max_attempts >= 5; fail 4 times then succeed
        reconnect_cb = _make_callbacks([False, False, False, False, True])
        manager.register_feed(
            _make_feed("binance_btc", reconnect_cb=reconnect_cb, max_attempts=5)
        )
        sleep_calls: list[float] = []

        async def capture_sleep(s: float) -> None:
            sleep_calls.append(s)

        with patch("asyncio.sleep", side_effect=capture_sleep):
            await manager._reconnect_feed("binance_btc", time.time() - 5)

        assert sleep_calls[4] == 16.0

    async def test_backoff_capped_at_max_backoff(self, manager: ReconnectionManager) -> None:
        """Attempt 7 (2^7=128 > 60) → wait capped at 60s."""
        # Fail 7 times, succeed on 8th (index 7)
        successes = [False] * 7 + [True]
        reconnect_cb = _make_callbacks(successes)
        manager.register_feed(
            _make_feed("binance_btc", reconnect_cb=reconnect_cb, max_attempts=8)
        )
        sleep_calls: list[float] = []

        async def capture_sleep(s: float) -> None:
            sleep_calls.append(s)

        with patch("asyncio.sleep", side_effect=capture_sleep):
            await manager._reconnect_feed("binance_btc", time.time() - 60)

        assert sleep_calls[7] == 60.0

    async def test_status_reconnecting_during_backoff(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        """Status is RECONNECTING while waiting between attempts."""
        status_during: list[str | None] = []

        async def capture_sleep(s: float) -> None:
            status = await fake_redis.get(_KEY_STATUS.format(name="binance_btc"))
            status_during.append(status)

        manager.register_feed(_make_feed("binance_btc"))
        with patch("asyncio.sleep", side_effect=capture_sleep):
            await manager._reconnect_feed("binance_btc", time.time() - 5)

        assert _STATUS_RECONNECTING in status_during


# ---------------------------------------------------------------------------
# 4. Max attempts exhausted
# ---------------------------------------------------------------------------


class TestMaxAttemptsExhausted:
    async def test_returns_false_when_exhausted(self, manager: ReconnectionManager) -> None:
        reconnect_cb = _make_callback(False)
        manager.register_feed(_make_feed("binance_btc", reconnect_cb=reconnect_cb, max_attempts=3))

        with patch("asyncio.sleep", new_callable=AsyncMock):
            result = await manager._reconnect_feed("binance_btc", time.time() - 30)

        assert result is False

    async def test_telegram_critical_alert_sent(
        self, manager: ReconnectionManager, mock_telegram: AsyncMock
    ) -> None:
        manager.register_feed(_make_feed("binance_btc", reconnect_cb=_make_callback(False)))

        with patch("asyncio.sleep", new_callable=AsyncMock):
            await manager._reconnect_feed("binance_btc", time.time() - 30)

        # Find the CRITICAL call
        critical_calls = [
            c for c in mock_telegram.send.call_args_list
            if "CRITICAL" in str(c)
        ]
        assert len(critical_calls) >= 1
        assert "binance_btc" in str(critical_calls[0])

    async def test_circuit_breaker_triggered(
        self, manager: ReconnectionManager, mock_cb_trigger: AsyncMock
    ) -> None:
        manager.register_feed(_make_feed("binance_btc", reconnect_cb=_make_callback(False)))

        with patch("asyncio.sleep", new_callable=AsyncMock):
            await manager._reconnect_feed("binance_btc", time.time() - 30)

        mock_cb_trigger.assert_called_once()

    async def test_disconnect_count_incremented(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        manager.register_feed(_make_feed("binance_btc", reconnect_cb=_make_callback(False)))

        with patch("asyncio.sleep", new_callable=AsyncMock):
            await manager._reconnect_feed("binance_btc", time.time() - 30)

        count_str = await fake_redis.get(_KEY_DISC_COUNT.format(name="binance_btc"))
        assert int(count_str or 0) == 1

    async def test_no_circuit_breaker_without_callback(
        self, fake_redis, mock_supabase, mock_telegram, settings
    ) -> None:
        """Manager with no CB callback should not raise when exhausted."""
        mgr = ReconnectionManager(
            redis_client=fake_redis,
            supabase_client=mock_supabase,
            telegram=mock_telegram,
            settings=settings,
            session_id="sess",
            on_circuit_breaker_trigger=None,
        )
        mgr.register_feed(_make_feed("binance_btc", reconnect_cb=_make_callback(False)))

        with patch("asyncio.sleep", new_callable=AsyncMock):
            result = await mgr._reconnect_feed("binance_btc", time.time() - 30)

        assert result is False


# ---------------------------------------------------------------------------
# 5. Post-reconnect validation
# ---------------------------------------------------------------------------


class TestPostReconnectValidation:
    async def test_fresh_data_resumes_trading(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        validate_cb = _make_callback(True)
        manager.register_feed(_make_feed("binance_btc", validate_cb=validate_cb))

        with patch("asyncio.sleep", new_callable=AsyncMock):
            result = await manager._reconnect_feed("binance_btc", time.time() - 5)

        assert result is True
        validate_cb.assert_called_once()

    async def test_stale_data_causes_retry(self, manager: ReconnectionManager) -> None:
        """validate_callback returns False → attempt is retried."""
        # Succeed connect on first try but validate fails first time, succeeds second
        reconnect_cb = _make_callback(True)
        validate_calls = 0

        async def validate_cb() -> bool:
            nonlocal validate_calls
            validate_calls += 1
            return validate_calls > 1  # fail on first call, pass on second

        feed = FeedConfig(
            name="binance_btc",
            heartbeat_timeout_s=5.0,
            reconnect_callback=reconnect_cb,
            validate_callback=validate_cb,
            max_reconnect_attempts=3,
        )
        manager.register_feed(feed)

        with patch("asyncio.sleep", new_callable=AsyncMock):
            result = await manager._reconnect_feed("binance_btc", time.time() - 5)

        assert result is True
        assert validate_calls == 2

    async def test_validate_exception_treated_as_failure(
        self, manager: ReconnectionManager
    ) -> None:
        """validate_callback raising an exception → treated as stale data."""
        reconnect_cb = _make_callbacks([True, True, True])
        call_count = 0

        async def bad_validate() -> bool:
            nonlocal call_count
            call_count += 1
            if call_count < 3:  # noqa: PLR2004
                raise RuntimeError("validate error")
            return True

        feed = FeedConfig(
            name="binance_btc",
            heartbeat_timeout_s=5.0,
            reconnect_callback=reconnect_cb,
            validate_callback=bad_validate,
            max_reconnect_attempts=3,
        )
        manager.register_feed(feed)

        with patch("asyncio.sleep", new_callable=AsyncMock):
            result = await manager._reconnect_feed("binance_btc", time.time() - 5)

        assert result is True
        assert call_count == 3


# ---------------------------------------------------------------------------
# 6. Feed isolation
# ---------------------------------------------------------------------------


class TestFeedIsolation:
    async def test_binance_disconnect_leaves_polymarket_connected(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        manager.register_feed(_make_feed("binance_btc", timeout=5.0))
        manager.register_feed(_make_feed("polymarket_midpoint", timeout=10.0))

        # Report fresh message for polymarket, stale for binance
        await manager.report_message("polymarket_midpoint")
        stale_ts = str(time.time() - 30)
        await fake_redis.set(_KEY_LAST_MSG.format(name="binance_btc"), stale_ts)
        await fake_redis.set(_KEY_STATUS.format(name="binance_btc"), _STATUS_CONNECTED)

        with patch("asyncio.create_task"):
            await manager._check_heartbeats()

        assert "binance_btc" in manager._reconnecting
        assert "polymarket_midpoint" not in manager._reconnecting

    async def test_polymarket_disconnect_leaves_binance_connected(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        manager.register_feed(_make_feed("binance_btc", timeout=5.0))
        manager.register_feed(_make_feed("polymarket_midpoint", timeout=10.0))

        await manager.report_message("binance_btc")
        stale_ts = str(time.time() - 30)
        await fake_redis.set(_KEY_LAST_MSG.format(name="polymarket_midpoint"), stale_ts)
        await fake_redis.set(_KEY_STATUS.format(name="polymarket_midpoint"), _STATUS_CONNECTED)

        with patch("asyncio.create_task"):
            await manager._check_heartbeats()

        assert "polymarket_midpoint" in manager._reconnecting
        assert "binance_btc" not in manager._reconnecting

    async def test_separate_reconnect_callbacks_called_independently(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        reconnect_binance = _make_callback(True)
        reconnect_poly = _make_callback(True)
        manager.register_feed(_make_feed("binance_btc", reconnect_cb=reconnect_binance))
        manager.register_feed(_make_feed("polymarket_midpoint", reconnect_cb=reconnect_poly))

        with patch("asyncio.sleep", new_callable=AsyncMock):
            result = await manager._reconnect_feed("binance_btc", time.time() - 5)

        assert result is True
        reconnect_binance.assert_called_once()
        reconnect_poly.assert_not_called()


# ---------------------------------------------------------------------------
# 7. Uptime tracking
# ---------------------------------------------------------------------------


class TestUptimeTracking:
    async def test_uptime_incremented_when_connected(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        manager.register_feed(_make_feed("binance_btc"))
        await manager._track_uptime("binance_btc")
        uptime_str = await fake_redis.get(_KEY_UPTIME_SECS.format(name="binance_btc"))
        assert int(uptime_str or 0) == 1

    async def test_uptime_accumulates_over_checks(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        manager.register_feed(_make_feed("binance_btc"))
        for _ in range(5):
            await manager._track_uptime("binance_btc")
        uptime_str = await fake_redis.get(_KEY_UPTIME_SECS.format(name="binance_btc"))
        assert int(uptime_str or 0) == 5

    async def test_no_uptime_alert_above_threshold(
        self, manager: ReconnectionManager, fake_redis, mock_telegram: AsyncMock
    ) -> None:
        """99%+ uptime → no Telegram alert."""
        manager.register_feed(_make_feed("binance_btc"))
        # Seed ~100% uptime: 86000 seconds connected out of ~86400
        await fake_redis.set(_KEY_UPTIME_SECS.format(name="binance_btc"), "86000")

        mock_telegram.send.reset_mock()
        await manager._track_uptime("binance_btc")

        warning_calls = [
            c for c in mock_telegram.send.call_args_list
            if "UPTIME WARNING" in str(c)
        ]
        assert len(warning_calls) == 0

    async def test_uptime_alert_sent_below_threshold(
        self, manager: ReconnectionManager, fake_redis, mock_telegram: AsyncMock
    ) -> None:
        """Below 99% uptime → Telegram warning sent."""
        manager.register_feed(_make_feed("binance_btc"))
        # Seed very low uptime: 100 seconds connected today
        await fake_redis.set(_KEY_UPTIME_SECS.format(name="binance_btc"), "100")

        mock_telegram.send.reset_mock()
        await manager._track_uptime("binance_btc")

        warning_calls = [
            c for c in mock_telegram.send.call_args_list
            if "UPTIME WARNING" in str(c)
        ]
        assert len(warning_calls) == 1
        assert "binance_btc" in str(warning_calls[0])

    async def test_uptime_alert_sent_only_once(
        self, manager: ReconnectionManager, fake_redis, mock_telegram: AsyncMock
    ) -> None:
        """Alert flag prevents duplicate warning within same day."""
        manager.register_feed(_make_feed("binance_btc"))
        await fake_redis.set(_KEY_UPTIME_SECS.format(name="binance_btc"), "100")

        mock_telegram.send.reset_mock()
        await manager._track_uptime("binance_btc")
        await manager._track_uptime("binance_btc")
        await manager._track_uptime("binance_btc")

        warning_calls = [
            c for c in mock_telegram.send.call_args_list
            if "UPTIME WARNING" in str(c)
        ]
        assert len(warning_calls) == 1  # Only first call fires

    async def test_uptime_alert_flag_set_after_alert(
        self, manager: ReconnectionManager, fake_redis, mock_telegram: AsyncMock
    ) -> None:
        manager.register_feed(_make_feed("binance_btc"))
        await fake_redis.set(_KEY_UPTIME_SECS.format(name="binance_btc"), "100")
        await manager._track_uptime("binance_btc")

        flag = await fake_redis.get(_KEY_UPTIME_ALERT.format(name="binance_btc"))
        assert flag == "1"


# ---------------------------------------------------------------------------
# 8. Event logging to Supabase
# ---------------------------------------------------------------------------


class TestEventLogging:
    async def test_log_event_calls_supabase_execute(
        self, manager: ReconnectionManager, mock_supabase: AsyncMock
    ) -> None:
        await manager._log_event("binance_btc", "disconnected", error="timeout")
        mock_supabase.execute.assert_called_once()

    async def test_log_event_includes_session_id(
        self, manager: ReconnectionManager, mock_supabase: AsyncMock
    ) -> None:
        await manager._log_event("binance_btc", "reconnecting", attempt_number=1)
        args = mock_supabase.execute.call_args[0]
        assert "test-session-001" in args

    async def test_log_event_includes_feed_name(
        self, manager: ReconnectionManager, mock_supabase: AsyncMock
    ) -> None:
        await manager._log_event("binance_btc", "failed")
        args = mock_supabase.execute.call_args[0]
        assert "binance_btc" in args

    async def test_log_event_includes_event_type(
        self, manager: ReconnectionManager, mock_supabase: AsyncMock
    ) -> None:
        await manager._log_event("binance_btc", "reconnected", downtime_seconds=15.5)
        args = mock_supabase.execute.call_args[0]
        assert "reconnected" in args

    async def test_reconnect_success_logged(
        self, manager: ReconnectionManager, mock_supabase: AsyncMock
    ) -> None:
        manager.register_feed(_make_feed("binance_btc"))

        with patch("asyncio.sleep", new_callable=AsyncMock):
            await manager._reconnect_feed("binance_btc", time.time() - 5)

        event_types = [str(c) for c in mock_supabase.execute.call_args_list]
        assert any("reconnected" in t for t in event_types)

    async def test_supabase_failure_does_not_block_reconnect(
        self, manager: ReconnectionManager, mock_supabase: AsyncMock
    ) -> None:
        from src.storage.supabase_client import SupabaseUnavailableError

        mock_supabase.execute = AsyncMock(side_effect=SupabaseUnavailableError("db down"))
        manager.register_feed(_make_feed("binance_btc"))

        with patch("asyncio.sleep", new_callable=AsyncMock):
            # Must not raise even if Supabase is down
            result = await manager._reconnect_feed("binance_btc", time.time() - 5)

        assert result is True


# ---------------------------------------------------------------------------
# 9. get_feed_status / get_uptime_stats
# ---------------------------------------------------------------------------


class TestDashboardMethods:
    async def test_get_feed_status_returns_all_feeds(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        manager.register_feed(_make_feed("binance_btc"))
        manager.register_feed(_make_feed("polymarket_midpoint"))
        await manager.report_message("binance_btc")
        await manager.report_message("polymarket_midpoint")

        statuses = await manager.get_feed_status()
        assert "binance_btc" in statuses
        assert "polymarket_midpoint" in statuses

    async def test_get_feed_status_returns_feed_status_objects(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        manager.register_feed(_make_feed("binance_btc"))
        await manager.report_message("binance_btc")

        statuses = await manager.get_feed_status()
        assert isinstance(statuses["binance_btc"], FeedStatus)

    async def test_get_feed_status_connected_feed(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        manager.register_feed(_make_feed("binance_btc"))
        await manager.report_message("binance_btc")

        statuses = await manager.get_feed_status()
        assert statuses["binance_btc"].status == _STATUS_CONNECTED

    async def test_get_feed_status_includes_reconnect_attempt(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        manager.register_feed(_make_feed("binance_btc"))
        manager._current_attempts["binance_btc"] = 3

        statuses = await manager.get_feed_status()
        assert statuses["binance_btc"].current_reconnect_attempt == 3

    async def test_get_uptime_stats_returns_all_feeds(
        self, manager: ReconnectionManager
    ) -> None:
        manager.register_feed(_make_feed("binance_btc"))
        manager.register_feed(_make_feed("polymarket_midpoint"))

        stats = await manager.get_uptime_stats()
        assert "binance_btc" in stats
        assert "polymarket_midpoint" in stats

    async def test_get_uptime_stats_fraction_range(
        self, manager: ReconnectionManager, fake_redis
    ) -> None:
        manager.register_feed(_make_feed("binance_btc"))
        await fake_redis.set(_KEY_UPTIME_SECS.format(name="binance_btc"), "3600")

        stats = await manager.get_uptime_stats()
        assert 0.0 <= stats["binance_btc"] <= 1.0


# ---------------------------------------------------------------------------
# 10. start_monitoring / stop_monitoring
# ---------------------------------------------------------------------------


class TestMonitorLifecycle:
    async def test_start_monitoring_sets_running(
        self, manager: ReconnectionManager
    ) -> None:
        manager.register_feed(_make_feed("binance_btc"))
        await manager.start_monitoring()
        assert manager._running is True
        await manager.stop_monitoring()

    async def test_stop_monitoring_clears_running(
        self, manager: ReconnectionManager
    ) -> None:
        manager.register_feed(_make_feed("binance_btc"))
        await manager.start_monitoring()
        await manager.stop_monitoring()
        assert manager._running is False

    async def test_start_monitoring_idempotent(
        self, manager: ReconnectionManager
    ) -> None:
        manager.register_feed(_make_feed("binance_btc"))
        await manager.start_monitoring()
        task_before = manager._monitor_task
        await manager.start_monitoring()  # Second call — no-op
        assert manager._monitor_task is task_before
        await manager.stop_monitoring()
