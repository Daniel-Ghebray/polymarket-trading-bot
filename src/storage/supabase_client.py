"""Async Supabase client wrapper.

Connects to Supabase PostgreSQL via asyncpg for all persistent storage:
trade logs, edge observations, signal history, and analysis results.

Connection is pooled and kept alive for the bot session lifetime.
All failures are logged and raised — callers decide how to handle them.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, cast

import asyncpg
from asyncpg import Connection, InterfaceError, Pool, PostgresError, Record

if TYPE_CHECKING:
    from collections.abc import Sequence

logger = logging.getLogger(__name__)

# Default pool sizing for a single-instance bot
_POOL_MIN_SIZE = 2
_POOL_MAX_SIZE = 10
_POOL_COMMAND_TIMEOUT_S = 30


class SupabaseUnavailableError(Exception):
    """Raised when Supabase is unreachable or a query fails fatally."""


class SupabaseClient:
    """Async PostgreSQL client for Supabase using asyncpg connection pool.

    Designed for a long-running async bot. Call connect() once at startup
    and close() at shutdown. All query methods are non-blocking.

    Example:
        client = SupabaseClient(dsn=settings.database_url)
        await client.connect()
        await client.execute("INSERT INTO ...", *values)
        await client.close()
    """

    def __init__(self, dsn: str) -> None:
        """Initialise with DSN (does not connect yet).

        Args:
            dsn: PostgreSQL connection string, e.g.
                 postgresql://user:pass@host:port/db
        """
        self._dsn = dsn
        self._pool: Pool[Record] | None = None

    async def connect(self) -> None:
        """Create the asyncpg connection pool.

        Raises:
            SupabaseUnavailableError: If the pool cannot be created.
        """
        try:
            self._pool = await asyncpg.create_pool(
                dsn=self._dsn,
                min_size=_POOL_MIN_SIZE,
                max_size=_POOL_MAX_SIZE,
                command_timeout=_POOL_COMMAND_TIMEOUT_S,
                statement_cache_size=0,  # required for Supabase PgBouncer (transaction mode)
                max_inactive_connection_lifetime=300.0,  # recycle idle connections every 5min
            )
            # Verify connectivity with a lightweight query
            await self.fetch_one("SELECT 1 AS alive")
            logger.info(
                "Supabase connected",
                extra={"pool_min": _POOL_MIN_SIZE, "pool_max": _POOL_MAX_SIZE},
            )
        except (PostgresError, OSError) as exc:
            logger.error("Supabase connection failed", extra={"error": str(exc)})
            raise SupabaseUnavailableError(f"Cannot connect to Supabase: {exc}") from exc

    async def close(self) -> None:
        """Close all pool connections.

        Safe to call even if connect() was never called.
        """
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
            logger.info("Supabase connection pool closed")

    def _require_pool(self) -> Pool[Record]:
        """Return the active pool or raise.

        Returns:
            Pool: The active asyncpg connection pool.

        Raises:
            SupabaseUnavailableError: If connect() has not been called.
        """
        if self._pool is None:
            raise SupabaseUnavailableError("Supabase pool not initialised — call connect() first")
        return self._pool

    async def execute(self, query: str, *args: Any) -> str:
        """Execute a statement that returns no rows (INSERT, UPDATE, DELETE).

        Args:
            query: Parameterised SQL using $1, $2, ... placeholders.
            *args: Positional bind parameters corresponding to $N.

        Returns:
            PostgreSQL status string, e.g. "INSERT 0 1".

        Raises:
            SupabaseUnavailableError: If the query fails.
        """
        try:
            pool = self._require_pool()
            async with pool.acquire() as raw_conn:
                conn = cast("Connection[Record]", raw_conn)
                return await conn.execute(query, *args)
        except (PostgresError, InterfaceError, OSError) as exc:
            logger.error(
                "Supabase execute failed",
                extra={"query_preview": query[:80], "error": str(exc), "error_type": type(exc).__name__},
            )
            raise SupabaseUnavailableError(f"Supabase execute failed: {exc}") from exc

    async def fetch_one(self, query: str, *args: Any) -> dict[str, Any] | None:
        """Fetch a single row as a dictionary.

        Args:
            query: Parameterised SQL using $1, $2, ... placeholders.
            *args: Positional bind parameters corresponding to $N.

        Returns:
            Row as a dict, or None if no rows matched.

        Raises:
            SupabaseUnavailableError: If the query fails.
        """
        try:
            pool = self._require_pool()
            async with pool.acquire() as raw_conn:
                conn = cast("Connection[Record]", raw_conn)
                row = await conn.fetchrow(query, *args)
                return dict(row) if row is not None else None
        except (PostgresError, InterfaceError, OSError) as exc:
            logger.error(
                "Supabase fetch_one failed",
                extra={"query_preview": query[:80], "error": str(exc), "error_type": type(exc).__name__},
            )
            raise SupabaseUnavailableError(f"Supabase fetch_one failed: {exc}") from exc

    async def fetch_many(self, query: str, *args: Any) -> list[dict[str, Any]]:
        """Fetch multiple rows as a list of dictionaries.

        Args:
            query: Parameterised SQL using $1, $2, ... placeholders.
            *args: Positional bind parameters corresponding to $N.

        Returns:
            List of rows as dicts; empty list if no rows matched.

        Raises:
            SupabaseUnavailableError: If the query fails.
        """
        try:
            pool = self._require_pool()
            async with pool.acquire() as raw_conn:
                conn = cast("Connection[Record]", raw_conn)
                rows = await conn.fetch(query, *args)
                return [dict(row) for row in rows]
        except (PostgresError, InterfaceError, OSError) as exc:
            logger.error(
                "Supabase fetch_many failed",
                extra={"query_preview": query[:80], "error": str(exc), "error_type": type(exc).__name__},
            )
            raise SupabaseUnavailableError(f"Supabase fetch_many failed: {exc}") from exc

    async def execute_many(self, query: str, args_list: Sequence[Sequence[Any]]) -> None:
        """Execute a statement for each set of parameters (bulk insert).

        Uses a single connection for efficiency. Wraps the batch in a
        transaction — either all rows insert or none do.

        Args:
            query: Parameterised SQL using $1, $2, ... placeholders.
            args_list: Sequence of parameter tuples, one per execution.

        Raises:
            SupabaseUnavailableError: If the batch fails.
        """
        try:
            pool = self._require_pool()
            async with pool.acquire() as raw_conn:
                conn = cast("Connection[Record]", raw_conn)
                async with conn.transaction():
                    await conn.executemany(query, args_list)
        except (PostgresError, InterfaceError, OSError) as exc:
            logger.error(
                "Supabase execute_many failed",
                extra={
                    "query_preview": query[:80],
                    "batch_size": len(args_list),
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                },
            )
            raise SupabaseUnavailableError(f"Supabase execute_many failed: {exc}") from exc

    async def table_exists(self, table_name: str) -> bool:
        """Check if a table exists in the public schema.

        Args:
            table_name: Unqualified table name to check.

        Returns:
            True if the table exists, False otherwise.

        Raises:
            SupabaseUnavailableError: If the query fails.
        """
        row = await self.fetch_one(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name = $1",
            table_name,
        )
        return row is not None
