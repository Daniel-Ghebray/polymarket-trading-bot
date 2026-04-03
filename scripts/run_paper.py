"""Paper Trading Bot — Entry Point.

Starts the paper trading engine with all six safety systems wired together.
Orders are simulated (instant fill at current Polymarket mid-price) while every
safety system — circuit breaker, position sizing, rate limiting, order state,
reconnection, and rich logging — runs against real market data.

Usage:
    python scripts/run_paper.py

Required environment variables (see .env.example):
    DATABASE_URL            — Supabase PostgreSQL DSN
    REDIS_URL               — Upstash Redis URL
    TELEGRAM_BOT_TOKEN      — Telegram bot token
    TELEGRAM_CHAT_ID        — Telegram chat/channel ID

Optional:
    TARGET_MARKETS          — Comma-separated list of contracts to monitor
                              Format per entry:
                              {token_id}:{market_id}:{strike}:{resolution_ms}:{question}
    PT_ENABLED              — Set to "false" to prevent startup (default true)
    PT_TAKER_FEE            — Taker fee fraction (default 0.072)
    STARTING_CAPITAL        — Paper capital for sizing (default 5000)

Graceful shutdown: Ctrl+C → engine resolves open positions, sends session
summary via Telegram, and closes all connections before exiting.
"""

import asyncio
import contextlib
import logging
import os
import signal
import sys
import uuid
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")

# Allow imports from project root regardless of working directory
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.alerts.telegram import TelegramAlerter
from src.config.settings import get_settings
from src.core.edge_validator import discover_and_build_contracts
from src.core.paper_trading import PaperTradingEngine
from src.safety.circuit_breaker import CircuitBreaker
from src.safety.order_state import OrderManager
from src.safety.position_sizer import PositionSizer
from src.safety.rate_limiter import RateLimiter
from src.safety.reconnection import ReconnectionManager
from src.storage.redis_client import RedisClient
from src.storage.supabase_client import SupabaseClient
from src.storage.trade_logger import TradeLogger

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
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    logging.getLogger("asyncio").setLevel(logging.WARNING)


def _install_signal_handlers(
    loop: asyncio.AbstractEventLoop, stop_event: asyncio.Event
) -> None:
    """Register SIGINT and SIGTERM handlers for a clean shutdown.

    Args:
        loop: The running event loop.
        stop_event: Set this event to begin engine shutdown.
    """
    if sys.platform == "win32":
        signal.signal(signal.SIGINT, lambda *_: loop.call_soon_threadsafe(stop_event.set))
    else:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, lambda: stop_event.set())


async def _run(stop_event: asyncio.Event) -> None:
    """Load settings, build all components, and run the paper trading engine.

    Args:
        stop_event: Asyncio event that triggers graceful shutdown when set.
    """
    settings = get_settings()
    _configure_logging(settings.log_level)

    logger = logging.getLogger(__name__)

    if not settings.pt_enabled:
        logger.error("PT_ENABLED=false — set PT_ENABLED=true to start paper trading")
        return

    session_id = f"paper_{uuid.uuid4().hex[:12]}"
    logger.info("Paper Trading Bot initialising | session=%s", session_id)

    # Infrastructure clients
    redis = RedisClient(url=settings.redis_url)
    await redis.connect()
    supabase = SupabaseClient(dsn=settings.database_url)
    await supabase.connect()
    telegram = TelegramAlerter(
        token=settings.telegram_bot_token,
        chat_id=settings.telegram_chat_id,
    )

    # Six safety systems — all share the same session_id
    cb = CircuitBreaker(
        redis=redis,
        telegram=telegram,
        supabase=supabase,
        settings=settings,
        session_id=session_id,
    )
    ps = PositionSizer(
        redis_client=redis,
        telegram=telegram,
        settings=settings,
    )
    rl = RateLimiter(
        redis_client=redis,
        telegram=telegram,
        settings=settings,
    )
    om = OrderManager(
        redis=redis,
        supabase=supabase,
        telegram=telegram,
        settings=settings,
        session_id=session_id,
    )
    tl = TradeLogger(
        supabase_client=supabase,
        settings=settings,
    )
    rc = ReconnectionManager(
        redis_client=redis,
        supabase_client=supabase,
        telegram=telegram,
        settings=settings,
        session_id=session_id,
    )

    # Contract discovery
    contracts = await discover_and_build_contracts(settings)
    if not contracts:
        logger.warning(
            "No contracts to trade. Bot will run but place no orders until "
            "contracts are found on the next rotation. Set TARGET_MARKETS in .env "
            "to monitor specific contracts."
        )

    engine = PaperTradingEngine(
        settings=settings,
        contracts=contracts,
        circuit_breaker=cb,
        position_sizer=ps,
        rate_limiter=rl,
        order_manager=om,
        trade_logger=tl,
        reconnection_manager=rc,
        telegram=telegram,
        session_id=session_id,
    )

    engine_task = asyncio.create_task(engine.start(), name="paper-trader")
    stop_task = asyncio.create_task(stop_event.wait(), name="stop-waiter")

    done, pending = await asyncio.wait(
        {engine_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
    )

    # Signal stop to the engine before cancelling tasks
    await engine.stop()

    for task in pending:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    for task in done:
        exc = task.exception()
        if exc is not None and task is engine_task:
            logger.error("Paper Trading Engine crashed", exc_info=exc)
            raise exc


def main() -> None:
    """Parse environment, set up event loop, and run the paper trading engine.

    Exits with code 0 on clean shutdown, 1 on unhandled error.
    """
    logging.basicConfig(level=logging.INFO, format=_LOG_FORMAT, datefmt=_LOG_DATE_FMT)
    logger = logging.getLogger(__name__)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    stop_event = asyncio.Event()

    _install_signal_handlers(loop, stop_event)

    try:
        loop.run_until_complete(_run(stop_event))
        logger.info("Paper Trading Bot exited cleanly.")
        sys.exit(0)
    except KeyboardInterrupt:
        logger.info("Keyboard interrupt received — exiting.")
        sys.exit(0)
    except Exception as exc:
        logger.error("Paper Trading Bot crashed: %s", exc, exc_info=True)
        sys.exit(1)
    finally:
        loop.close()


if __name__ == "__main__":
    main()
