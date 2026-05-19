"""Reconnection logic — keeps WebSocket and HTTP polling feeds alive.

Two independent monitors handle Binance (WebSocket) and Polymarket (HTTP poll).
A disconnect on one feed never affects the other. Reconnection uses exponential
backoff capped at 60 s. Post-reconnect data validation ensures we never resume
trading on stale prices.

State lives in Redis. All events are persisted to Supabase. Critical failures
alert via Telegram and trigger the circuit breaker callback.

Spec: docs/specs/reconnection.md
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from src.alerts.telegram import AlertLevel
from src.storage.redis_client import RedisUnavailableError
from src.storage.supabase_client import SupabaseUnavailableError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from src.alerts.telegram import TelegramAlerter
    from src.config.settings import Settings
    from src.storage.redis_client import RedisClient
    from src.storage.supabase_client import SupabaseClient

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Redis key templates  (feed:{name}:{field})
# ---------------------------------------------------------------------------
_KEY_LAST_MSG = "feed:{name}:last_message"
_KEY_STATUS = "feed:{name}:status"
_KEY_UPTIME_START = "feed:{name}:uptime_start"
_KEY_DISC_COUNT = "feed:{name}:disconnect_count"
_KEY_UPTIME_SECS = "feed:{name}:uptime_seconds"
_KEY_UPTIME_ALERT = "feed:{name}:uptime_alerted"

# Status values
_STATUS_CONNECTED = "CONNECTED"
_STATUS_DISCONNECTED = "DISCONNECTED"
_STATUS_RECONNECTING = "RECONNECTING"

_INSERT_CONN_EVENT = """
INSERT INTO connection_events
    (session_id, feed_name, event_type, attempt_number, downtime_seconds, error, context)
VALUES
    ($1, $2, $3, $4, $5, $6, $7::jsonb)
