"""Shared test fixtures.

Provides mock Redis (fakeredis), mock Telegram, mock Supabase,
and a fully-wired CircuitBreaker instance for unit tests.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest

from src.config.settings import Settings
from src.safety.circuit_breaker import CircuitBreaker
from src.storage.redis_client import RedisClient


@pytest.fixture
def test_settings() -> Settings:
    """Settings with conservative defaults sized for unit tests."""
    return Settings(
        starting_capital=5000.0,
        cb_velocity_per_minute=10,
        cb_velocity_per_hour=50,
        cb_velocity_reset_seconds=900,
        cb_loss_hourly_pct=0.02,
        cb_loss_daily_pct=0.05,
        cb_loss_total_pct=0.10,
        cb_accuracy_min_profit_factor=1.0,
        cb_accuracy_window=20,
        cb_latency_ms=500.0,
        cb_latency_consecutive=3,
        cb_latency_reset_seconds=300,
    )


@pytest.fixture
async def fake_redis() -> RedisClient:
    """In-process Redis backed by fakeredis — no network required."""
    client = RedisClient(url="redis://localhost")
    fake_server = fakeredis.FakeServer()
    client._client = fakeredis.aioredis.FakeRedis(
        server=fake_server,
        decode_responses=True,
    )
    return client


@pytest.fixture
def mock_telegram() -> AsyncMock:
    """Mock TelegramAlerter — records calls without hitting the network."""
    alerter = AsyncMock()
    alerter.send = AsyncMock(return_value=True)
    return alerter


@pytest.fixture
def mock_supabase() -> AsyncMock:
    """Mock SupabaseClient — records calls without hitting the database."""
    db = AsyncMock()
    db.execute = AsyncMock(return_value="INSERT 0 1")
    return db


@pytest.fixture
async def cb(
    fake_redis: RedisClient,
    mock_telegram: AsyncMock,
    mock_supabase: AsyncMock,
    test_settings: Settings,
) -> CircuitBreaker:
    """Fully-wired CircuitBreaker with in-memory Redis and mocked I/O."""
    return CircuitBreaker(
        redis=fake_redis,
        telegram=mock_telegram,
        supabase=mock_supabase,
        settings=test_settings,
        session_id="test-session-001",
    )


@pytest.fixture
def mock_binance_price() -> dict:
    """Mock Binance WebSocket trade message."""
    return {
        "symbol": "BTCUSDT",
        "price": "89240.00",
        "timestamp": 1711389781000,
    }
