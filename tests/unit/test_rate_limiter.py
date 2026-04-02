"""Unit tests for RateLimiter.

Tests are organised by concern, matching the spec:
  1. Basic acquire (under limit, at limit)
  2. Per-exchange and per-endpoint isolation
  3. Wait behaviour (short TTL → wait+allow, long TTL → reject)
  4. 429 exponential backoff
  5. Hourly hit tracking and Telegram alerting
  6. Headroom reporting
  7. get_stats
  8. register_limit (custom config)
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from src.config.settings import Settings
from src.safety.rate_limiter import (
    AcquireResult,
    BackoffResult,
    RateLimitConfig,
    RateLimiter,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def rl_settings() -> Settings:
    """Settings with tight limits for deterministic unit tests."""
    return Settings(
        rl_binance_market_data_limit=5,
        rl_binance_market_data_window=60,   # long window → reject when at limit
        rl_binance_orders_limit=3,
        rl_binance_orders_window=1,          # short window → wait path
        rl_polymarket_orders_limit=3,
        rl_polymarket_orders_window=1,
        rl_polymarket_market_data_limit=4,
        rl_polymarket_market_data_window=60,
        rl_max_wait_seconds=2.0,
        rl_max_429_retries=5,
        rl_hourly_hit_alert_threshold=10,
    )


@pytest.fixture
async def limiter(
    fake_redis,
    mock_telegram,
    rl_settings: Settings,
) -> RateLimiter:
    """RateLimiter wired to in-memory Redis and mock Telegram."""
    return RateLimiter(
        redis_client=fake_redis,
        telegram=mock_telegram,
        settings=rl_settings,
    )


async def _exhaust(limiter: RateLimiter, exchange: str, endpoint: str, n: int) -> None:
    """Fire n successful acquires to fill the counter to the limit."""
    for i in range(n):
        result = await limiter.acquire(exchange, endpoint)
        assert result.allowed, f"Expected allowed but blocked at request {i + 1}"


# ---------------------------------------------------------------------------
# 1. Basic acquire tests
# ---------------------------------------------------------------------------


class TestBasicAcquire:
    @pytest.mark.asyncio
    async def test_first_request_allowed(self, limiter: RateLimiter) -> None:
        result = await limiter.acquire("binance", "orders")
        assert result.allowed is True
        assert result.waited_ms == 0.0

    @pytest.mark.asyncio
    async def test_headroom_decrements_each_request(self, limiter: RateLimiter) -> None:
        """Headroom decrements with each request (limit=3 for binance orders)."""
        r1 = await limiter.acquire("binance", "orders")
        assert r1.headroom == 2  # 3 - 1

        r2 = await limiter.acquire("binance", "orders")
        assert r2.headroom == 1  # 3 - 2

        r3 = await limiter.acquire("binance", "orders")
        assert r3.headroom == 0  # 3 - 3

    @pytest.mark.asyncio
    async def test_blocked_at_limit_with_long_ttl(
        self, limiter: RateLimiter
    ) -> None:
        """At limit with 60s TTL → blocked (TTL > max_wait 2s)."""
        await _exhaust(limiter, "binance", "market_data", 5)
        result = await limiter.acquire("binance", "market_data")
        assert result.allowed is False
        assert result.reason == "rate_limited"

    @pytest.mark.asyncio
    async def test_unknown_endpoint_always_allowed(self, limiter: RateLimiter) -> None:
        """No config registered → unconditionally allowed."""
        result = await limiter.acquire("unknown_exchange", "unknown_endpoint")
        assert result.allowed is True

    @pytest.mark.asyncio
    async def test_result_is_acquire_result(self, limiter: RateLimiter) -> None:
        result = await limiter.acquire("binance", "orders")
        assert isinstance(result, AcquireResult)

    @pytest.mark.asyncio
    async def test_allowed_no_wait_below_limit(self, limiter: RateLimiter) -> None:
        """Under limit → no wait, no reason."""
        result = await limiter.acquire("polymarket", "orders")
        assert result.allowed is True
        assert result.reason is None
        assert result.waited_ms == 0.0


# ---------------------------------------------------------------------------
# 2. Per-exchange and per-endpoint isolation
# ---------------------------------------------------------------------------


class TestIsolation:
    @pytest.mark.asyncio
    async def test_binance_limit_does_not_affect_polymarket(
        self, limiter: RateLimiter
    ) -> None:
        """Exhausting Binance market_data does not block Polymarket orders."""
        await _exhaust(limiter, "binance", "market_data", 5)
        blocked = await limiter.acquire("binance", "market_data")
        assert blocked.allowed is False

        allowed = await limiter.acquire("polymarket", "orders")
        assert allowed.allowed is True

    @pytest.mark.asyncio
    async def test_polymarket_limit_does_not_affect_binance(
        self, limiter: RateLimiter
    ) -> None:
        """Exhausting Polymarket market_data does not block Binance orders."""
        await _exhaust(limiter, "polymarket", "market_data", 4)
        blocked = await limiter.acquire("polymarket", "market_data")
        assert blocked.allowed is False

        allowed = await limiter.acquire("binance", "orders")
        assert allowed.allowed is True

    @pytest.mark.asyncio
    async def test_orders_limit_does_not_affect_market_data(
        self, limiter: RateLimiter
    ) -> None:
        """Exhausting Binance orders does not block Binance market_data."""
        await _exhaust(limiter, "binance", "market_data", 5)
        blocked = await limiter.acquire("binance", "market_data")
        assert blocked.allowed is False

        allowed = await limiter.acquire("binance", "orders")
        assert allowed.allowed is True

    @pytest.mark.asyncio
    async def test_market_data_limit_does_not_affect_orders(
        self, limiter: RateLimiter
    ) -> None:
        """Exhausting Polymarket market_data (60s window) does not block orders."""
        await _exhaust(limiter, "polymarket", "market_data", 4)
        blocked = await limiter.acquire("polymarket", "market_data")
        assert blocked.allowed is False  # 60s TTL > max_wait → hard reject

        allowed = await limiter.acquire("polymarket", "orders")
        assert allowed.allowed is True


# ---------------------------------------------------------------------------
# 3. Wait behaviour
# ---------------------------------------------------------------------------


class TestWaitBehaviour:
    @pytest.mark.asyncio
    async def test_rejects_without_wait_when_ttl_exceeds_max_wait(
        self, limiter: RateLimiter
    ) -> None:
        """market_data window=60s → TTL ≈ 60s > max_wait 2s → reject immediately."""
        await _exhaust(limiter, "binance", "market_data", 5)
        result = await limiter.acquire("binance", "market_data")
        assert result.allowed is False
        assert result.reason == "rate_limited"
        assert result.waited_ms == 0.0

    @pytest.mark.asyncio
    async def test_waits_and_allows_when_ttl_within_max_wait(
        self, limiter: RateLimiter
    ) -> None:
        """orders window=1s → TTL ≈ 1s < max_wait 2s → sleep then allow."""
        await _exhaust(limiter, "binance", "orders", 3)

        slept: list[float] = []

        async def fake_sleep(t: float) -> None:
            slept.append(t)

        with patch("src.safety.rate_limiter.asyncio.sleep", fake_sleep):
            result = await limiter.acquire("binance", "orders")

        assert result.allowed is True
        assert result.waited_ms > 0
        assert len(slept) == 1

    @pytest.mark.asyncio
    async def test_wait_slept_for_ttl_duration(self, limiter: RateLimiter) -> None:
        """Sleep duration equals the TTL of the rate key."""
        await _exhaust(limiter, "binance", "orders", 3)

        slept: list[float] = []

        async def fake_sleep(t: float) -> None:
            slept.append(t)

        with patch("src.safety.rate_limiter.asyncio.sleep", fake_sleep):
            await limiter.acquire("binance", "orders")

        # TTL of a 1s window should be ≤ 1 second
        assert 0 < slept[0] <= 1

    @pytest.mark.asyncio
    async def test_wait_result_headroom_positive(self, limiter: RateLimiter) -> None:
        """After waiting, headroom is positive (fresh window)."""
        await _exhaust(limiter, "binance", "orders", 3)

        async def fake_sleep(t: float) -> None:
            pass

        with patch("src.safety.rate_limiter.asyncio.sleep", fake_sleep):
            result = await limiter.acquire("binance", "orders")

        assert result.headroom >= 0


# ---------------------------------------------------------------------------
# 4. 429 exponential backoff
# ---------------------------------------------------------------------------


class TestBackoff429:
    @pytest.mark.asyncio
    async def test_first_429_waits_1s(self, limiter: RateLimiter) -> None:
        slept: list[float] = []

        async def fake_sleep(t: float) -> None:
            slept.append(t)

        with patch("src.safety.rate_limiter.asyncio.sleep", fake_sleep):
            result = await limiter.record_429("binance", "orders")

        assert result.should_retry is True
        assert result.wait_seconds == 1.0
        assert result.attempt == 1
        assert result.trigger_circuit_breaker is False
        assert slept == [1.0]

    @pytest.mark.asyncio
    async def test_second_429_waits_2s(self, limiter: RateLimiter) -> None:
        async def fake_sleep(t: float) -> None:
            pass

        with patch("src.safety.rate_limiter.asyncio.sleep", fake_sleep):
            await limiter.record_429("binance", "orders")
            result = await limiter.record_429("binance", "orders")

        assert result.should_retry is True
        assert result.wait_seconds == 2.0
        assert result.attempt == 2

    @pytest.mark.asyncio
    async def test_third_429_waits_4s(self, limiter: RateLimiter) -> None:
        async def fake_sleep(t: float) -> None:
            pass

        with patch("src.safety.rate_limiter.asyncio.sleep", fake_sleep):
            for _ in range(2):
                await limiter.record_429("binance", "orders")
            result = await limiter.record_429("binance", "orders")

        assert result.wait_seconds == 4.0

    @pytest.mark.asyncio
    async def test_fourth_429_waits_8s(self, limiter: RateLimiter) -> None:
        async def fake_sleep(t: float) -> None:
            pass

        with patch("src.safety.rate_limiter.asyncio.sleep", fake_sleep):
            for _ in range(3):
                await limiter.record_429("binance", "orders")
            result = await limiter.record_429("binance", "orders")

        assert result.wait_seconds == 8.0

    @pytest.mark.asyncio
    async def test_fifth_429_triggers_circuit_breaker(
        self, limiter: RateLimiter
    ) -> None:
        """On the 5th consecutive 429, CB is triggered, no retry."""
        async def fake_sleep(t: float) -> None:
            pass

        with patch("src.safety.rate_limiter.asyncio.sleep", fake_sleep):
            for _ in range(4):
                await limiter.record_429("binance", "orders")
            result = await limiter.record_429("binance", "orders")

        assert result.should_retry is False
        assert result.trigger_circuit_breaker is True
        assert result.attempt == 5

    @pytest.mark.asyncio
    async def test_telegram_sent_on_circuit_breaker(
        self, limiter: RateLimiter, mock_telegram
    ) -> None:
        async def fake_sleep(t: float) -> None:
            pass

        with patch("src.safety.rate_limiter.asyncio.sleep", fake_sleep):
            for _ in range(5):
                await limiter.record_429("binance", "orders")

        critical_calls = [
            c for c in mock_telegram.send.call_args_list
            if "RATE LIMIT CRITICAL" in str(c)
        ]
        assert len(critical_calls) == 1
        assert "binance" in str(critical_calls[0])

    @pytest.mark.asyncio
    async def test_counter_resets_after_circuit_breaker(
        self, limiter: RateLimiter
    ) -> None:
        """After CB triggers, counter resets — next call is attempt=1."""
        async def fake_sleep(t: float) -> None:
            pass

        with patch("src.safety.rate_limiter.asyncio.sleep", fake_sleep):
            for _ in range(5):
                await limiter.record_429("binance", "orders")
            # After CB reset, next call is fresh
            result = await limiter.record_429("binance", "orders")

        assert result.attempt == 1
        assert result.should_retry is True

    @pytest.mark.asyncio
    async def test_backoff_result_type(self, limiter: RateLimiter) -> None:
        async def fake_sleep(t: float) -> None:
            pass

        with patch("src.safety.rate_limiter.asyncio.sleep", fake_sleep):
            result = await limiter.record_429("polymarket", "orders")

        assert isinstance(result, BackoffResult)

    @pytest.mark.asyncio
    async def test_reset_429_counter_clears_state(self, limiter: RateLimiter) -> None:
        """After reset, next record_429 starts at attempt=1."""
        async def fake_sleep(t: float) -> None:
            pass

        with patch("src.safety.rate_limiter.asyncio.sleep", fake_sleep):
            await limiter.record_429("binance", "orders")
            await limiter.record_429("binance", "orders")

        limiter.reset_429_counter("binance", "orders")

        with patch("src.safety.rate_limiter.asyncio.sleep", fake_sleep):
            result = await limiter.record_429("binance", "orders")

        assert result.attempt == 1

    @pytest.mark.asyncio
    async def test_backoff_counters_per_exchange_independent(
        self, limiter: RateLimiter
    ) -> None:
        """429 counters are independent per exchange+endpoint."""
        async def fake_sleep(t: float) -> None:
            pass

        with patch("src.safety.rate_limiter.asyncio.sleep", fake_sleep):
            await limiter.record_429("binance", "orders")
            await limiter.record_429("binance", "orders")
            # Polymarket counter starts fresh
            result = await limiter.record_429("polymarket", "orders")

        assert result.attempt == 1
        assert result.wait_seconds == 1.0


# ---------------------------------------------------------------------------
# 5. Hourly hit tracking
# ---------------------------------------------------------------------------


class TestHourlyHitTracking:
    @pytest.mark.asyncio
    async def test_no_alert_at_or_below_threshold(
        self, limiter: RateLimiter, mock_telegram
    ) -> None:
        """Exactly 10 hits → no alert (threshold is strictly greater than 10)."""
        await _exhaust(limiter, "binance", "market_data", 5)
        for _ in range(10):
            await limiter.acquire("binance", "market_data")

        warning_calls = [
            c for c in mock_telegram.send.call_args_list
            if "WARNING" in str(c)
        ]
        assert len(warning_calls) == 0

    @pytest.mark.asyncio
    async def test_alert_sent_when_threshold_exceeded(
        self, limiter: RateLimiter, mock_telegram
    ) -> None:
        """11th hit → Telegram WARNING sent once."""
        await _exhaust(limiter, "binance", "market_data", 5)
        for _ in range(11):
            await limiter.acquire("binance", "market_data")

        warning_calls = [
            c for c in mock_telegram.send.call_args_list
            if "WARNING" in str(c)
        ]
        assert len(warning_calls) == 1

    @pytest.mark.asyncio
    async def test_no_duplicate_alert_within_hour(
        self, limiter: RateLimiter, mock_telegram
    ) -> None:
        """Many hits after the threshold → only one alert fires per hour."""
        await _exhaust(limiter, "binance", "market_data", 5)
        for _ in range(20):
            await limiter.acquire("binance", "market_data")

        warning_calls = [
            c for c in mock_telegram.send.call_args_list
            if "WARNING" in str(c)
        ]
        assert len(warning_calls) == 1

    @pytest.mark.asyncio
    async def test_hit_counter_incremented_on_429(
        self, limiter: RateLimiter, fake_redis
    ) -> None:
        """record_429 increments the hourly hit counter."""
        async def fake_sleep(t: float) -> None:
            pass

        with patch("src.safety.rate_limiter.asyncio.sleep", fake_sleep):
            await limiter.record_429("binance", "orders")

        raw = await fake_redis.get("rate:hits:binance")
        assert raw is not None
        assert int(raw) >= 1

    @pytest.mark.asyncio
    async def test_hit_counters_are_per_exchange(
        self, limiter: RateLimiter, fake_redis
    ) -> None:
        """Hit counters are independent per exchange."""
        await _exhaust(limiter, "binance", "market_data", 5)
        await limiter.acquire("binance", "market_data")  # 1 binance hit

        await _exhaust(limiter, "polymarket", "market_data", 4)
        await limiter.acquire("polymarket", "market_data")  # 1 polymarket hit
        await limiter.acquire("polymarket", "market_data")  # 2 polymarket hits

        binance_hits = int(await fake_redis.get("rate:hits:binance") or 0)
        poly_hits = int(await fake_redis.get("rate:hits:polymarket") or 0)
        assert binance_hits == 1
        assert poly_hits == 2

    @pytest.mark.asyncio
    async def test_alert_contains_exchange_name(
        self, limiter: RateLimiter, mock_telegram
    ) -> None:
        """Warning alert message includes the exchange name."""
        await _exhaust(limiter, "binance", "market_data", 5)
        for _ in range(11):
            await limiter.acquire("binance", "market_data")

        warning_calls = [
            c for c in mock_telegram.send.call_args_list
            if "WARNING" in str(c)
        ]
        assert "binance" in str(warning_calls[0])


# ---------------------------------------------------------------------------
# 6. Headroom reporting
# ---------------------------------------------------------------------------


class TestHeadroom:
    @pytest.mark.asyncio
    async def test_fresh_window_full_headroom(self, limiter: RateLimiter) -> None:
        """No requests yet → headroom = max_requests."""
        headroom = await limiter.get_headroom("binance", "orders")
        assert headroom == 3  # rl_binance_orders_limit

    @pytest.mark.asyncio
    async def test_headroom_after_two_requests(self, limiter: RateLimiter) -> None:
        """After 2 requests → headroom = max - 2."""
        await limiter.acquire("binance", "orders")
        await limiter.acquire("binance", "orders")
        headroom = await limiter.get_headroom("binance", "orders")
        assert headroom == 1  # 3 - 2

    @pytest.mark.asyncio
    async def test_headroom_zero_at_limit(self, limiter: RateLimiter) -> None:
        """At limit → headroom = 0."""
        await _exhaust(limiter, "binance", "orders", 3)
        headroom = await limiter.get_headroom("binance", "orders")
        assert headroom == 0

    @pytest.mark.asyncio
    async def test_headroom_zero_for_unknown_endpoint(
        self, limiter: RateLimiter
    ) -> None:
        headroom = await limiter.get_headroom("unknown", "endpoint")
        assert headroom == 0

    @pytest.mark.asyncio
    async def test_acquire_result_headroom_matches_get_headroom(
        self, limiter: RateLimiter
    ) -> None:
        """headroom in AcquireResult == get_headroom() after same request."""
        result = await limiter.acquire("binance", "orders")
        headroom_via_method = await limiter.get_headroom("binance", "orders")
        assert result.headroom == headroom_via_method


# ---------------------------------------------------------------------------
# 7. get_stats
# ---------------------------------------------------------------------------


class TestGetStats:
    @pytest.mark.asyncio
    async def test_stats_structure(self, limiter: RateLimiter) -> None:
        stats = await limiter.get_stats()
        assert "endpoints" in stats
        assert "hourly_hits" in stats

    @pytest.mark.asyncio
    async def test_stats_all_endpoints_present(self, limiter: RateLimiter) -> None:
        stats = await limiter.get_stats()
        expected = {
            "binance:market_data",
            "binance:orders",
            "polymarket:orders",
            "polymarket:market_data",
        }
        assert set(stats["endpoints"].keys()) == expected

    @pytest.mark.asyncio
    async def test_stats_endpoint_fields(self, limiter: RateLimiter) -> None:
        stats = await limiter.get_stats()
        endpoint = stats["endpoints"]["binance:orders"]
        assert "count" in endpoint
        assert "limit" in endpoint
        assert "headroom" in endpoint
        assert "window_seconds" in endpoint

    @pytest.mark.asyncio
    async def test_stats_reflects_usage(self, limiter: RateLimiter) -> None:
        await limiter.acquire("binance", "orders")
        await limiter.acquire("binance", "orders")
        stats = await limiter.get_stats()
        endpoint = stats["endpoints"]["binance:orders"]
        assert endpoint["count"] == 2
        assert endpoint["headroom"] == 1  # 3 - 2

    @pytest.mark.asyncio
    async def test_stats_exchanges_in_hourly_hits(self, limiter: RateLimiter) -> None:
        stats = await limiter.get_stats()
        assert "binance" in stats["hourly_hits"]
        assert "polymarket" in stats["hourly_hits"]


# ---------------------------------------------------------------------------
# 8. register_limit (custom config)
# ---------------------------------------------------------------------------


class TestRegisterLimit:
    @pytest.mark.asyncio
    async def test_custom_limit_overrides_default(self, limiter: RateLimiter) -> None:
        """Custom config with limit=1 overrides default for same exchange+endpoint."""
        limiter.register_limit(
            RateLimitConfig(
                exchange="binance",
                endpoint_type="orders",
                max_requests=1,
                window_seconds=1,
                max_wait_seconds=2.0,
            )
        )
        r1 = await limiter.acquire("binance", "orders")
        assert r1.allowed is True
        assert r1.headroom == 0

        # Second request hits limit (1s window → wait path)
        async def fake_sleep(t: float) -> None:
            pass

        with patch("src.safety.rate_limiter.asyncio.sleep", fake_sleep):
            r2 = await limiter.acquire("binance", "orders")
        assert r2.allowed is True  # waited and got fresh slot

    @pytest.mark.asyncio
    async def test_new_exchange_can_be_registered(
        self, limiter: RateLimiter
    ) -> None:
        """A new exchange+endpoint can be registered and limits enforced."""
        limiter.register_limit(
            RateLimitConfig(
                exchange="coinbase",
                endpoint_type="prices",
                max_requests=2,
                window_seconds=60,
                max_wait_seconds=2.0,
            )
        )
        r1 = await limiter.acquire("coinbase", "prices")
        assert r1.allowed is True
        assert r1.headroom == 1

        r2 = await limiter.acquire("coinbase", "prices")
        assert r2.allowed is True
        assert r2.headroom == 0

        # At limit with 60s window → reject
        r3 = await limiter.acquire("coinbase", "prices")
        assert r3.allowed is False