"""


# ---------------------------------------------------------------------------
# Public data classes
# ---------------------------------------------------------------------------


@dataclass
class FeedConfig:
    """Configuration for a single monitored feed.

    Args:
        name: Unique feed identifier (e.g. "binance_btc").
        heartbeat_timeout_s: Seconds without a message before feed is dead.
        reconnect_callback: Async callable that attempts to reconnect. Returns
            True on success, False on failure.
        validate_callback: Async callable that checks data freshness after
            reconnect. Returns True if data is within tolerance, False if stale.
        max_reconnect_attempts: How many backoff attempts before giving up.
    """

    name: str
    heartbeat_timeout_s: float
    reconnect_callback: Callable[[], Awaitable[bool]]
    validate_callback: Callable[[], Awaitable[bool]]
    max_reconnect_attempts: int = 10


@dataclass
class FeedStatus:
    """Current runtime status for a single feed."""

    name: str
    status: str  # "CONNECTED" | "DISCONNECTED" | "RECONNECTING"
    last_message_age_ms: float
    uptime_pct_today: float
    disconnect_count_today: int
    current_reconnect_attempt: int | None = None


# ---------------------------------------------------------------------------
# ReconnectionManager
# ---------------------------------------------------------------------------


class ReconnectionManager:
    """Monitors data feeds and reconnects on heartbeat failure.

    Each feed runs independently via separate asyncio tasks. Reconnection uses
    exponential backoff: wait = min(2**attempt, max_backoff_s) seconds, starting
    at 1 s for the first attempt.

    Usage:
        manager = ReconnectionManager(redis, supabase, telegram, settings, "sess-001")
        manager.register_feed(FeedConfig(
            name="binance_btc",
            heartbeat_timeout_s=5.0,
            reconnect_callback=client.reconnect,
            validate_callback=client.validate,
        ))
        await manager.start_monitoring()
        # In feed client on each message:
        await manager.report_message("binance_btc")
        # On shutdown:
        await manager.stop_monitoring()
    """

    def __init__(
        self,
        redis_client: RedisClient,
        supabase_client: SupabaseClient,
        telegram: TelegramAlerter,
        settings: Settings,
        session_id: str,
        on_circuit_breaker_trigger: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Initialise the manager (does not start monitoring yet).

        Args:
            redis_client: Connected RedisClient instance.
            supabase_client: Connected SupabaseClient instance.
            telegram: TelegramAlerter for critical alerts.
            settings: Application settings (controls RC_ params).
            session_id: Unique identifier for this bot run.
            on_circuit_breaker_trigger: Optional async callback invoked when a
                feed exhausts all reconnect attempts. Used to halt trading.
        """
        self._redis = redis_client
        self._supabase = supabase_client
        self._telegram = telegram
        self._settings = settings
        self._session_id = session_id
        self._on_circuit_breaker_trigger = on_circuit_breaker_trigger

        self._feeds: dict[str, FeedConfig] = {}
        self._reconnecting: set[str] = set()
        self._current_attempts: dict[str, int] = {}
        self._running: bool = False
        self._monitor_task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def register_feed(self, config: FeedConfig) -> None:
        """Register a feed for heartbeat monitoring.

        Args:
            config: Feed configuration including name, timeout, and callbacks.
        """
        self._feeds[config.name] = config
        logger.info(
            "Feed registered",
            extra={"feed": config.name, "timeout_s": config.heartbeat_timeout_s},
        )

    async def report_message(self, feed_name: str) -> None:
        """Called by feed clients on every received message.

        Updates the last_message timestamp in Redis. Marks the feed CONNECTED
        if it was previously in any other state.

        Args:
            feed_name: Name of the feed that received a message.
        """
        now_str = str(time.time())
        try:
            await self._redis.set(_KEY_LAST_MSG.format(name=feed_name), now_str)
            status = await self._redis.get(_KEY_STATUS.format(name=feed_name))
            if status != _STATUS_CONNECTED:
                await self._redis.set(_KEY_STATUS.format(name=feed_name), _STATUS_CONNECTED)
                uptime_start = await self._redis.get(_KEY_UPTIME_START.format(name=feed_name))
                if uptime_start is None:
                    await self._redis.set(_KEY_UPTIME_START.format(name=feed_name), now_str)
        except RedisUnavailableError:
            logger.warning("Redis unavailable in report_message", extra={"feed": feed_name})

    async def start_monitoring(self) -> None:
        """Start the heartbeat check loop as a background asyncio task.

        Clears stale heartbeat keys from any previous session so the monitor
        does not fire on startup based on old timestamps. Idempotent — calling
        when already running is a no-op.
        """
        if self._running:
            return
        for name in self._feeds:
            try:
                await self._redis.delete(_KEY_LAST_MSG.format(name=name))
                await self._redis.delete(_KEY_STATUS.format(name=name))
            except RedisUnavailableError:
                pass
        self._running = True
        self._monitor_task = asyncio.create_task(self._monitor_loop())
        logger.info(
            "Reconnection monitoring started",
            extra={"feeds": list(self._feeds.keys())},
        )

    async def stop_monitoring(self) -> None:
        """Stop monitoring. Safe to call during shutdown."""
        self._running = False
        if self._monitor_task is not None:
            self._monitor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._monitor_task
            self._monitor_task = None
        logger.info("Reconnection monitoring stopped")

    async def get_feed_status(self) -> dict[str, FeedStatus]:
        """Returns current status of all registered feeds for the dashboard.

        Returns:
            Dict mapping feed name → FeedStatus dataclass.
        """
        result: dict[str, FeedStatus] = {}
        now = time.time()
        for name in self._feeds:
            try:
                status = (
                    await self._redis.get(_KEY_STATUS.format(name=name)) or _STATUS_DISCONNECTED
                )
                last_msg_str = await self._redis.get(_KEY_LAST_MSG.format(name=name))
                age_ms = (now - float(last_msg_str)) * 1000 if last_msg_str else -1.0
                uptime_pct = await self._get_uptime_pct(name)
                disc_str = await self._redis.get(_KEY_DISC_COUNT.format(name=name))
                result[name] = FeedStatus(
                    name=name,
                    status=status,
                    last_message_age_ms=age_ms,
                    uptime_pct_today=uptime_pct,
                    disconnect_count_today=int(disc_str or 0),
                    current_reconnect_attempt=self._current_attempts.get(name),
                )
            except RedisUnavailableError:
                result[name] = FeedStatus(
                    name=name,
                    status="UNKNOWN",
                    last_message_age_ms=-1.0,
                    uptime_pct_today=0.0,
                    disconnect_count_today=0,
                )
        return result

    async def get_uptime_stats(self) -> dict[str, float]:
        """Returns today's uptime fraction per feed.

        Returns:
            Dict mapping feed name → float fraction (0.0–1.0).
        """
        return {name: await self._get_uptime_pct(name) for name in self._feeds}

    # ------------------------------------------------------------------
    # Internal — monitor loop
    # ------------------------------------------------------------------

    async def _monitor_loop(self) -> None:
        """Background loop: check heartbeats every RC_HEARTBEAT_CHECK_INTERVAL_S."""
        while self._running:
            try:
                await self._check_heartbeats()
            except Exception as exc:
                logger.error("Error in heartbeat check loop", extra={"error": str(exc)})
            await asyncio.sleep(self._settings.rc_heartbeat_check_interval_s)

    async def _check_heartbeats(self) -> None:
        """Check all registered feeds. Trigger reconnection for any dead feed.

        A feed is considered dead when:
          - It has reported at least one message (last_message key exists), AND
          - The message is older than heartbeat_timeout_s.

        Feeds already in the process of reconnecting are skipped.
        """
        now = time.time()
        for name, config in self._feeds.items():
            if name in self._reconnecting:
                continue
            try:
                last_msg_str = await self._redis.get(_KEY_LAST_MSG.format(name=name))
                if last_msg_str is None:
                    # Registered but never reported — not yet active
                    continue

                age_s = now - float(last_msg_str)
                if age_s > config.heartbeat_timeout_s:
                    current_status = await self._redis.get(_KEY_STATUS.format(name=name))
                    if current_status != _STATUS_RECONNECTING:
                        logger.warning(
                            "HEARTBEAT_MISS: %s no message for %.1fs",
                            name,
                            age_s,
                            extra={"feed": name, "age_s": age_s},
                        )
                        await self._redis.set(_KEY_STATUS.format(name=name), _STATUS_DISCONNECTED)
                        await self._log_event(
                            name, "disconnected", error=f"No message for {age_s:.1f}s"
                        )
                        self._reconnecting.add(name)
                        asyncio.create_task(self._run_reconnect(name, now - age_s))
                else:
                    # Feed is healthy
                    await self._redis.set(_KEY_STATUS.format(name=name), _STATUS_CONNECTED)
                    await self._track_uptime(name)

            except RedisUnavailableError:
                logger.warning("Redis unavailable checking heartbeat", extra={"feed": name})

    # ------------------------------------------------------------------
    # Internal — reconnection
    # ------------------------------------------------------------------

    async def _run_reconnect(self, feed_name: str, disconnect_epoch: float) -> None:
        """Wrapper task: runs reconnection and cleans up _reconnecting on exit."""
        try:
            success = await self._reconnect_feed(feed_name, disconnect_epoch)
            if not success:
                await self._redis.set(_KEY_STATUS.format(name=feed_name), _STATUS_DISCONNECTED)
        except Exception as exc:
            logger.error(
                "Unhandled error in reconnect task",
                extra={"feed": feed_name, "error": str(exc)},
            )
        finally:
            self._reconnecting.discard(feed_name)
            self._current_attempts.pop(feed_name, None)

    async def _reconnect_feed(self, feed_name: str, disconnect_epoch: float) -> bool:
        """Exponential backoff reconnection for a single feed, retrying indefinitely.

        Runs until validation succeeds or monitoring is stopped. After
        max_reconnect_attempts consecutive failures, fires a CRITICAL alert and
        triggers the circuit breaker — then keeps retrying at max_backoff_s
        intervals. The alert fires only once per disconnect event.

        Args:
            feed_name: Name of the feed to reconnect.
            disconnect_epoch: Unix timestamp when the feed was detected as dead.

        Returns:
            True if reconnected and validated successfully.
            False if monitoring was stopped before a successful reconnect.
        """
        config = self._feeds[feed_name]
        max_attempts = config.max_reconnect_attempts
        attempt = 0
        _alert_sent = False

        while self._running:
            wait_s = float(min(2**attempt, self._settings.rc_max_backoff_s))
            self._current_attempts[feed_name] = attempt + 1
            label = f"{attempt + 1}/{max_attempts}" if attempt < max_attempts else f"{attempt + 1}"

            logger.info(
                "RECONNECT: %s attempt %s, waiting %.0fs",
                feed_name,
                label,
                wait_s,
                extra={"feed": feed_name, "attempt": attempt + 1, "wait_s": wait_s},
            )
            await self._redis.set(_KEY_STATUS.format(name=feed_name), _STATUS_RECONNECTING)
            await self._log_event(feed_name, "reconnecting", attempt_number=attempt + 1)

            await asyncio.sleep(wait_s)

            try:
                reconnected = await config.reconnect_callback()
                if not reconnected:
                    raise RuntimeError("reconnect_callback returned False")

                # Post-reconnect validation
                is_valid = await self._validate_feed(feed_name)
                if not is_valid:
                    logger.warning(
                        "RECONNECT_INVALID: %s data stale after reconnect — retrying",
                        feed_name,
                        extra={"feed": feed_name, "attempt": attempt + 1},
                    )
                    await self._log_event(
                        feed_name,
                        "failed",
                        attempt_number=attempt + 1,
                        error="data validation failed — stale data",
                    )
                    attempt += 1
                    if attempt >= max_attempts and not _alert_sent:
                        _alert_sent = True
                        await self._send_exhaustion_alert(feed_name, disconnect_epoch, attempt)
                    continue

                # ── Success ──
                now_str = str(time.time())
                await self._redis.set(_KEY_STATUS.format(name=feed_name), _STATUS_CONNECTED)
                await self._redis.set(_KEY_LAST_MSG.format(name=feed_name), now_str)
                await self._redis.set(_KEY_UPTIME_START.format(name=feed_name), now_str)

                downtime_s = time.time() - disconnect_epoch
                logger.info(
                    "RECONNECTED: %s after %d attempt(s) (%.1fs downtime)",
                    feed_name,
                    attempt + 1,
                    downtime_s,
                    extra={
                        "feed": feed_name,
                        "attempts": attempt + 1,
                        "downtime_s": downtime_s,
                    },
                )
                await self._log_event(
                    feed_name,
                    "reconnected",
                    attempt_number=attempt + 1,
                    downtime_seconds=downtime_s,
                )
                if downtime_s >= self._settings.rc_min_alert_downtime_s:
                    await self._telegram.send(
                        f"{feed_name} reconnected after {downtime_s:.0f}s downtime",
                        AlertLevel.INFO,
                    )
                return True

            except Exception as exc:
                logger.warning(
                    "RECONNECT_FAILED: %s attempt %s: %s",
                    feed_name,
                    label,
                    exc,
                    extra={
                        "feed": feed_name,
                        "attempt": attempt + 1,
                        "error": str(exc),
                    },
                )
                await self._log_event(
                    feed_name,
                    "failed",
                    attempt_number=attempt + 1,
                    error=str(exc),
                )
                attempt += 1
                if attempt >= max_attempts and not _alert_sent:
                    _alert_sent = True
                    await self._send_exhaustion_alert(feed_name, disconnect_epoch, attempt)

        return False

    async def _send_exhaustion_alert(
        self, feed_name: str, disconnect_epoch: float, attempt: int
    ) -> None:
        """Send CRITICAL alert and trigger circuit breaker after exhausting attempts.

        Called once per disconnect event. Retrying continues after this.

        Args:
            feed_name: Name of the feed.
            disconnect_epoch: When the disconnect was first detected.
            attempt: Total attempts made so far.
        """
        downtime_s = time.time() - disconnect_epoch
        logger.error(
            "RECONNECT_EXHAUSTED: %s after %d attempts (%.1fs) — retrying at max backoff",
            feed_name,
            attempt,
            downtime_s,
            extra={"feed": feed_name, "attempts": attempt, "downtime_s": downtime_s},
        )
        with contextlib.suppress(RedisUnavailableError):
            await self._redis.incr_with_ttl(_KEY_DISC_COUNT.format(name=feed_name), 86400)
        await self._telegram.send(
            f"CRITICAL: {feed_name} unreachable after {attempt} attempts "
            f"({downtime_s:.0f}s downtime). Retrying every "
            f"{self._settings.rc_max_backoff_s:.0f}s.",
            AlertLevel.CRITICAL,
        )
        if self._on_circuit_breaker_trigger is not None:
            await self._on_circuit_breaker_trigger()

    async def _validate_feed(self, feed_name: str) -> bool:
        """Post-reconnect data freshness check.

        Delegates to the feed's validate_callback. Any exception is treated
        as a validation failure to prevent trading on uncertain data.

        Args:
            feed_name: Name of the feed to validate.

        Returns:
            True if data is within the freshness tolerance, False otherwise.
        """
        config = self._feeds[feed_name]
        try:
            is_fresh = await config.validate_callback()
            if is_fresh:
                logger.info(
                    "VALIDATED: %s data is fresh, resuming", feed_name, extra={"feed": feed_name}
                )
            else:
                logger.warning(
                    "VALIDATION_FAILED: %s data stale", feed_name, extra={"feed": feed_name}
                )
            return is_fresh
        except Exception as exc:
            logger.warning(
                "VALIDATION_ERROR: %s raised %s", feed_name, exc, extra={"feed": feed_name}
            )
            return False

    # ------------------------------------------------------------------
    # Internal — uptime tracking
    # ------------------------------------------------------------------

    async def _track_uptime(self, feed_name: str) -> None:
        """Increment uptime counter and alert once if below threshold.

        Called every heartbeat check interval for CONNECTED feeds.

        Args:
            feed_name: Name of the CONNECTED feed.
        """
        try:
            await self._redis.incr_with_ttl(_KEY_UPTIME_SECS.format(name=feed_name), 86400)

            uptime_pct = await self._get_uptime_pct(feed_name)
            if uptime_pct < self._settings.rc_uptime_alert_threshold:
                alerted = await self._redis.get(_KEY_UPTIME_ALERT.format(name=feed_name))
                if alerted is None:
                    now = datetime.now(UTC)
                    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
                    secs_since_midnight = (now - midnight).total_seconds()
                    secs_to_midnight = max(int(86400 - secs_since_midnight), 1)
                    await self._redis.set(
                        _KEY_UPTIME_ALERT.format(name=feed_name),
                        "1",
                        ttl_seconds=secs_to_midnight,
                    )
                    await self._telegram.send(
                        f"UPTIME WARNING: {feed_name} at {uptime_pct:.1%} today "
                        f"(target {self._settings.rc_uptime_alert_threshold:.0%})",
                        AlertLevel.WARNING,
                    )
        except RedisUnavailableError:
            logger.warning("Redis unavailable in _track_uptime", extra={"feed": feed_name})

    async def _get_uptime_pct(self, feed_name: str) -> float:
        """Compute today's uptime fraction for a feed.

        Args:
            feed_name: Name of the feed.

        Returns:
            Float fraction 0.0–1.0; returns 1.0 if no data yet (no false alerts
            at startup).
        """
        try:
            uptime_str = await self._redis.get(_KEY_UPTIME_SECS.format(name=feed_name))
            uptime_secs = int(uptime_str or 0)
            now = datetime.now(UTC)
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            secs_since_midnight = (now - midnight).total_seconds()
            if secs_since_midnight <= 0:
                return 1.0
            return min(uptime_secs / secs_since_midnight, 1.0)
        except RedisUnavailableError:
            return 0.0

    # ------------------------------------------------------------------
    # Internal — Supabase event logging
    # ------------------------------------------------------------------

    async def _log_event(
        self,
        feed_name: str,
        event_type: str,
        attempt_number: int | None = None,
        downtime_seconds: float | None = None,
        error: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        """Log a connection event to Supabase.

        Failures are silently swallowed — logging must not block reconnection.

        Args:
            feed_name: Name of the affected feed.
            event_type: 'disconnected' | 'reconnecting' | 'reconnected' | 'failed'
            attempt_number: Which attempt number this event belongs to.
            downtime_seconds: Total downtime in seconds (reconnected events).
            error: Error description (failed/disconnected events).
            context: Extra JSON context dict.
        """
        try:
            await self._supabase.execute(
                _INSERT_CONN_EVENT,
                self._session_id,
                feed_name,
                event_type,
                attempt_number,
                downtime_seconds,
                error,
                json.dumps(context or {}),
            )
        except SupabaseUnavailableError:
            logger.warning(
                "Supabase unavailable — connection event not persisted",
                extra={"feed": feed_name, "event_type": event_type},
            )
