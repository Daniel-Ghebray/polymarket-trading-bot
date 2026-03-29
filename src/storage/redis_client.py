"""Async Redis client wrapper for Upstash.

Provides typed methods for all Redis operations used by the bot.
Follows the key naming convention defined in CLAUDE.md:
    {domain}:{entity}:{identifier}

Uses the redis-py async client which is compatible with Upstash Redis
over TLS. Falls back gracefully — callers must handle RedisUnavailableError.
"""

import logging
from typing import Any, cast

import redis.asyncio as aioredis
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError
from redis.exceptions import TimeoutError as RedisTimeoutError

logger = logging.getLogger(__name__)


class RedisUnavailableError(Exception):
    """Raised when Redis is unreachable and the operation cannot proceed."""


class RedisClient:
    """Async wrapper around redis-py for Upstash Redis.

    All methods are non-blocking and safe to call from the event loop.
    Never raises raw redis exceptions — wraps them in RedisUnavailableError.

    Example:
        client = RedisClient(url=settings.redis_url)
        await client.connect()
        await client.set("heartbeat:binance", "1711389781000")
        await client.close()
    """

    def __init__(self, url: str) -> None:
        """Initialise with connection URL (does not connect yet).

        Args:
            url: Redis connection URL, e.g. rediss://:<token>@host:port
        """
        self._url = url
        self._client: Redis | None = None

    async def connect(self) -> None:
        """Open the connection pool to Redis.

        Raises:
            RedisUnavailableError: If the connection cannot be established.
        """
        try:
            self._client = cast("Redis", aioredis.from_url(  # type: ignore[no-untyped-call]
                self._url,
                decode_responses=True,
                socket_connect_timeout=5,
                socket_timeout=5,
            ))
            await self._client.ping()
            logger.info("Redis connected")
        except (RedisConnectionError, RedisTimeoutError, RedisError) as exc:
            logger.error("Redis connection failed", extra={"error": str(exc)})
            raise RedisUnavailableError(f"Cannot connect to Redis: {exc}") from exc

    async def close(self) -> None:
        """Close the connection pool.

        Safe to call even if connect() was never called.
        """
        if self._client is not None:
            await self._client.aclose()
            self._client = None
            logger.info("Redis connection closed")

    def _require_client(self) -> Redis:
        """Return the connected client or raise.

        Returns:
            Redis: The active async Redis client.

        Raises:
            RedisUnavailableError: If connect() has not been called.
        """
        if self._client is None:
            raise RedisUnavailableError(
                "Redis client is not connected — call connect() first"
            )
        return self._client

    async def ping(self) -> bool:
        """Check if Redis is reachable.

        Returns:
            True if Redis responds to PING, False otherwise.
        """
        try:
            client = self._require_client()
            return bool(await client.ping())
        except (RedisUnavailableError, RedisError):
            return False

    async def set(self, key: str, value: str, ttl_seconds: int | None = None) -> None:
        """Set a string key with optional TTL.

        Args:
            key: Redis key following {domain}:{entity}:{id} convention.
            value: String value to store.
            ttl_seconds: Optional TTL in seconds; None means no expiry.

        Raises:
            RedisUnavailableError: If Redis is unreachable.
        """
        try:
            client = self._require_client()
            if ttl_seconds is not None:
                await client.setex(key, ttl_seconds, value)
            else:
                await client.set(key, value)
        except RedisError as exc:
            logger.error("Redis SET failed", extra={"key": key, "error": str(exc)})
            raise RedisUnavailableError(
                f"Redis SET failed for key '{key}': {exc}"
            ) from exc

    async def get(self, key: str) -> str | None:
        """Get a string value by key.

        Args:
            key: Redis key to retrieve.

        Returns:
            The stored string, or None if key does not exist.

        Raises:
            RedisUnavailableError: If Redis is unreachable.
        """
        try:
            client = self._require_client()
            result = await client.get(key)
            return cast("str | None", result)
        except RedisError as exc:
            logger.error("Redis GET failed", extra={"key": key, "error": str(exc)})
            raise RedisUnavailableError(
                f"Redis GET failed for key '{key}': {exc}"
            ) from exc

    async def delete(self, *keys: str) -> int:
        """Delete one or more keys.

        Args:
            *keys: One or more Redis keys to delete.

        Returns:
            Number of keys that were deleted.

        Raises:
            RedisUnavailableError: If Redis is unreachable.
        """
        try:
            client = self._require_client()
            result = await client.delete(*keys)
            return cast("int", result)
        except RedisError as exc:
            logger.error("Redis DELETE failed", extra={"keys": keys, "error": str(exc)})
            raise RedisUnavailableError(f"Redis DELETE failed: {exc}") from exc

    async def increment(self, key: str) -> int:
        """Atomically increment an integer counter by 1.

        Creates the key with value 1 if it does not exist.

        Args:
            key: Redis key holding an integer.

        Returns:
            The new value after incrementing.

        Raises:
            RedisUnavailableError: If Redis is unreachable.
        """
        try:
            client = self._require_client()
            result = await client.incr(key)
            return cast("int", result)
        except RedisError as exc:
            logger.error("Redis INCR failed", extra={"key": key, "error": str(exc)})
            raise RedisUnavailableError(
                f"Redis INCR failed for key '{key}': {exc}"
            ) from exc

    async def expire(self, key: str, ttl_seconds: int) -> bool:
        """Set the TTL on an existing key.

        Args:
            key: Redis key to set expiry on.
            ttl_seconds: Time to live in seconds.

        Returns:
            True if expiry was set, False if key does not exist.

        Raises:
            RedisUnavailableError: If Redis is unreachable.
        """
        try:
            client = self._require_client()
            return bool(await client.expire(key, ttl_seconds))
        except RedisError as exc:
            logger.error("Redis EXPIRE failed", extra={"key": key, "error": str(exc)})
            raise RedisUnavailableError(
                f"Redis EXPIRE failed for key '{key}': {exc}"
            ) from exc

    async def hset(self, key: str, mapping: dict[str, Any]) -> int:
        """Set multiple hash fields at once.

        Args:
            key: Redis hash key.
            mapping: Dictionary of field → value pairs to set.

        Returns:
            Number of new fields added (not counting updated fields).

        Raises:
            RedisUnavailableError: If Redis is unreachable.
        """
        try:
            client = self._require_client()
            result = await client.hset(key, mapping=mapping)  # type: ignore[misc]
            return cast("int", result)
        except RedisError as exc:
            logger.error("Redis HSET failed", extra={"key": key, "error": str(exc)})
            raise RedisUnavailableError(
                f"Redis HSET failed for key '{key}': {exc}"
            ) from exc

    async def hgetall(self, key: str) -> dict[str, str]:
        """Get all fields and values from a hash.

        Args:
            key: Redis hash key.

        Returns:
            Dictionary of all field → value pairs; empty dict if key missing.

        Raises:
            RedisUnavailableError: If Redis is unreachable.
        """
        try:
            client = self._require_client()
            result = await client.hgetall(key)  # type: ignore[misc]
            return cast("dict[str, str]", result)
        except RedisError as exc:
            logger.error("Redis HGETALL failed", extra={"key": key, "error": str(exc)})
            raise RedisUnavailableError(
                f"Redis HGETALL failed for key '{key}': {exc}"
            ) from exc
