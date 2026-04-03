"""Health check — verifies all external connections are working.

Checks (in order):
    1. Redis PING
    2. Supabase SELECT 1
    3. Telegram getMe
    4. Binance REST /api/v3/ping
    5. Polymarket CLOB /health

Prints a status line per check and exits with:
    0 — all checks passed
    1 — one or more checks failed

Usage:
    python scripts/health_check.py
"""

import asyncio
import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

import aiohttp
from dotenv import load_dotenv

# Load .env from the project root before reading any env vars
load_dotenv(Path(__file__).parent.parent / ".env")

# Allow imports from project root
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.alerts.telegram import TelegramAlerter
from src.storage.redis_client import RedisClient, RedisUnavailableError
from src.storage.supabase_client import SupabaseClient, SupabaseUnavailableError

logging.basicConfig(level=logging.WARNING, format="%(levelname)s  %(message)s")

_BINANCE_PING_URL = "https://api.binance.us/api/v3/ping"
_POLYMARKET_HEALTH_URL = "https://clob.polymarket.com/"
_HTTP_TIMEOUT_S = 10


@dataclass
class CheckResult:
    """Result of a single health check.

    Attributes:
        name: Human-readable check name.
        passed: True if the check succeeded.
        detail: Optional detail message (e.g. latency, error text).
    """

    name: str
    passed: bool
    detail: str = field(default="")


async def check_redis(redis_url: str) -> CheckResult:
    """Ping Redis and return the result.

    Args:
        redis_url: Redis connection URL.

    Returns:
        CheckResult with passed=True if PING succeeds.
    """
    if not redis_url:
        return CheckResult("Redis", False, "REDIS_URL not set")
    client = RedisClient(url=redis_url)
    try:
        await client.connect()
        ok = await client.ping()
        return CheckResult("Redis", ok, "PONG" if ok else "no response")
    except RedisUnavailableError as exc:
        return CheckResult("Redis", False, str(exc))
    finally:
        await client.close()


async def check_supabase(database_url: str) -> CheckResult:
    """Run SELECT 1 against Supabase and return the result.

    Args:
        database_url: PostgreSQL DSN.

    Returns:
        CheckResult with passed=True if query succeeds.
    """
    if not database_url:
        return CheckResult("Supabase", False, "DATABASE_URL not set")
    client = SupabaseClient(dsn=database_url)
    try:
        await client.connect()
        row = await client.fetch_one("SELECT 1 AS alive")
        ok = row is not None and row.get("alive") == 1
        return CheckResult("Supabase", ok, "SELECT 1 OK" if ok else "unexpected response")
    except SupabaseUnavailableError as exc:
        return CheckResult("Supabase", False, str(exc))
    finally:
        await client.close()


async def check_telegram(token: str, chat_id: str) -> CheckResult:
    """Call getMe to verify the Telegram bot token.

    Args:
        token: Telegram bot token.
        chat_id: Chat ID (used only to confirm it is configured).

    Returns:
        CheckResult with passed=True if getMe succeeds.
    """
    if not token:
        return CheckResult("Telegram", False, "TELEGRAM_BOT_TOKEN not set")
    alerter = TelegramAlerter(token=token, chat_id=chat_id)
    ok = await alerter.verify()
    return CheckResult("Telegram", ok, "getMe OK" if ok else "getMe failed")


async def check_binance() -> CheckResult:
    """GET /api/v3/ping on the Binance REST API.

    Returns:
        CheckResult with passed=True if Binance returns 200.
    """
    try:
        timeout = aiohttp.ClientTimeout(total=_HTTP_TIMEOUT_S)
        async with (
            aiohttp.ClientSession(timeout=timeout) as session,
            session.get(_BINANCE_PING_URL) as resp,
        ):
            ok = resp.status == 200  # noqa: PLR2004
            return CheckResult("Binance", ok, f"HTTP {resp.status}")
    except aiohttp.ClientError as exc:
        return CheckResult("Binance", False, str(exc))


async def check_polymarket() -> CheckResult:
    """GET /health on the Polymarket CLOB API.

    Returns:
        CheckResult with passed=True if Polymarket returns 200.
    """
    try:
        timeout = aiohttp.ClientTimeout(total=_HTTP_TIMEOUT_S)
        async with (
            aiohttp.ClientSession(timeout=timeout) as session,
            session.get(_POLYMARKET_HEALTH_URL) as resp,
        ):
            ok = resp.status == 200  # noqa: PLR2004
            return CheckResult("Polymarket", ok, f"HTTP {resp.status}")
    except aiohttp.ClientError as exc:
        return CheckResult("Polymarket", False, str(exc))


async def run_all_checks() -> list[CheckResult]:
    """Run all health checks concurrently.

    Returns:
        List of CheckResult objects, one per check.
    """
    redis_url = os.environ.get("REDIS_URL", "")
    database_url = os.environ.get("DATABASE_URL", "")
    telegram_token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    telegram_chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")

    results = await asyncio.gather(
        check_redis(redis_url),
        check_supabase(database_url),
        check_telegram(telegram_token, telegram_chat_id),
        check_binance(),
        check_polymarket(),
    )
    return list(results)


def _print_results(results: list[CheckResult]) -> bool:
    """Print a status table and return True if all checks passed.

    Args:
        results: List of check results to display.

    Returns:
        True if every check passed, False otherwise.
    """
    all_passed = True
    print("\nHealth Check Results")
    print("=" * 40)
    for r in results:
        icon = "OK " if r.passed else "FAIL"
        detail = f"  ({r.detail})" if r.detail else ""
        print(f"  [{icon}]  {r.name:<12}{detail}")
        if not r.passed:
            all_passed = False
    print("=" * 40)
    status = "ALL CHECKS PASSED" if all_passed else "ONE OR MORE CHECKS FAILED"
    print(f"  {status}\n")
    return all_passed


def main() -> None:
    """Run all health checks and exit with appropriate code."""
    results = asyncio.run(run_all_checks())
    all_passed = _print_results(results)
    sys.exit(0 if all_passed else 1)


if __name__ == "__main__":
    main()
