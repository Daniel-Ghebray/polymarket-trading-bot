"""Manual circuit breaker reset CLI.

Resets a tripped circuit breaker that requires manual intervention.
Only 'loss' and 'accuracy' breakers support manual reset.
'velocity' and 'latency' auto-reset via timeout and cannot be reset here.

Usage:
    python scripts/reset_breaker.py --breaker loss
    python scripts/reset_breaker.py --breaker accuracy
    python scripts/reset_breaker.py --status

Exit codes:
    0  — success (reset applied, or --status printed)
    1  — rejected (wrong breaker, not tripped, or connection error)
    2  — invalid arguments
"""

import argparse
import asyncio
import logging
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.alerts.telegram import TelegramAlerter
from src.config.settings import get_settings
from src.safety.circuit_breaker import CircuitBreaker
from src.storage.redis_client import RedisClient, RedisUnavailableError
from src.storage.supabase_client import SupabaseClient

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
logger = logging.getLogger(__name__)


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments.

    Returns:
        Parsed namespace with either --breaker or --status set.
    """
    parser = argparse.ArgumentParser(
        description="Manually reset a Polymarket bot circuit breaker.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Only 'loss' and 'accuracy' support manual reset.\n"
            "'velocity' and 'latency' auto-reset via timeout."
        ),
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--breaker",
        choices=["loss", "accuracy"],
        help="The breaker to reset.",
    )
    group.add_argument(
        "--status",
        action="store_true",
        help="Print current status of all breakers and exit.",
    )
    return parser.parse_args()


def _print_status(status: dict) -> None:
    """Print circuit breaker status as a human-readable table.

    Args:
        status: Dict returned by CircuitBreaker.get_status().
    """
    global_status = status["global_status"]
    tripped_by = status.get("tripped_by") or "—"
    tripped_at = status.get("tripped_at") or "—"

    print("\nCircuit Breaker Status")
    print("=" * 50)
    if global_status == "HALTED":
        print(f"  Global:    HALTED  (tripped_by: {tripped_by} at {tripped_at})")
    else:
        print("  Global:    TRADING  ✓")
    print()

    v = status["velocity"]
    vel_str = "HALTED" if v["tripped"] else "OK"
    print(
        f"  Velocity:  {vel_str:<8} "
        f"(minute: {v['minute_count']}/10, hour: {v['hour_count']}/50)"
        + (
            f"  [auto-resets at {time.strftime('%H:%M:%S', time.localtime(v['reset_at']))}]"
            if v["reset_at"]
            else ""
        )
    )

    lo = status["loss"]
    loss_str = "HALTED" if lo["tripped"] else "OK"
    print(
        f"  Loss:      {loss_str:<8} "
        f"(hourly: ${lo['hourly_pnl']:.2f}, daily: ${lo['daily_pnl']:.2f}, "
        f"drawdown: ${lo['total_drawdown']:.2f})"
        + ("  [MANUAL RESET REQUIRED]" if lo["tripped"] else "")
    )

    ac = status["accuracy"]
    acc_str = "HALTED" if ac["tripped"] else "OK"
    has_rate = ac["win_rate"] is not None
    win_rate_str = f"{ac['win_rate'] * 100:.1f}%" if has_rate else "n/a (< 20 trades)"
    print(
        f"  Accuracy:  {acc_str:<8} "
        f"(win_rate: {win_rate_str}, trades: {ac['outcomes_count']})"
        + ("  [MANUAL RESET REQUIRED]" if ac["tripped"] else "")
    )

    la = status["latency"]
    lat_str = "HALTED" if la["tripped"] else "OK"
    print(
        f"  Latency:   {lat_str:<8} "
        f"(consecutive_slow: {la['consecutive_slow']})"
        + (
            f"  [auto-resets at {time.strftime('%H:%M:%S', time.localtime(la['reset_at']))}]"
            if la["reset_at"]
            else ""
        )
    )

    print("=" * 50)


async def run(args: argparse.Namespace) -> int:
    """Connect to Redis/Supabase/Telegram and perform the requested action.

    Args:
        args: Parsed CLI arguments.

    Returns:
        Exit code: 0 for success, 1 for failure.
    """
    settings = get_settings()

    if not settings.redis_url:
        logger.error("REDIS_URL is not set in environment.")
        return 1

    redis = RedisClient(url=settings.redis_url)
    supabase = SupabaseClient(dsn=settings.database_url)
    telegram = TelegramAlerter(
        token=settings.telegram_bot_token,
        chat_id=settings.telegram_chat_id,
    )

    try:
        await redis.connect()
        await supabase.connect()

        session_id = f"reset-cli-{int(time.time())}"
        cb = CircuitBreaker(
            redis=redis,
            telegram=telegram,
            supabase=supabase,
            settings=settings,
            session_id=session_id,
        )

        if args.status:
            status = await cb.get_status()
            _print_status(status)
            return 0

        logger.info("Attempting to reset '%s' breaker...", args.breaker)
        success = await cb.reset_breaker(args.breaker, reset_by="cli")

        if success:
            logger.info("Reset successful. Trading may resume.")
            return 0

        logger.error("Reset rejected for '%s'. Breaker may not be tripped.", args.breaker)
        return 1

    except RedisUnavailableError as exc:
        logger.error("Redis unavailable: %s", exc)
        return 1
    finally:
        await redis.close()
        await supabase.close()


def main() -> None:
    """Entry point."""
    args = parse_args()
    exit_code = asyncio.run(run(args))
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
