"""Shared test fixtures.

Provides mock Redis, mock exchange responses, and test settings
for use across all test modules.
"""

import pytest


@pytest.fixture
def test_settings():
    """Settings configured for testing — paper mode, test values."""
    # TODO: Phase 2 — create test settings fixture
    # Use fakeredis for Redis, test database for Supabase
    pass


@pytest.fixture
def mock_redis():
    """In-memory Redis mock using fakeredis."""
    # TODO: Phase 2 — implement mock Redis fixture
    pass


@pytest.fixture
def mock_binance_price():
    """Mock Binance WebSocket price response."""
    return {
        "symbol": "BTCUSDT",
        "price": "89240.00",
        "timestamp": 1711389781000,
    }
