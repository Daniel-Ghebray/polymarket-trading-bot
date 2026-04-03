"""Async Redis client wrapper for Upstash.

Provides typed methods for all Redis operations used by the bot.
Follows the key naming convention defined in CLAUDE.md:
    {domain}:{entity}:{identifier}

Uses the redis-py async client which is compatible with Upstash Redis
over TLS. Falls back gracefully — callers must handle RedisUnavailableError.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, cast

import redis.asyncio as aioredis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError
from redis.exceptions import TimeoutError as RedisTimeoutError

if TYPE_CHECKING:
    import builtins

    from redis.asyncio import Redis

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
            self._client = cast(
                "Redis",
                aioredis.from_url(  # type: ignore[no-untyped-call]
                    self._url,
                    decode_responses=True,
                    socket_connect_timeout=5,
                    socket_timeout=5,
                ),
            )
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
            raise RedisUnavailableError("Redis client is not connected — call connect() first")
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
            raise RedisUnavailableError(f"Redis SET failed for key '{key}': {exc}") from exc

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
            raise RedisUnavailableError(f"Redis GET failed for key '{key}': {exc}") from exc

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
            raise RedisUnavailableError(f"Redis INCR failed for key '{key}': {exc}") from exc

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
            raise RedisUnavailableError(f"Redis EXPIRE failed for key '{key}': {exc}") from exc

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
            raise RedisUnavailableError(f"Redis HSET failed for key '{key}': {exc}") from exc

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
            raise RedisUnavailableError(f"Redis HGETALL failed for key '{key}': {exc}") from exc

    async def incr_with_ttl(self, key: str, ttl_seconds: int) -> int:
        """Atomically increment a counter and set TTL only on creation.

        Sets the TTL exclusively when the key is newly created (INCR returns 1).
        Subsequent increments do not reset the window — critical for rate-limit
        windows where the TTL must reflect when the window started, not the
        most recent event.

        Args:
            key: Redis counter key.
            ttl_seconds: TTL to set when the key is first created.

        Returns:
            The new counter value after incrementing.

        Raises:
            RedisUnavailableError: If Redis is unreachable.
        """
        try:
            client = self._require_client()
            new_val = cast("int", await client.incr(key))
            if new_val == 1:
                await client.expire(key, ttl_seconds)
            return new_val
        except RedisError as exc:
            logger.error("Redis INCR_WITH_TTL failed", extra={"key": key, "error": str(exc)})
            raise RedisUnavailableError(
                f"Redis INCR_WITH_TTL failed for key '{key}': {exc}"
            ) from exc

    async def rpush(self, key: str, *values: str) -> int:
        """Append one or more values to the tail of a list.

        Creates the list if it does not exist.

        Args:
            key: Redis list key.
            *values: One or more string values to append.

        Returns:
            Length of the list after the push.

        Raises:
            RedisUnavailableError: If Redis is unreachable.
        """
        try:
            client = self._require_client()
            result = await client.rpush(key, *values)  # type: ignore[misc]
            return cast("int", result)
        except RedisError as exc:
            logger.error("Redis RPUSH failed", extra={"key": key, "error": str(exc)})
            raise RedisUnavailableError(f"Redis RPUSH failed for key '{key}': {exc}") from exc

    async def ltrim(self, key: str, start: int, end: int) -> None:
        """Trim a list to only contain elements within the given range.

        Indices are 0-based. Negative indices count from the tail
        (e.g. -1 is the last element, -20 is 20th from the end).

        Args:
            key: Redis list key.
            start: Start index (inclusive).
            end: End index (inclusive).

        Raises:
            RedisUnavailableError: If Redis is unreachable.
        """
        try:
            client = self._require_client()
            await client.ltrim(key, start, end)  # type: ignore[misc]
        except RedisError as exc:
            logger.error("Redis LTRIM failed", extra={"key": key, "error": str(exc)})
            raise RedisUnavailableError(f"Redis LTRIM failed for key '{key}': {exc}") from exc

    async def lrange(self, key: str, start: int, end: int) -> list[str]:
        """Return a range of elements from a list.

        Args:
            key: Redis list key.
            start: Start index (0-based, negative counts from tail).
            end: End index (inclusive, -1 means last element).

        Returns:
            List of string elements; empty list if key does not exist.

        Raises:
            RedisUnavailableError: If Redis is unreachable.
        """
        try:
            client = self._require_client()
            result = await client.lrange(key, start, end)  # type: ignore[misc]
            return cast("list[str]", result)
        except RedisError as exc:
            logger.error("Redis LRANGE failed", extra={"key": key, "error": str(exc)})
            raise RedisUnavailableError(f"Redis LRANGE failed for key '{key}': {exc}") from exc

    async def incrbyfloat(self, key: str, amount: float) -> float:
        """Atomically increment a float counter by the given amount.

        Creates the key with value ``amount`` if it does not exist.

        Args:
            key: Redis key holding a float value.
            amount: Value to add (may be negative to decrement).

        Returns:
            The new float value after incrementing.

        Raises:
            RedisUnavailableError: If Redis is unreachable.
        """
        try:
            client = self._require_client()
            result = await client.incrbyfloat(key, amount)
            return float(result)
        except RedisError as exc:
            logger.error("Redis INCRBYFLOAT failed", extra={"key": key, "error": str(exc)})
            raise RedisUnavailableError(f"Redis INCRBYFLOAT failed for key '{key}': {exc}") from exc

    async def ttl(self, key: str) -> int:
        """Return the remaining TTL for a key in seconds.

        Args:
            key: Redis key to inspect.

        Returns:
            Positive integer seconds remaining, -1 if key has no TTL,
            -2 if the key does not exist.

        Raises:
            RedisUnavailableError: If Redis is unreachable.
        """
        try:
            client = self._require_client()
            result = await client.ttl(key)
            return cast("int", result)
        except RedisError as exc:
            logger.error("Redis TTL failed", extra={"key": key, "error": str(exc)})
            raise RedisUnavailableError(f"Redis TTL failed for key '{key}': {exc}") from exc

    async def llen(self, key: str) -> int:
        """Return the length of a list.

        Args:
            key: Redis list key.

        Returns:
            Number of elements in the list; 0 if key does not exist.

        Raises:
            RedisUnavailableError: If Redis is unreachable.
        """
        try:
            client = self._require_client()
            result = await client.llen(key)  # type: ignore[misc]
            return cast("int", result)
        except RedisError as exc:
            logger.error("Redis LLEN failed", extra={"key": key, "error": str(exc)})
            raise RedisUnavailableError(f"Redis LLEN failed for key '{key}': {exc}") from exc

    async def sadd(self, key: str, *members: str) -> int:
        """Add one or more members to a set.

        Creates the set if it does not exist. Ignores members already present.

        Args:
            key: Redis set key.
            *members: One or more string members to add.

        Returns:
            Number of new members added (not counting already-present members).

        Raises:
            RedisUnavailableError: If Redis is unreachable.
        """
        try:
            client = self._require_client()
            result = await client.sadd(key, *members)  # type: ignore[misc]
            return cast("int", result)
        except RedisError as exc:
            logger.error("Redis SADD failed", extra={"key": key, "error": str(exc)})
            raise RedisUnavailableError(f"Redis SADD failed for key '{key}': {exc}") from exc

    async def srem(self, key: str, *members: str) -> int:
        """Remove one or more members from a set.

        Args:
            key: Redis set key.
            *members: One or more string members to remove.

        Returns:
            Number of members that were removed (ignores missing members).

        Raises:
            RedisUnavailableError: If Redis is unreachable.
        """
        try:
            client = self._require_client()
            result = await client.srem(key, *members)  # type: ignore[misc]
            return cast("int", result)
        except RedisError as exc:
            logger.error("Redis SREM failed", extra={"key": key, "error": str(exc)})
            raise RedisUnavailableError(f"Redis SREM failed for key '{key}': {exc}") from exc

    async def smembers(self, key: str) -> builtins.set[str]:
        """Return all members of a set.

        Args:
            key: Redis set key.

        Returns:
            Set of string members; empty set if key does not exist.

        Raises:
            RedisUnavailableError: If Redis is unreachable.
        """
        try:
            client = self._require_client()
            result = await client.smembers(key)  # type: ignore[misc]
            return cast("set[str]", result)
        except RedisError as exc:
            logger.error("Redis SMEMBERS failed", extra={"key": key, "error": str(exc)})
            raise RedisUnavailableError(f"Redis SMEMBERS failed for key '{key}': {exc}") from exc
