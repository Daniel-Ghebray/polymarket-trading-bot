"""Circuit breaker — automatic kill switch for trading.

Four independent breakers protect capital by stopping fast:
  - Velocity:  too many trades too fast → auto-resets after timeout
  - Loss:      too much money lost      → requires manual reset
  - Accuracy:  signal quality degraded  → requires manual reset
  - Latency:   system too slow          → auto-resets after timeout

Any single breaker trips the global HALTED status. All state lives in
Redis so the breaker survives process restarts. Supabase stores a
permanent audit log of every trip and reset.

Spec: docs/specs/circuit-breaker.md
"""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from src.alerts.telegram import AlertLevel, TelegramAlerter
from src.storage.supabase_client import SupabaseClient, SupabaseUnavailableError

if TYPE_CHECKING:
    from src.config.settings import Settings
    from src.storage.redis_client import RedisClient

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Redis key constants  (following cb:{breaker}:{field} convention)
# ---------------------------------------------------------------------------
_KEY_STATUS = "cb:status"
_KEY_TRIPPED_BY = "cb:tripped_by"
_KEY_TRIPPED_AT = "cb:tripped_at"

_KEY_VEL_MINUTE = "cb:velocity:minute"
_KEY_VEL_HOUR = "cb:velocity:hour"
_KEY_VEL_RESET_AT = "cb:velocity:reset_at"

_KEY_LOSS_HOURLY = "cb:loss:hourly_pnl"
_KEY_LOSS_DAILY = "cb:loss:daily_pnl"
_KEY_LOSS_DRAWDOWN = "cb:loss:total_drawdown"  # stored as negative; peak - cumulative
_KEY_LOSS_PEAK_EQUITY = "cb:loss:peak_equity"  # highest cumulative P&L seen
_KEY_LOSS_CUMULATIVE = "cb:loss:cumulative_pnl"  # running sum of all P&L (wins + losses)
_KEY_LOSS_MANUAL = "cb:loss:manual_reset"

_KEY_ACC_OUTCOMES = "cb:accuracy:outcomes"
_KEY_ACC_MANUAL = "cb:accuracy:manual_reset"

_KEY_LAT_CONSEC = "cb:latency:consecutive_slow"
_KEY_LAT_RESET_AT = "cb:latency:reset_at"

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_STATUS_TRADING = "TRADING"
_STATUS_HALTED = "HALTED"

_MANUAL_RESET_BREAKERS = frozenset({"loss", "accuracy"})
_AUTO_RESET_BREAKERS = frozenset({"velocity", "latency"})
_ALL_BREAKERS = _MANUAL_RESET_BREAKERS | _AUTO_RESET_BREAKERS

_CHECK_CAN_TRADE_CACHE_TTL = 5.0  # seconds to cache check_can_trade() result

_INSERT_CB_EVENT = """
INSERT INTO circuit_breaker_events
    (session_id, breaker_type, event_type, reason, context, reset_by)
VALUES
    ($1, $2, $3, $4, $5::jsonb, $6)
"""


