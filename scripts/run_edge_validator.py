"""Entry point for the Edge Validator.

Starts the observation-only mode that watches Binance price feeds and
Polymarket contract prices, computes edges, logs all observations to
Supabase, and sends a Telegram summary on shutdown.

Does NOT trade. Purpose is to confirm that a latency arbitrage edge
exists before building the full trading infrastructure.

Usage:
    python scripts/run_edge_validator.py

Required environment variables (see .env.example):
    DATABASE_URL            — Supabase PostgreSQL DSN
    REDIS_URL               — Upstash Redis URL
    TELEGRAM_BOT_TOKEN      — Telegram bot token
    TELEGRAM_CHAT_ID        — Telegram chat/channel ID

Optional:
    TARGET_MARKETS          — Comma-separated list of contracts to monitor
                              Format per entry:
                              {token_id}:{market_id}:{strike}:{resolution_ms}:{question}
    EDGE_MIN_THRESHOLD      — Minimum edge to highlight (default 0.03)
    OBSERVATION_LOG_THRESHOLD — Minimum edge to log (default 0.01)
    BTC_VOLATILITY          — Volatility estimate (default 0.02)
    POLYMARKET_POLL_INTERVAL_MS — Poll interval in ms (default 500)

Graceful shutdown: Ctrl+C sends SIGINT → validator sends session summary
to Telegram and closes all connections cleanly before exiting.
"""

import asyncio
import contextlib
import logging
import os
import signal
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")

# Allow imports from project root regardless of working directory
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.config.settings import get_settings
from src.core.edge_validator import EdgeValidator, discover_and_build_contracts

_LOG_FORMAT = "%(asctime)s.%(msecs)03d  %(levelname)-8s  %(name)s  %(message)s"
_LOG_DATE_FMT = "%H:%M:%S"


def _configure_logging(level: str) -> None:
    """Set up root logger with a clean console format.

    Args:
        level: Log level string, e.g. "INFO" or "DEBUG".
    """
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format=_LOG_FORMAT,
        datefmt=_LOG_DATE_FMT,
        stream=sys.stdout,
    )
    # Silence noisy third-party loggers
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    logging.getLogger("asyncio").setLevel(logging.WARNING)


def _install_signal_handlers(loop: asyncio.AbstractEventLoop, stop_event: asyncio.Event) -> None:
    """Register SIGINT and SIGTERM handlers to trigger a clean shutdown.

    Uses loop.add_signal_handler on Unix; falls back to signal.signal on Windows
    (which does not support the asyncio signal API).

    Args:
        loop: The running event loop.
        stop_event: Event that the validator waits on; set to begin shutdown.
    """
    if sys.platform == "win32":
        # Windows: use the stdlib signal module; SIGTERM is not available on Windows
        signal.signal(signal.SIGINT, lambda *_: loop.call_soon_threadsafe(stop_event.set))
    else:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, lambda: stop_event.set())


async def _run(stop_event: asyncio.Event) -> None:
    """Load settings, build contracts, and run the edge validator.

    Exits when the Binance feed ends or stop_event is set.

    Args:
        stop_event: Asyncio event set by signal handlers to initiate shutdown.
    """
    settings = get_settings()
    _configure_logging(settings.log_level)

    logger = logging.getLogger(__name__)
    logger.info("Loading settings and building contract list...")

    contracts = await discover_and_build_contracts(settings)
    if not contracts:
        logger.warning(
            "No contracts to monitor. "
            "Set TARGET_MARKETS in .env or ensure Gamma API returns active BTC markets."
        )

    validator = EdgeValidator(settings=settings, contracts=contracts)

    # Run validator and stop_event waiter concurrently;
    # whichever finishes first cancels the other.
    validator_task = asyncio.create_task(validator.run(), name="edge-validator")
    stop_task = asyncio.create_task(stop_event.wait(), name="stop-waiter")

    done, pending = await asyncio.wait(
        {validator_task, stop_task},
        return_when=asyncio.FIRST_COMPLETED,
    )

    for task in pending:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    # Re-raise any exception from the validator task
    for task in done:
        exc = task.exception()
        if exc is not None and task is validator_task:
            logger.error("Edge validator exited with error", exc_info=exc)
            raise exc


def main() -> None:
    """Parse environment, set up event loop, and run the edge validator.

    Exits with code 0 on clean shutdown, 1 on unhandled error.
    """
    # Bootstrap minimal logging before settings are loaded
    logging.basicConfig(level=logging.INFO, format=_LOG_FORMAT, datefmt=_LOG_DATE_FMT)
    logger = logging.getLogger(__name__)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    stop_event = asyncio.Event()

    _install_signal_handlers(loop, stop_event)

    try:
        loop.run_until_complete(_run(stop_event))
        logger.info("Edge Validator exited cleanly.")
        sys.exit(0)
    except KeyboardInterrupt:
        logger.info("Keyboard interrupt received — exiting.")
        sys.exit(0)
    except Exception as exc:
        logger.error("Edge Validator crashed: %s", exc, exc_info=True)
        sys.exit(1)
    finally:
        loop.close()


if __name__ == "__main__":
    main()
