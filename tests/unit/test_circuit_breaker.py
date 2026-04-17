"""Unit tests for the circuit breaker.

Tests all four breaker types, state transitions, auto-reset vs manual-reset,
idempotency, and graceful degradation when Supabase is unavailable.

Uses fakeredis for Redis state and AsyncMock for Telegram/Supabase.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from unittest.mock import AsyncMock

from src.safety.circuit_breaker import (
    _KEY_ACC_MANUAL,
    _KEY_ACC_OUTCOMES,
    _KEY_LAT_CONSEC,
    _KEY_LAT_RESET_AT,
    _KEY_LOSS_CUMULATIVE,
    _KEY_LOSS_DAILY,
    _KEY_LOSS_DRAWDOWN,
    _KEY_LOSS_HOURLY,
    _KEY_LOSS_MANUAL,
    _KEY_LOSS_PEAK_EQUITY,
    _KEY_STATUS,
    _KEY_TRIPPED_BY,
    _KEY_VEL_HOUR,
    _KEY_VEL_RESET_AT,
    _STATUS_HALTED,
    _STATUS_TRADING,
    CircuitBreaker,
)
from src.storage.supabase_client import SupabaseUnavailableError

pytestmark = pytest.mark.asyncio


# ===========================================================================
# Velocity breaker
# ===========================================================================


class TestVelocityBreaker:
    async def test_allowed_under_minute_limit(self, cb: CircuitBreaker) -> None:
        for _ in range(10):
            await cb.record_trade()
        can_trade, reason = await cb.check_can_trade()
        assert can_trade is True
        assert reason is None

    async def test_trips_at_11th_trade_in_minute(
        self, cb: CircuitBreaker, mock_telegram: AsyncMock
    ) -> None:
        for _ in range(11):
            await cb.record_trade()
        can_trade, reason = await cb.check_can_trade()
        assert can_trade is False
        assert reason is not None
        assert "velocity" in reason.lower() or "HALTED" in reason

    async def test_trips_at_11th_trade_telegram_alert(
        self, cb: CircuitBreaker, mock_telegram: AsyncMock
    ) -> None:
        for _ in range(11):
            await cb.record_trade()
        mock_telegram.send.assert_called_once()
        call_args = mock_telegram.send.call_args[0][0]
        assert "VELOCITY" in call_args

    async def test_trips_at_11th_trade_supabase_logged(
        self, cb: CircuitBreaker, mock_supabase: AsyncMock
    ) -> None:
        for _ in range(11):
            await cb.record_trade()
        mock_supabase.execute.assert_called_once()
        # event_type is $3 positional arg
        call_args = mock_supabase.execute.call_args[0]
        assert "tripped" in call_args

    async def test_trips_on_hourly_limit(self, cb: CircuitBreaker, fake_redis: object) -> None:
        # Seed hour counter to limit; next trade trips it
        await cb._redis.set(_KEY_VEL_HOUR, "50")
        await cb.record_trade()
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is False

    async def test_auto_resets_after_timeout(
        self, cb: CircuitBreaker, mock_supabase: AsyncMock
    ) -> None:
        for _ in range(11):
            await cb.record_trade()
        # Backdate the reset_at so it has already expired
        await cb._redis.set(_KEY_VEL_RESET_AT, str(time.time() - 1))
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is True

    async def test_auto_reset_logs_event(
        self, cb: CircuitBreaker, mock_supabase: AsyncMock
    ) -> None:
        for _ in range(11):
            await cb.record_trade()
        await cb._redis.set(_KEY_VEL_RESET_AT, str(time.time() - 1))
        await cb.check_can_trade()
        # Last supabase call should be auto_reset
        last_call_args = mock_supabase.execute.call_args[0]
        assert "auto_reset" in last_call_args

    async def test_does_not_reset_before_timeout(self, cb: CircuitBreaker) -> None:
        for _ in range(11):
            await cb.record_trade()
        # reset_at is in the future (set by _trip)
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is False

    async def test_manual_reset_rejected(self, cb: CircuitBreaker) -> None:
        for _ in range(11):
            await cb.record_trade()
        result = await cb.reset_breaker("velocity")
        assert result is False

    async def test_global_status_is_halted(self, cb: CircuitBreaker) -> None:
        for _ in range(11):
            await cb.record_trade()
        status = await cb._redis.get(_KEY_STATUS)
        assert status == _STATUS_HALTED

    async def test_tripped_by_set(self, cb: CircuitBreaker) -> None:
        for _ in range(11):
            await cb.record_trade()
        tripped_by = await cb._redis.get(_KEY_TRIPPED_BY)
        assert tripped_by == "velocity"


# ===========================================================================
# Loss breaker
# ===========================================================================


class TestLossBreaker:
    async def test_does_not_trip_below_hourly_threshold(self, cb: CircuitBreaker) -> None:
        # Hourly limit = 5000 * 0.02 = $100; loss of $99 is safe
        await cb.record_outcome(pnl_usd=-99.0, won=False)
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is True

    async def test_trips_on_hourly_threshold(
        self, cb: CircuitBreaker, mock_telegram: AsyncMock
    ) -> None:
        await cb.record_outcome(pnl_usd=-101.0, won=False)
        can_trade, reason = await cb.check_can_trade()
        assert can_trade is False
        mock_telegram.send.assert_called_once()
        assert "LOSS" in mock_telegram.send.call_args[0][0]

    async def test_trips_on_daily_threshold(self, cb: CircuitBreaker) -> None:
        # Daily limit = $250. Hourly limit = $100. Exceed daily without hourly.
        await cb._redis.set(_KEY_LOSS_HOURLY, "-50.0")  # safe hourly
        await cb._redis.set(_KEY_LOSS_DAILY, "-200.0")  # pre-seed daily
        await cb.record_outcome(pnl_usd=-51.0, won=False)  # -251 daily
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is False
        tripped_by = await cb._redis.get(_KEY_TRIPPED_BY)
        assert tripped_by == "loss"

    async def test_trips_on_drawdown_threshold(self, cb: CircuitBreaker) -> None:
        # Drawdown limit = $500 (10% of $5000).
        # Seed peak=0, cumulative=-500 → drawdown already at $500 (at limit).
        # Adding -$1 pushes current_drawdown to $501 > $500 → trips.
        await cb._redis.set(_KEY_LOSS_PEAK_EQUITY, "0.0")
        await cb._redis.set(_KEY_LOSS_CUMULATIVE, "-500.0")
        await cb.record_outcome(pnl_usd=-1.0, won=False)
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is False

    async def test_win_does_not_trip_loss(self, cb: CircuitBreaker) -> None:
        await cb.record_outcome(pnl_usd=50.0, won=True)
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is True

    async def test_requires_manual_reset_flag_set(self, cb: CircuitBreaker) -> None:
        await cb.record_outcome(pnl_usd=-101.0, won=False)
        flag = await cb._redis.get(_KEY_LOSS_MANUAL)
        assert flag == "1"

    async def test_does_not_auto_reset(self, cb: CircuitBreaker) -> None:
        await cb.record_outcome(pnl_usd=-101.0, won=False)
        # Even if velocity/latency would auto-reset, loss stays halted
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is False

    async def test_manual_reset_restores_trading(self, cb: CircuitBreaker) -> None:
        await cb.record_outcome(pnl_usd=-101.0, won=False)
        result = await cb.reset_breaker("loss", reset_by="cli")
        assert result is True
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is True

    async def test_manual_reset_clears_flag(self, cb: CircuitBreaker) -> None:
        await cb.record_outcome(pnl_usd=-101.0, won=False)
        await cb.reset_breaker("loss")
        flag = await cb._redis.get(_KEY_LOSS_MANUAL)
        assert flag is None

    async def test_manual_reset_sends_telegram(
        self, cb: CircuitBreaker, mock_telegram: AsyncMock
    ) -> None:
        await cb.record_outcome(pnl_usd=-101.0, won=False)
        mock_telegram.reset_mock()
        await cb.reset_breaker("loss", reset_by="cli")
        mock_telegram.send.assert_called_once()
        msg = mock_telegram.send.call_args[0][0]
        assert "reset" in msg.lower() or "✅" in msg

    async def test_manual_reset_logs_supabase(
        self, cb: CircuitBreaker, mock_supabase: AsyncMock
    ) -> None:
        await cb.record_outcome(pnl_usd=-101.0, won=False)
        mock_supabase.reset_mock()
        await cb.reset_breaker("loss", reset_by="cli")
        mock_supabase.execute.assert_called_once()
        call_args = mock_supabase.execute.call_args[0]
        assert "reset" in call_args

    async def test_reset_returns_false_when_not_tripped(self, cb: CircuitBreaker) -> None:
        result = await cb.reset_breaker("loss")
        assert result is False

    async def test_reset_returns_false_for_velocity(self, cb: CircuitBreaker) -> None:
        result = await cb.reset_breaker("velocity")
        assert result is False

    async def test_win_reduces_drawdown(self, cb: CircuitBreaker) -> None:
        # Correct peak-to-trough: a win that recovers a loss returns drawdown to 0.
        # Old (buggy) code would leave drawdown at -50 permanently.
        await cb.record_outcome(pnl_usd=-50.0, won=False)
        await cb.record_outcome(pnl_usd=100.0, won=True)
        # cumulative = +50, peak = +50, current_drawdown = 0
        drawdown = await cb._redis.get(_KEY_LOSS_DRAWDOWN)
        assert float(drawdown) == pytest.approx(0.0)

    async def test_profitable_bot_does_not_trip_drawdown(self, cb: CircuitBreaker) -> None:
        # A bot with gross losses exceeding the drawdown limit but positive net P&L
        # must NOT trip. Drawdown limit = $500. Gross losses = $600, wins = $1200.
        # Pre-seed hourly/daily to 0 so only the drawdown check is exercised.
        await cb._redis.set(_KEY_LOSS_HOURLY, "0.0")
        await cb._redis.set(_KEY_LOSS_DAILY, "0.0")
        for _ in range(6):
            await cb.record_outcome(pnl_usd=-100.0, won=False)  # -$100 each
            await cb.record_outcome(pnl_usd=200.0, won=True)  # +$200 each
        # Net P&L = +$600. Max drawdown at any point = $100 (one loss then win).
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is True


# ===========================================================================
# Accuracy breaker  (profit-factor based, not win-rate based)
# ===========================================================================


class TestAccuracyBreaker:
    async def test_does_not_trip_with_fewer_than_window_trades(self, cb: CircuitBreaker) -> None:
        # 19 losses of $1 (< 20-trade window) → accuracy not evaluated yet.
        # Use $1 to stay under hourly loss limit ($100) so only accuracy is tested.
        for _ in range(19):
            await cb.record_outcome(pnl_usd=-1.0, won=False)
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is True

    async def test_does_not_trip_at_profit_factor_exactly_1(self, cb: CircuitBreaker) -> None:
        # gross_win = $100, gross_loss = $100 → PF = 1.0, threshold is strictly <
        for _ in range(10):
            await cb.record_outcome(pnl_usd=10.0, won=True)
        for _ in range(10):
            await cb.record_outcome(pnl_usd=-10.0, won=False)
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is True

    async def test_trips_when_losses_exceed_wins(
        self, cb: CircuitBreaker, mock_telegram: AsyncMock
    ) -> None:
        # gross_win = $100, gross_loss = $110 → PF ≈ 0.91 < 1.0 → trips
        for _ in range(10):
            await cb.record_outcome(pnl_usd=10.0, won=True)
        for _ in range(10):
            await cb.record_outcome(pnl_usd=-11.0, won=False)
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is False
        mock_telegram.send.assert_called_once()
        assert "ACCURACY" in mock_telegram.send.call_args[0][0]

    async def test_profitable_bot_with_low_win_rate_does_not_trip(
        self, cb: CircuitBreaker
    ) -> None:
        # 25% win rate but large wins: 5×$50 win, 15×$5 loss
        # gross_win = $250, gross_loss = $75 → PF ≈ 3.33 → no trip
        for _ in range(5):
            await cb.record_outcome(pnl_usd=50.0, won=True)
        for _ in range(15):
            await cb.record_outcome(pnl_usd=-5.0, won=False)
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is True

    async def test_trips_with_high_win_rate_but_small_wins_large_losses(
        self, cb: CircuitBreaker
    ) -> None:
        # 60% win rate but small wins, large losses: 12×$5 win, 8×$20 loss
        # gross_win = $60, gross_loss = $160 → PF = 0.375 < 1.0 → trips
        for _ in range(12):
            await cb.record_outcome(pnl_usd=5.0, won=True)
        for _ in range(8):
            await cb.record_outcome(pnl_usd=-20.0, won=False)
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is False

    async def test_only_uses_last_20_trades(self, cb: CircuitBreaker) -> None:
        # First 10 trades: large wins ($100 each) — pushed out of window.
        # Last 20: 5×$5 win, 15×$10 loss → gross_win $25, gross_loss $150 → trips.
        for _ in range(10):
            await cb.record_outcome(pnl_usd=100.0, won=True)
        for _ in range(5):
            await cb.record_outcome(pnl_usd=5.0, won=True)
        for _ in range(15):
            await cb.record_outcome(pnl_usd=-10.0, won=False)
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is False

    async def test_list_length_capped_at_window(self, cb: CircuitBreaker) -> None:
        for _ in range(30):
            await cb.record_outcome(pnl_usd=1.0, won=True)
        length = await cb._redis.llen(_KEY_ACC_OUTCOMES)
        assert length == 20

    async def test_all_wins_does_not_trip(self, cb: CircuitBreaker) -> None:
        # gross_loss = 0 → profit factor = inf → must not trip
        for _ in range(20):
            await cb.record_outcome(pnl_usd=10.0, won=True)
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is True

    async def test_requires_manual_reset_flag_set(self, cb: CircuitBreaker) -> None:
        # 12×$5 win, 8×$20 loss → PF < 1.0 → trips → flag set
        for _ in range(12):
            await cb.record_outcome(pnl_usd=5.0, won=True)
        for _ in range(8):
            await cb.record_outcome(pnl_usd=-20.0, won=False)
        flag = await cb._redis.get(_KEY_ACC_MANUAL)
        assert flag == "1"

    async def test_manual_reset_restores_trading(self, cb: CircuitBreaker) -> None:
        for _ in range(12):
            await cb.record_outcome(pnl_usd=5.0, won=True)
        for _ in range(8):
            await cb.record_outcome(pnl_usd=-20.0, won=False)
        result = await cb.reset_breaker("accuracy")
        assert result is True
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is True

    async def test_reset_returns_false_for_latency(self, cb: CircuitBreaker) -> None:
        result = await cb.reset_breaker("latency")
        assert result is False


# ===========================================================================
# Latency breaker
# ===========================================================================


class TestLatencyBreaker:
    async def test_does_not_trip_on_fast_executions(self, cb: CircuitBreaker) -> None:
        for _ in range(5):
            await cb.record_latency(499.0)
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is True

    async def test_trips_after_3_consecutive_slow(
        self, cb: CircuitBreaker, mock_telegram: AsyncMock
    ) -> None:
        for _ in range(3):
            await cb.record_latency(501.0)
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is False
        assert "LATENCY" in mock_telegram.send.call_args[0][0]

    async def test_resets_counter_on_fast_execution(self, cb: CircuitBreaker) -> None:
        await cb.record_latency(501.0)
        await cb.record_latency(501.0)
        await cb.record_latency(499.0)  # fast — resets counter to 0
        await cb.record_latency(501.0)
        await cb.record_latency(501.0)  # only 2 consecutive now
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is True

    async def test_counter_set_to_zero_on_fast(self, cb: CircuitBreaker) -> None:
        await cb.record_latency(501.0)
        await cb.record_latency(499.0)
        val = await cb._redis.get(_KEY_LAT_CONSEC)
        assert val == "0"

    async def test_auto_resets_after_timeout(self, cb: CircuitBreaker) -> None:
        for _ in range(3):
            await cb.record_latency(501.0)
        await cb._redis.set(_KEY_LAT_RESET_AT, str(time.time() - 1))
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is True

    async def test_does_not_auto_reset_before_timeout(self, cb: CircuitBreaker) -> None:
        for _ in range(3):
            await cb.record_latency(501.0)
        # reset_at was set to future by _trip — still halted
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is False

    async def test_auto_reset_logs_event(
        self, cb: CircuitBreaker, mock_supabase: AsyncMock
    ) -> None:
        for _ in range(3):
            await cb.record_latency(501.0)
        await cb._redis.set(_KEY_LAT_RESET_AT, str(time.time() - 1))
        await cb.check_can_trade()
        last_call = mock_supabase.execute.call_args[0]
        assert "auto_reset" in last_call

    async def test_manual_reset_rejected(self, cb: CircuitBreaker) -> None:
        for _ in range(3):
            await cb.record_latency(501.0)
        result = await cb.reset_breaker("latency")
        assert result is False


# ===========================================================================
# Global state and interactions
# ===========================================================================


class TestGlobalState:
    async def test_trading_allowed_initially(self, cb: CircuitBreaker) -> None:
        can_trade, reason = await cb.check_can_trade()
        assert can_trade is True
        assert reason is None

    async def test_status_is_halted_when_velocity_trips(self, cb: CircuitBreaker) -> None:
        for _ in range(11):
            await cb.record_trade()
        status = await cb._redis.get(_KEY_STATUS)
        assert status == _STATUS_HALTED

    async def test_two_breakers_both_must_clear(self, cb: CircuitBreaker) -> None:
        # Trip velocity
        for _ in range(11):
            await cb.record_trade()
        # Trip loss
        await cb.record_outcome(pnl_usd=-101.0, won=False)

        # Auto-expire velocity
        await cb._redis.set(_KEY_VEL_RESET_AT, str(time.time() - 1))
        can_trade, _ = await cb.check_can_trade()
        # Loss still active — must remain halted
        assert can_trade is False

        # Now also reset loss
        await cb.reset_breaker("loss")
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is True

    async def test_get_status_returns_complete_dict(self, cb: CircuitBreaker) -> None:
        status = await cb.get_status()
        assert "global_status" in status
        assert "tripped_by" in status
        assert "tripped_at" in status
        assert "velocity" in status
        assert "loss" in status
        assert "accuracy" in status
        assert "latency" in status
        assert isinstance(status["velocity"]["minute_count"], int)

    async def test_get_status_reflects_tripped_state(self, cb: CircuitBreaker) -> None:
        for _ in range(11):
            await cb.record_trade()
        status = await cb.get_status()
        assert status["global_status"] == _STATUS_HALTED
        assert status["velocity"]["tripped"] is True
        assert status["loss"]["tripped"] is False

    async def test_get_status_profit_factor_none_below_window(self, cb: CircuitBreaker) -> None:
        for _ in range(10):
            await cb.record_outcome(pnl_usd=1.0, won=True)
        status = await cb.get_status()
        assert status["accuracy"]["profit_factor"] is None

    async def test_get_status_profit_factor_computed_at_window(self, cb: CircuitBreaker) -> None:
        # 10×$2 win, 10×$1 loss → gross_win $20, gross_loss $10 → PF = 2.0
        for _ in range(10):
            await cb.record_outcome(pnl_usd=2.0, won=True)
        for _ in range(10):
            await cb.record_outcome(pnl_usd=-1.0, won=False)
        status = await cb.get_status()
        assert status["accuracy"]["profit_factor"] == pytest.approx(2.0)

    async def test_status_restored_after_both_auto_reset(self, cb: CircuitBreaker) -> None:
        for _ in range(11):
            await cb.record_trade()
        for _ in range(3):
            await cb.record_latency(501.0)
        await cb._redis.set(_KEY_VEL_RESET_AT, str(time.time() - 1))
        await cb._redis.set(_KEY_LAT_RESET_AT, str(time.time() - 1))
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is True
        status_val = await cb._redis.get(_KEY_STATUS)
        assert status_val == _STATUS_TRADING


# ===========================================================================
# clear_state (session reset)
# ===========================================================================


class TestClearState:
    async def test_clears_halted_status(self, cb: CircuitBreaker) -> None:
        # Trip the breaker then clear — trading must be allowed again
        for _ in range(11):
            await cb.record_trade()
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is False

        await cb.clear_state()
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is True

    async def test_clears_loss_manual_flag(self, cb: CircuitBreaker) -> None:
        await cb.record_outcome(pnl_usd=-101.0, won=False)
        await cb.clear_state()
        flag = await cb._redis.get(_KEY_LOSS_MANUAL)
        assert flag is None

    async def test_clears_accuracy_outcomes_list(self, cb: CircuitBreaker) -> None:
        for _ in range(20):
            await cb.record_outcome(pnl_usd=1.0, won=True)
        await cb.clear_state()
        length = await cb._redis.llen(_KEY_ACC_OUTCOMES)
        assert length == 0

    async def test_clears_loss_drawdown_keys(self, cb: CircuitBreaker) -> None:
        await cb.record_outcome(pnl_usd=-50.0, won=False)
        await cb.clear_state()
        drawdown = await cb._redis.get(_KEY_LOSS_DRAWDOWN)
        assert drawdown is None

    async def test_accuracy_needs_20_fresh_trades_after_clear(
        self, cb: CircuitBreaker
    ) -> None:
        # Simulate a bad previous session, then clear and start fresh.
        # 19 trades in the new session (all losses) should NOT trip.
        for _ in range(12):
            await cb.record_outcome(pnl_usd=5.0, won=True)
        for _ in range(8):
            await cb.record_outcome(pnl_usd=-20.0, won=False)
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is False  # tripped by bad session

        await cb.clear_state()

        for _ in range(19):
            await cb.record_outcome(pnl_usd=-1.0, won=False)  # < 20 → no eval
        can_trade, _ = await cb.check_can_trade()
        assert can_trade is True  # window not full yet


# ===========================================================================
# Idempotency (duplicate-trip guard)
# ===========================================================================


class TestIdempotency:
    async def test_velocity_trip_is_idempotent(
        self, cb: CircuitBreaker, mock_telegram: AsyncMock, mock_supabase: AsyncMock
    ) -> None:
        # First trip
        for _ in range(11):
            await cb.record_trade()
        # Should not re-send alert or re-log for same breaker
        for _ in range(5):
            await cb.record_trade()
        assert mock_telegram.send.call_count == 1
        assert mock_supabase.execute.call_count == 1

    async def test_loss_trip_is_idempotent(
        self, cb: CircuitBreaker, mock_telegram: AsyncMock, mock_supabase: AsyncMock
    ) -> None:
        await cb.record_outcome(pnl_usd=-101.0, won=False)
        await cb.record_outcome(pnl_usd=-50.0, won=False)
        assert mock_telegram.send.call_count == 1
        assert mock_supabase.execute.call_count == 1


# ===========================================================================
# Graceful degradation — Supabase unavailable
# ===========================================================================


class TestGracefulDegradation:
    async def test_supabase_failure_does_not_block_trip(
        self, cb: CircuitBreaker, mock_supabase: AsyncMock
    ) -> None:
        mock_supabase.execute.side_effect = SupabaseUnavailableError("DB down")
        for _ in range(11):
            await cb.record_trade()
        # Redis state must still be set correctly
        status = await cb._redis.get(_KEY_STATUS)
        assert status == _STATUS_HALTED

    async def test_telegram_failure_does_not_block_trip(
        self, cb: CircuitBreaker, mock_telegram: AsyncMock
    ) -> None:
        mock_telegram.send.return_value = False
        for _ in range(11):
            await cb.record_trade()
        status = await cb._redis.get(_KEY_STATUS)
        assert status == _STATUS_HALTED