class CircuitBreaker:
    """Automatic kill switch with four independent trip conditions.

    All state is in Redis — survives restarts. Supabase logs every event.
    Telegram sends real-time alerts. Any single breaker halts trading.

    Args:
        redis: Connected RedisClient instance.
        telegram: TelegramAlerter instance (alerts are best-effort).
        supabase: Connected SupabaseClient for event logging.
        settings: Application settings containing all CB thresholds.
        session_id: Unique session identifier for Supabase logs.
    """

    def __init__(
        self,
        redis: RedisClient,
        telegram: TelegramAlerter,
        supabase: SupabaseClient,
        settings: Settings,
        session_id: str,
    ) -> None:
        self._redis = redis
        self._telegram = telegram
        self._supabase = supabase
        self._settings = settings
        self._session_id = session_id
        # In-memory cache for check_can_trade() — invalidated on every trip/reset
        self._can_trade_cache: tuple[bool, str | None] | None = None
        self._can_trade_cache_expires: float = 0.0

    # -----------------------------------------------------------------------
    # Public API
    # -----------------------------------------------------------------------

    async def check_can_trade(self) -> tuple[bool, str | None]:
        """Check if trading is currently permitted.

        Checks the global HALTED status first. If halted, runs the
        auto-reset check for velocity and latency timeouts before
        returning the result — so stale halts clear themselves on the
        next call without a background task.

        Returns:
            (True, None) if trading is allowed.
            (False, reason) if blocked, where reason names the breaker.

        Raises:
            RedisUnavailableError: If Redis cannot be reached.
        """
        now = time.time()
        if self._can_trade_cache is not None and now < self._can_trade_cache_expires:
            return self._can_trade_cache

        status = await self._redis.get(_KEY_STATUS)
        if status != _STATUS_HALTED:
            result: tuple[bool, str | None] = (True, None)
            self._can_trade_cache = result
            self._can_trade_cache_expires = now + _CHECK_CAN_TRADE_CACHE_TTL
            return result

        # Attempt to auto-reset timed-out breakers before deciding
        await self._check_auto_resets()

        # Re-read status after potential auto-resets
        status = await self._redis.get(_KEY_STATUS)
        if status != _STATUS_HALTED:
            result = (True, None)
            self._can_trade_cache = result
            self._can_trade_cache_expires = now + _CHECK_CAN_TRADE_CACHE_TTL
            return result

        tripped_by = await self._redis.get(_KEY_TRIPPED_BY) or "unknown"
        tripped_at = await self._redis.get(_KEY_TRIPPED_AT) or ""
        reason = f"Circuit breaker HALTED by '{tripped_by}' at {tripped_at}"
        result = (False, reason)
        self._can_trade_cache = result
        self._can_trade_cache_expires = now + _CHECK_CAN_TRADE_CACHE_TTL
        return result

    async def record_trade(self) -> None:
        """Record a trade placement and update velocity counters.

        Must be called immediately after every trade submission.
        TTLs are set only when the key is first created so the rate
        window reflects when it opened, not the last trade.

        Raises:
            RedisUnavailableError: If Redis cannot be reached.
        """
        minute_count = await self._redis.incr_with_ttl(_KEY_VEL_MINUTE, 60)
        hour_count = await self._redis.incr_with_ttl(_KEY_VEL_HOUR, 3600)

        if minute_count > self._settings.cb_velocity_per_minute:
            await self._trip(
                "velocity",
                f"VELOCITY BREAKER: {minute_count} trades in last minute "
                f"(limit {self._settings.cb_velocity_per_minute})",
                {"minute_count": minute_count, "hour_count": hour_count, "window": "minute"},
            )
        elif hour_count > self._settings.cb_velocity_per_hour:
            await self._trip(
                "velocity",
                f"VELOCITY BREAKER: {hour_count} trades in last hour "
                f"(limit {self._settings.cb_velocity_per_hour})",
                {"minute_count": minute_count, "hour_count": hour_count, "window": "hour"},
            )

    async def record_outcome(self, pnl_usd: float, won: bool) -> None:
        """Record a trade outcome. Updates loss and accuracy breakers.

        Called after every fill or close with realized PnL and win/loss.
        Loss thresholds are compared against capital × configured pct.
        Accuracy is evaluated by profit factor over the last N trades —
        trips when gross losses exceed gross wins in the rolling window.

        NOTE: PnL accumulation uses read-modify-write (not atomic). Safe
        for single-process paper trading; replace with Lua script for live.

        Args:
            pnl_usd: Realized PnL in USD. Negative for losses.
            won: Kept for backward compatibility; win/loss derived from pnl_usd sign.

        Raises:
            RedisUnavailableError: If Redis cannot be reached.
        """
        await self._update_loss(pnl_usd)
        await self._update_accuracy(pnl_usd)

    async def record_latency(self, latency_ms: float) -> None:
        """Record an execution latency measurement.

        Resets the consecutive-slow counter on a fast result. Trips
        the latency breaker after cb_latency_consecutive slow results
        in a row.

        Args:
            latency_ms: Round-trip execution latency in milliseconds.

        Raises:
            RedisUnavailableError: If Redis cannot be reached.
        """
        if latency_ms > self._settings.cb_latency_ms:
            consecutive = await self._redis.increment(_KEY_LAT_CONSEC)
            if consecutive >= self._settings.cb_latency_consecutive:
                await self._trip(
                    "latency",
                    f"LATENCY BREAKER: {latency_ms:.0f}ms "
                    f"({consecutive} consecutive slow executions, "
                    f"limit {self._settings.cb_latency_ms:.0f}ms)",
                    {"latency_ms": latency_ms, "consecutive": consecutive},
                )
        else:
            await self._redis.set(_KEY_LAT_CONSEC, "0")

    async def clear_state(self) -> None:
        """Delete all circuit breaker Redis keys for a clean session start.

        Called once at paper trading startup — before any feeds connect or
        trades are recorded — so every session begins with all breakers open
        and no carry-over from a previous run.

        Raises:
            RedisUnavailableError: If Redis cannot be reached.
        """
        self._can_trade_cache = None
        await self._redis.delete(
            _KEY_STATUS,
            _KEY_TRIPPED_BY,
            _KEY_TRIPPED_AT,
            _KEY_VEL_MINUTE,
            _KEY_VEL_HOUR,
            _KEY_VEL_RESET_AT,
            _KEY_LOSS_HOURLY,
            _KEY_LOSS_DAILY,
            _KEY_LOSS_DRAWDOWN,
            _KEY_LOSS_PEAK_EQUITY,
            _KEY_LOSS_CUMULATIVE,
            _KEY_LOSS_MANUAL,
            _KEY_ACC_OUTCOMES,
            _KEY_ACC_MANUAL,
            _KEY_LAT_CONSEC,
            _KEY_LAT_RESET_AT,
        )
        logger.info("Circuit breaker state cleared for new session")

    async def reset_breaker(self, breaker: str, reset_by: str = "cli") -> bool:
        """Manually reset a loss or accuracy breaker.

        Velocity and latency auto-reset — this method rejects them.
        After clearing the breaker-specific flag, re-evaluates whether
        all breakers are clear and restores TRADING status if so.

        Args:
            breaker: "loss" or "accuracy". "velocity"/"latency" are rejected.
            reset_by: Caller label for the audit log: "cli" or "telegram".

        Returns:
            True if reset was applied. False if rejected or not tripped.

        Raises:
            RedisUnavailableError: If Redis cannot be reached.
        """
        if breaker not in _MANUAL_RESET_BREAKERS:
            logger.warning(
                "reset_breaker called for non-manual breaker",
                extra={"breaker": breaker},
            )
            return False

        manual_key = _KEY_LOSS_MANUAL if breaker == "loss" else _KEY_ACC_MANUAL
        is_tripped = await self._redis.get(manual_key)
        if not is_tripped:
            logger.warning(
                "reset_breaker called but breaker is not tripped",
                extra={"breaker": breaker},
            )
            return False

        await self._redis.delete(manual_key)
        self._can_trade_cache = None  # Force fresh check on next call
        logger.info("Circuit breaker reset", extra={"breaker": breaker, "reset_by": reset_by})

        await self._restore_trading_if_all_clear()

        await self._telegram.send(
            f"✅ {breaker.upper()} breaker reset by {reset_by}. Trading may resume.",
            AlertLevel.INFO,
        )
        await self._log_event(
            breaker_type=breaker,
            event_type="reset",
            reason=f"{breaker} breaker manually reset by {reset_by}",
            context={},
            reset_by=reset_by,
        )
        return True

    async def get_status(self) -> dict[str, Any]:
        """Return a full snapshot of all four breakers.

        Returns:
            Dict with global_status, tripped_by, tripped_at, and one
            sub-dict per breaker with its current state and counters.

        Raises:
            RedisUnavailableError: If Redis cannot be reached.
        """
        global_status = await self._redis.get(_KEY_STATUS) or _STATUS_TRADING
        tripped_by = await self._redis.get(_KEY_TRIPPED_BY)
        tripped_at = await self._redis.get(_KEY_TRIPPED_AT)

        # Velocity
        minute_raw = await self._redis.get(_KEY_VEL_MINUTE)
        hour_raw = await self._redis.get(_KEY_VEL_HOUR)
        vel_reset_raw = await self._redis.get(_KEY_VEL_RESET_AT)
        vel_tripped = vel_reset_raw is not None

        # Loss
        hourly_raw = await self._redis.get(_KEY_LOSS_HOURLY)
        daily_raw = await self._redis.get(_KEY_LOSS_DAILY)
        drawdown_raw = await self._redis.get(_KEY_LOSS_DRAWDOWN)
        cumulative_raw = await self._redis.get(_KEY_LOSS_CUMULATIVE)
        peak_raw = await self._redis.get(_KEY_LOSS_PEAK_EQUITY)
        loss_manual = await self._redis.get(_KEY_LOSS_MANUAL)
        loss_tripped = loss_manual is not None

        # Accuracy
        outcomes = await self._redis.lrange(_KEY_ACC_OUTCOMES, 0, -1)
        acc_manual = await self._redis.get(_KEY_ACC_MANUAL)
        acc_tripped = acc_manual is not None
        profit_factor: float | None = None
        if len(outcomes) >= self._settings.cb_accuracy_window:
            pnls = [float(v) for v in outcomes]
            gross_win = sum(v for v in pnls if v > 0)
            gross_loss = abs(sum(v for v in pnls if v < 0))
            profit_factor = gross_win / gross_loss if gross_loss > 0 else float("inf")

        # Latency
        consec_raw = await self._redis.get(_KEY_LAT_CONSEC)
        lat_reset_raw = await self._redis.get(_KEY_LAT_RESET_AT)
        lat_tripped = lat_reset_raw is not None

        return {
            "global_status": global_status,
            "tripped_by": tripped_by,
            "tripped_at": tripped_at,
            "velocity": {
                "tripped": vel_tripped,
                "minute_count": int(minute_raw) if minute_raw else 0,
                "hour_count": int(hour_raw) if hour_raw else 0,
                "reset_at": float(vel_reset_raw) if vel_reset_raw else None,
            },
            "loss": {
                "tripped": loss_tripped,
                "hourly_pnl": float(hourly_raw) if hourly_raw else 0.0,
                "daily_pnl": float(daily_raw) if daily_raw else 0.0,
                "total_drawdown": float(drawdown_raw) if drawdown_raw else 0.0,
                "cumulative_pnl": float(cumulative_raw) if cumulative_raw else 0.0,
                "peak_equity": float(peak_raw) if peak_raw else 0.0,
                "requires_manual_reset": True,
            },
            "accuracy": {
                "tripped": acc_tripped,
                "outcomes_count": len(outcomes),
                "profit_factor": profit_factor,
                "requires_manual_reset": True,
            },
            "latency": {
                "tripped": lat_tripped,
                "consecutive_slow": int(consec_raw) if consec_raw else 0,
                "reset_at": float(lat_reset_raw) if lat_reset_raw else None,
            },
        }

    # -----------------------------------------------------------------------
    # Internal helpers
    # -----------------------------------------------------------------------

    async def _update_loss(self, pnl_usd: float) -> None:
        """Accumulate PnL into loss buckets and check thresholds.

        Uses proper peak-to-trough drawdown: tracks running cumulative P&L
        and the highest cumulative P&L seen so far (peak equity). Drawdown is
        peak_equity - cumulative_pnl. Wins reduce drawdown — a profitable bot
        will never trip the total-drawdown check even if gross losses are large.

        Args:
            pnl_usd: Realized PnL for this trade (negative = loss).
        """
        capital = self._settings.starting_capital
        hourly_limit = -(capital * self._settings.cb_loss_hourly_pct)
        daily_limit = -(capital * self._settings.cb_loss_daily_pct)
        drawdown_limit = capital * self._settings.cb_loss_total_pct  # positive threshold

        # --- Hourly accumulator (rolling 1h TTL) ---
        hourly_raw = await self._redis.get(_KEY_LOSS_HOURLY)
        new_hourly = (float(hourly_raw) if hourly_raw else 0.0) + pnl_usd
        await self._redis.set(_KEY_LOSS_HOURLY, str(new_hourly), ttl_seconds=3600)

        # --- Daily accumulator (resets at UTC midnight) ---
        daily_raw = await self._redis.get(_KEY_LOSS_DAILY)
        new_daily = (float(daily_raw) if daily_raw else 0.0) + pnl_usd
        now_utc = datetime.now(UTC)
        secs_until_midnight = 86400 - (now_utc.hour * 3600 + now_utc.minute * 60 + now_utc.second)
        await self._redis.set(_KEY_LOSS_DAILY, str(new_daily), ttl_seconds=secs_until_midnight)

        # --- Peak-to-trough drawdown (no TTL — persists across restarts) ---
        cumulative_raw = await self._redis.get(_KEY_LOSS_CUMULATIVE)
        new_cumulative = (float(cumulative_raw) if cumulative_raw else 0.0) + pnl_usd
        await self._redis.set(_KEY_LOSS_CUMULATIVE, str(new_cumulative))

        peak_raw = await self._redis.get(_KEY_LOSS_PEAK_EQUITY)
        peak = float(peak_raw) if peak_raw else 0.0
        if new_cumulative > peak:
            peak = new_cumulative
            await self._redis.set(_KEY_LOSS_PEAK_EQUITY, str(peak))

        current_drawdown = peak - new_cumulative  # always >= 0
        await self._redis.set(_KEY_LOSS_DRAWDOWN, str(-current_drawdown))  # store negative

        # --- Check thresholds ---
        if new_hourly < hourly_limit:
            pct = abs(new_hourly / capital) * 100
            await self._trip(
                "loss",
                f"LOSS BREAKER: Down ${abs(new_hourly):.2f} ({pct:.1f}%) this hour."
                " Manual reset required.",
                {"hourly_pnl": new_hourly, "daily_pnl": new_daily, "period": "hourly"},
            )
        elif new_daily < daily_limit:
            pct = abs(new_daily / capital) * 100
            await self._trip(
                "loss",
                f"LOSS BREAKER: Down ${abs(new_daily):.2f} ({pct:.1f}%) today."
                " Manual reset required.",
                {"hourly_pnl": new_hourly, "daily_pnl": new_daily, "period": "daily"},
            )
        elif current_drawdown > drawdown_limit:
            pct = current_drawdown / capital * 100
            await self._trip(
                "loss",
                f"LOSS BREAKER: Total drawdown ${current_drawdown:.2f} ({pct:.1f}%)."
                " Manual reset required.",
                {
                    "total_drawdown": current_drawdown,
                    "cumulative_pnl": new_cumulative,
                    "peak_equity": peak,
                    "period": "drawdown",
                },
            )

    async def _update_accuracy(self, pnl_usd: float) -> None:
        """Append trade P&L to the rolling window and check profit factor.

        Profit factor = gross_wins / abs(gross_losses) over the last N trades.
        Trips when profit_factor < cb_accuracy_min_profit_factor (default 1.0),
        meaning cumulative losses in the window exceed cumulative wins.

        Unlike a win-rate check, this correctly handles strategies with low
        win rates but outsized wins (e.g. 25% win rate, $200 avg win vs $20
        avg loss is profitable and should NOT trip).

        Args:
            pnl_usd: Realized PnL for this trade (positive = win, negative = loss).
        """
        await self._redis.rpush(_KEY_ACC_OUTCOMES, str(round(pnl_usd, 4)))
        await self._redis.ltrim(_KEY_ACC_OUTCOMES, -self._settings.cb_accuracy_window, -1)
        outcomes = await self._redis.lrange(_KEY_ACC_OUTCOMES, 0, -1)

        # Only evaluate once the full window is populated with current-session
        # outcomes.  clear_state() wipes this list on every session start, so
        # this guarantees at least cb_accuracy_window trades from THIS session
        # before any trip can fire.
        if len(outcomes) >= self._settings.cb_accuracy_window:
            pnls = [float(v) for v in outcomes]
            gross_win = sum(v for v in pnls if v > 0)
            gross_loss = abs(sum(v for v in pnls if v < 0))
            if gross_loss == 0:
                return  # All wins — cannot trip
            profit_factor = gross_win / gross_loss
            min_pf = self._settings.cb_accuracy_min_profit_factor
            if profit_factor < min_pf:
                await self._trip(
                    "accuracy",
                    f"ACCURACY BREAKER: Profit factor {profit_factor:.2f}x over last "
                    f"{len(outcomes)} trades (minimum {min_pf:.1f}x). Manual reset required.",
                    {"profit_factor": profit_factor, "outcomes_count": len(outcomes)},
                )

    async def _trip(self, breaker: str, reason: str, context: dict[str, Any]) -> None:
        """Trip a breaker: set global HALTED, alert Telegram, log to Supabase.

        Idempotent — if this exact breaker is already the active tripper,
        this is a no-op to prevent duplicate alerts and log entries.

        Args:
            breaker: One of "velocity", "loss", "accuracy", "latency".
            reason: Human-readable reason string for alerts and logs.
            context: Breaker-specific state snapshot for Supabase JSONB.
        """
        current_status = await self._redis.get(_KEY_STATUS)
        current_tripped_by = await self._redis.get(_KEY_TRIPPED_BY)
        if current_status == _STATUS_HALTED and current_tripped_by == breaker:
            return  # Already tripped by this breaker — prevent alert spam

        self._can_trade_cache = None  # Force fresh check on next call
        now_iso = datetime.now(UTC).isoformat()
        await self._redis.set(_KEY_STATUS, _STATUS_HALTED)
        await self._redis.set(_KEY_TRIPPED_BY, breaker)
        await self._redis.set(_KEY_TRIPPED_AT, now_iso)

        # Set breaker-specific flags
        if breaker == "velocity":
            reset_at = time.time() + self._settings.cb_velocity_reset_seconds
            await self._redis.set(_KEY_VEL_RESET_AT, str(reset_at))
        elif breaker == "loss":
            await self._redis.set(_KEY_LOSS_MANUAL, "1")
        elif breaker == "accuracy":
            await self._redis.set(_KEY_ACC_MANUAL, "1")
        elif breaker == "latency":
            reset_at = time.time() + self._settings.cb_latency_reset_seconds
            await self._redis.set(_KEY_LAT_RESET_AT, str(reset_at))

        logger.error(
            "Circuit breaker tripped",
            extra={"breaker": breaker, "reason": reason},
        )
        await self._telegram.send(f"🚨 {reason}", AlertLevel.CRITICAL)
        await self._log_event(
            breaker_type=breaker,
            event_type="tripped",
            reason=reason,
            context=context,
        )

    async def _check_auto_resets(self) -> None:
        """Check velocity and latency reset timers; clear them if expired.

        Called from check_can_trade() when status is HALTED. Evaluates
        each auto-reset key and, if expired, deletes the keys and calls
        _restore_trading_if_all_clear() to update global status.
        """
        now = time.time()

        vel_reset_raw = await self._redis.get(_KEY_VEL_RESET_AT)
        if vel_reset_raw and float(vel_reset_raw) <= now:
            await self._redis.delete(_KEY_VEL_MINUTE, _KEY_VEL_HOUR, _KEY_VEL_RESET_AT)
            await self._restore_trading_if_all_clear()
            await self._log_event(
                "velocity",
                "auto_reset",
                "Velocity breaker auto-reset after timeout",
                {"reset_at": vel_reset_raw},
                reset_by="auto",
            )
            logger.info("Velocity breaker auto-reset")

        lat_reset_raw = await self._redis.get(_KEY_LAT_RESET_AT)
        if lat_reset_raw and float(lat_reset_raw) <= now:
            await self._redis.delete(_KEY_LAT_CONSEC, _KEY_LAT_RESET_AT)
            await self._restore_trading_if_all_clear()
            await self._log_event(
                "latency",
                "auto_reset",
                "Latency breaker auto-reset after timeout",
                {"reset_at": lat_reset_raw},
                reset_by="auto",
            )
            logger.info("Latency breaker auto-reset")

    async def _restore_trading_if_all_clear(self) -> None:
        """Restore global TRADING status if no breakers remain active.

        Checks each breaker's individual flag independently. All four
        must be clear before TRADING is restored — a second breaker
        that tripped while the first was active would otherwise be missed.
        """
        vel_tripped = (await self._redis.get(_KEY_VEL_RESET_AT)) is not None
        lat_tripped = (await self._redis.get(_KEY_LAT_RESET_AT)) is not None
        loss_tripped = (await self._redis.get(_KEY_LOSS_MANUAL)) is not None
        acc_tripped = (await self._redis.get(_KEY_ACC_MANUAL)) is not None

        if not any([vel_tripped, lat_tripped, loss_tripped, acc_tripped]):
            await self._redis.set(_KEY_STATUS, _STATUS_TRADING)
            await self._redis.delete(_KEY_TRIPPED_BY, _KEY_TRIPPED_AT)
            logger.info("All circuit breakers clear — trading resumed")

    async def _log_event(
        self,
        breaker_type: str,
        event_type: str,
        reason: str,
        context: dict[str, Any],
        reset_by: str | None = None,
    ) -> None:
        """Insert a row into circuit_breaker_events. Never raises.

        Args:
            breaker_type: "velocity" | "loss" | "accuracy" | "latency"
            event_type: "tripped" | "reset" | "auto_reset"
            reason: Human-readable description.
            context: JSONB payload (state snapshot).
            reset_by: "cli" | "telegram" | "auto" | None
        """
        try:
            await self._supabase.execute(
                _INSERT_CB_EVENT,
                self._session_id,
                breaker_type,
                event_type,
                reason,
                json.dumps(context),
                reset_by,
            )
        except SupabaseUnavailableError as exc:
            logger.error(
                "Failed to log circuit breaker event",
                extra={"breaker_type": breaker_type, "event_type": event_type, "error": str(exc)},
            )
