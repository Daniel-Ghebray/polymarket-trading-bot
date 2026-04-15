"""Rate limiting for all exchange API endpoints.

Prevents the bot from exceeding API request limits on any exchange.
Each exchange+endpoint pair gets its own independent Redis counter.

Redis keys managed here:
  rate:{exchange}:{endpoint}         — current request count (TTL = window)
  rate:hits:{exchange}               — hourly rate-limit hit counter (TTL 3600s)
  rate:hits:{exchange}:alerted       — flag to suppress duplicate hourly alerts
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from unittest.mock import AsyncMock

    from src.config.settings import Settings
    from src.storage.redis_client import RedisClient

logger = logging.getLogger(__name__)

_TTL_ONE_HOUR = 3600  # seconds


@dataclass
class RateLimitConfig:
    """Rate limit configuration for a single exchange+endpoint pair.

    Attributes:
        exchange: Exchange name, e.g. "binance" or "polymarket".
        endpoint_type: Endpoint category, e.g. "orders" or "market_data".
        max_requests: Maximum allowed requests per window.
        window_seconds: Window duration in seconds (1 for per-second, 60 for per-minute).
        max_wait_seconds: Max time to wait when rate limited before rejecting.
    """

    exchange: str
    endpoint_type: str
    max_requests: int
    window_seconds: int
    max_wait_seconds: float = 2.0


@dataclass
class AcquireResult:
    """Result of a rate limit acquisition attempt.

    Attributes:
        allowed: Whether the request is allowed to proceed.
        waited_ms: Milliseconds waited for a slot (0 if no wait).
        reason: Reason for rejection when allowed=False.
        headroom: Remaining requests in the current window.
    """

    allowed: bool
    waited_ms: float = 0.0
    reason: str | None = None
    headroom: int = 0


@dataclass
class BackoffResult:
    """Result of a 429 backoff calculation.

    Attributes:
        should_retry: Whether the caller should retry the request.
        wait_seconds: Seconds waited before returning.
        attempt: Which attempt number this was (1-based).
        trigger_circuit_breaker: Whether the circuit breaker should be tripped.
    """

    should_retry: bool
    wait_seconds: float = 0.0
    attempt: int = 0
    trigger_circuit_breaker: bool = False


class RateLimiter:
    """Per-exchange, per-endpoint rate limiter backed by Redis counters.

    Registers all known API limits from settings on construction. Additional
    limits can be registered at runtime via ``register_limit()``.

    Args:
        redis_client: Async Redis client for counter storage.
        telegram: Telegram alerter for critical rate-limit notifications.
        settings: Application settings containing all RL_ parameters.
    """

    def __init__(
        self,
        redis_client: RedisClient,
        telegram: AsyncMock,
        settings: Settings,
    ) -> None:
        self._redis = redis_client
        self._telegram = telegram
        self._settings = settings
        self._configs: dict[str, RateLimitConfig] = {}
        # Per-key consecutive 429 counter; resets to 0 on success
        self._429_attempts: dict[str, int] = {}
        # Shadow counters: track approximate count locally to skip Redis GET below 80% of limit
        self._shadow_counts: dict[str, int] = {}
        self._shadow_window_start: dict[str, float] = {}
        self._register_defaults()

    def _register_defaults(self) -> None:
        """Register all four known endpoint limits from settings."""
        s = self._settings
        defaults = [
            RateLimitConfig(
                exchange="binance",
                endpoint_type="market_data",
                max_requests=s.rl_binance_market_data_limit,
                window_seconds=s.rl_binance_market_data_window,
                max_wait_seconds=s.rl_max_wait_seconds,
            ),
            RateLimitConfig(
                exchange="binance",
                endpoint_type="orders",
                max_requests=s.rl_binance_orders_limit,
                window_seconds=s.rl_binance_orders_window,
                max_wait_seconds=s.rl_max_wait_seconds,
            ),
            RateLimitConfig(
                exchange="polymarket",
                endpoint_type="orders",
                max_requests=s.rl_polymarket_orders_limit,
                window_seconds=s.rl_polymarket_orders_window,
                max_wait_seconds=s.rl_max_wait_seconds,
            ),
            RateLimitConfig(
                exchange="polymarket",
                endpoint_type="market_data",
                max_requests=s.rl_polymarket_market_data_limit,
                window_seconds=s.rl_polymarket_market_data_window,
                max_wait_seconds=s.rl_max_wait_seconds,
            ),
        ]
        for cfg in defaults:
            self.register_limit(cfg)

    def register_limit(self, config: RateLimitConfig) -> None:
        """Register (or override) the rate limit for an exchange+endpoint pair.

        Args:
            config: The rate limit configuration to register.
        """
        key = f"{config.exchange}:{config.endpoint_type}"
        self._configs[key] = config

    # ------------------------------------------------------------------
    # Core acquire
    # ------------------------------------------------------------------

    async def acquire(self, exchange: str, endpoint_type: str) -> AcquireResult:
        """Check whether a request is allowed. Waits briefly if near the limit.

        Returns immediately with allowed=True if under the limit.
        Waits up to max_wait_seconds if at the limit with a short TTL remaining.
        Returns allowed=False if the wait would exceed max_wait_seconds.

        Unknown exchange+endpoint pairs are always allowed (no config = no limit).

        Args:
            exchange: Exchange name, e.g. "binance".
            endpoint_type: Endpoint category, e.g. "orders".

        Returns:
            AcquireResult describing whether the request is allowed and why.
        """
        config_key = f"{exchange}:{endpoint_type}"
        config = self._configs.get(config_key)
        if config is None:
            return AcquireResult(allowed=True, headroom=0)

        redis_key = f"rate:{exchange}:{endpoint_type}"
        now = time.time()

        # Reset shadow counter when the local window has expired
        if now - self._shadow_window_start.get(redis_key, 0.0) >= config.window_seconds:
            self._shadow_counts[redis_key] = 0
            self._shadow_window_start[redis_key] = now

        shadow = self._shadow_counts.get(redis_key, 0)
        threshold = int(config.max_requests * 0.8)

        if shadow < threshold:
            # Well under limit — skip GET, just increment and trust the return value
            new_count = await self._redis.incr_with_ttl(redis_key, config.window_seconds)
            self._shadow_counts[redis_key] = new_count
            headroom = max(0, config.max_requests - new_count)
            return AcquireResult(allowed=True, waited_ms=0.0, headroom=headroom)

        # At or above 80% of limit — GET for accurate count before deciding
        raw = await self._redis.get(redis_key)
        count = int(raw) if raw is not None else 0
        self._shadow_counts[redis_key] = count  # Sync shadow with Redis reality

        if count >= config.max_requests:
            ttl = await self._redis.ttl(redis_key)
            wait_secs = ttl if ttl > 0 else 0

            logger.warning(
                "RATE_LIMITED: %s:%s at %d/%d (TTL %ds)",
                exchange,
                endpoint_type,
                count,
                config.max_requests,
                wait_secs,
            )
            await self._track_hit(exchange)

            if 0 < wait_secs <= config.max_wait_seconds:
                # Short wait — sleep until window resets then start fresh
                await asyncio.sleep(wait_secs)
                # Key has expired (or will shortly); delete defensively then incr
                await self._redis.delete(redis_key)
                new_count = await self._redis.incr_with_ttl(redis_key, config.window_seconds)
                # Reset shadow to reflect the new window
                self._shadow_counts[redis_key] = new_count
                self._shadow_window_start[redis_key] = time.time()
                headroom = max(0, config.max_requests - new_count)
                return AcquireResult(
                    allowed=True,
                    waited_ms=wait_secs * 1000,
                    headroom=headroom,
                )

            # TTL too long — reject immediately
            return AcquireResult(
                allowed=False,
                reason="rate_limited",
                headroom=0,
            )

        # Under limit (but within 80–100% zone) — increment counter and proceed
        new_count = await self._redis.incr_with_ttl(redis_key, config.window_seconds)
        self._shadow_counts[redis_key] = new_count
        headroom = max(0, config.max_requests - new_count)
        return AcquireResult(allowed=True, waited_ms=0.0, headroom=headroom)

    # ------------------------------------------------------------------
    # 429 exponential backoff
    # ------------------------------------------------------------------

    async def record_429(self, exchange: str, endpoint_type: str) -> BackoffResult:
        """Handle an HTTP 429 response with exponential backoff.

        Tracks consecutive 429s per exchange+endpoint. Sleeps for the
        backoff duration before returning. On reaching rl_max_429_retries,
        triggers the circuit breaker instead of retrying.

        Backoff schedule: 2^(attempt-1) seconds → 1, 2, 4, 8, 16 …

        Args:
            exchange: Exchange that returned 429.
            endpoint_type: Endpoint that returned 429.

        Returns:
            BackoffResult indicating whether to retry and whether to trip CB.
        """
        attempt_key = f"{exchange}:{endpoint_type}"
        attempt = self._429_attempts.get(attempt_key, 0) + 1
        self._429_attempts[attempt_key] = attempt

        max_retries = self._settings.rl_max_429_retries
        await self._track_hit(exchange)

        if attempt >= max_retries:
            await self._telegram.send(
                f"RATE LIMIT CRITICAL: {max_retries} consecutive 429s from {exchange}"
            )
            logger.error(
                "429 from %s: %d consecutive failures — triggering circuit breaker",
                exchange,
                attempt,
            )
            self._429_attempts[attempt_key] = 0
            return BackoffResult(
                should_retry=False,
                wait_seconds=0.0,
                attempt=attempt,
                trigger_circuit_breaker=True,
            )

        wait_seconds = float(2 ** (attempt - 1))  # 1, 2, 4, 8, …
        logger.warning(
            "429 from %s:%s: retry %d/%d, waiting %.0fs",
            exchange,
            endpoint_type,
            attempt,
            max_retries - 1,
            wait_seconds,
        )
        await asyncio.sleep(wait_seconds)
        return BackoffResult(
            should_retry=True,
            wait_seconds=wait_seconds,
            attempt=attempt,
            trigger_circuit_breaker=False,
        )

    def reset_429_counter(self, exchange: str, endpoint_type: str) -> None:
        """Reset the consecutive-429 counter after a successful request.

        Args:
            exchange: Exchange name.
            endpoint_type: Endpoint type.
        """
        attempt_key = f"{exchange}:{endpoint_type}"
        self._429_attempts.pop(attempt_key, None)

    # ------------------------------------------------------------------
    # Headroom and stats
    # ------------------------------------------------------------------

    async def get_headroom(self, exchange: str, endpoint_type: str) -> int:
        """Return how many requests remain in the current window.

        Args:
            exchange: Exchange name.
            endpoint_type: Endpoint category.

        Returns:
            Remaining requests; max_requests if window is fresh; 0 if at cap.
        """
        config_key = f"{exchange}:{endpoint_type}"
        config = self._configs.get(config_key)
        if config is None:
            return 0

        redis_key = f"rate:{exchange}:{endpoint_type}"
        raw = await self._redis.get(redis_key)
        count = int(raw) if raw is not None else 0
        return max(0, config.max_requests - count)

    async def get_stats(self) -> dict[str, Any]:
        """Return rate limit stats for dashboard and logging.

        Returns:
            Dict with 'endpoints' (per-endpoint counts/headroom) and
            'hourly_hits' (hit counter per exchange).
        """
        stats: dict[str, Any] = {"endpoints": {}, "hourly_hits": {}}

        for config_key, config in self._configs.items():
            redis_key = f"rate:{config.exchange}:{config.endpoint_type}"
            raw = await self._redis.get(redis_key)
            count = int(raw) if raw is not None else 0
            headroom = max(0, config.max_requests - count)
            stats["endpoints"][config_key] = {
                "count": count,
                "limit": config.max_requests,
                "headroom": headroom,
                "window_seconds": config.window_seconds,
            }

        seen_exchanges = {cfg.exchange for cfg in self._configs.values()}
        for exchange in sorted(seen_exchanges):
            raw = await self._redis.get(f"rate:hits:{exchange}")
            stats["hourly_hits"][exchange] = int(raw) if raw is not None else 0

        return stats

    # ------------------------------------------------------------------
    # Private: hourly hit tracking
    # ------------------------------------------------------------------

    async def _track_hit(self, exchange: str) -> None:
        """Increment the hourly hit counter and send a Telegram alert if needed.

        Fires at most one alert per hour per exchange (alerted flag with TTL 3600s).

        Args:
            exchange: Exchange that hit a rate limit.
        """
        hit_key = f"rate:hits:{exchange}"
        alerted_key = f"rate:hits:{exchange}:alerted"

        count = await self._redis.incr_with_ttl(hit_key, _TTL_ONE_HOUR)
        threshold = self._settings.rl_hourly_hit_alert_threshold

        if count > threshold:
            alerted = await self._redis.get(alerted_key)
            if alerted is None:
                await self._telegram.send(
                    f"RATE LIMIT WARNING: {count} hits on {exchange} in last hour"
                )
                await self._redis.set(alerted_key, "1", ttl_seconds=_TTL_ONE_HOUR)
                logger.warning("Rate limit warning sent: exchange=%s hits=%d", exchange, count)
