"""Integration test — verify Redis connection and basic operations.

Requires a running Redis instance. In CI, the redis service container
is available at redis://localhost:6379 via the REDIS_URL env var.
"""

import os

import pytest

from src.storage.redis_client import RedisClient, RedisUnavailableError


@pytest.mark.integration
async def test_redis_ping() -> None:
    """Redis service container must respond to PING."""
    url = os.environ.get("REDIS_URL", "redis://localhost:6379")
    client = RedisClient(url=url)
    try:
        await client.connect()
        assert await client.ping()
    except RedisUnavailableError as exc:
        pytest.skip(f"Redis not available: {exc}")
    finally:
        await client.close()


@pytest.mark.integration
async def test_redis_set_get_delete() -> None:
    """Basic set → get → delete round-trip must work."""
    url = os.environ.get("REDIS_URL", "redis://localhost:6379")
    client = RedisClient(url=url)
    key = "integration:test:smoke"
    try:
        await client.connect()
        await client.set(key, "smoke_value")
        assert await client.get(key) == "smoke_value"
        await client.delete(key)
        assert await client.get(key) is None
    except RedisUnavailableError as exc:
        pytest.skip(f"Redis not available: {exc}")
    finally:
        await client.close()
