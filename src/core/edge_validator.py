"""Edge Validator — main observation loop.

Orchestrates the full edge validation pipeline:
    1. Connect to all infrastructure (Redis, Supabase, Telegram)
    2. Start Polymarket price polling loop
    3. Connect to Binance WebSocket
    4. On every Binance price update:
           - Compute edge signals for all monitored contracts
           - Log observations to Supabase (async, non-blocking)
           - Print significant edges to console
           - Increment Redis counters
    5. Send daily summary at configured UTC hour
    6. Shut down cleanly on SIGINT/SIGTERM

Key design rule: Supabase/Redis failures NEVER stop the observation loop.
If logging fails, observations continue; data is buffered locally as backup.
"""

import asyncio
import contextlib
import logging
import time
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Coroutine

from src.alerts.telegram import AlertLevel, TelegramAlerter
from src.config.settings import Settings
from src.core.signal_engine import ContractSpec, EdgeSignal, SignalEngine
from src.exchanges.binance import BinanceFeed, BinancePriceUpdate
from src.exchanges.market_discovery import (
    ROTATION_BUFFER_S,
    discover_btc_contracts,
    seconds_until_next_5m_boundary,
)
from src.exchanges.polymarket import ContractPrice, PolymarketFeed
from src.storage.redis_client import RedisClient, RedisUnavailableError
from src.storage.supabase_client import SupabaseClient, SupabaseUnavailableError

logger = logging.getLogger(__name__)

# Redis keys (follows CLAUDE.md naming convention)
_REDIS_SESSION_ID = "edge_validator:session_id"
_REDIS_EDGES_TODAY = "edge_validator:edges_today"
_REDIS_STATUS = "edge_validator:status"
_REDIS_HEARTBEAT_BINANCE = "heartbeat:binance"

# Console format for detected edges
_EDGE_FMT = (
    "[{ts}] EDGE DETECTED | BTC: ${price:,.0f} | True: {true:.0%} | "
    "Market: {market:.0%} | Edge: {edge:.0%} | Dir: {direction} | Age: {age}ms"
)
_BELOW_FMT = (
    "[{ts}] edge below threshold | BTC: ${price:,.0f} | "
    "True: {true:.0%} | Market: {market:.0%} | Edge: {edge:.0%}"
)

# Insert SQL for edge_observations
_INSERT_OBSERVATION = """
INSERT INTO edge_observations (
    timestamp, observation_id, session_id,
    market_id, market_question, resolution_time, time_to_resolution_minutes,
    binance_price, binance_timestamp_ms, binance_received_ms,
    poly_best_bid, poly_best_ask, poly_mid_price, poly_fetched_at_ms,
    true_prob, market_prob, edge_size, edge_direction, above_min_threshold,
    binance_receive_latency_ms, polymarket_fetch_latency_ms, total_observation_latency_ms
) VALUES (
    $1, $2, $3,
    $4, $5, $6, $7,
    $8, $9, $10,
    $11, $12, $13, $14,
    $15, $16, $17, $18, $19,
    $20, $21, $22
)
ON CONFLICT (observation_id) DO NOTHING;
"""


class EdgeValidator:
    """Observes and logs price edges between Binance and Polymarket.

    Not a trader — purely observes, measures, and logs. Entry point
    is run() which blocks until shutdown.

    Example:
        validator = EdgeValidator(settings=settings, contracts=specs)
        await validator.run()
    """

    def __init__(self, settings: Settings, contracts: list[ContractSpec]) -> None:
        """Initialise with settings and the contracts to monitor.

        Args:
            settings: Application configuration (loaded from environment).
            contracts: List of ContractSpec objects to evaluate on each tick.
        """
        self._settings = settings
        self._contracts = contracts
        self._session_id = f"session_{uuid.uuid4().hex[:12]}"

        self._redis = RedisClient(url=settings.redis_url)
        self._supabase = SupabaseClient(dsn=settings.database_url)
        self._telegram = TelegramAlerter(
            token=settings.telegram_bot_token,
            chat_id=settings.telegram_chat_id,
        )

        token_ids = [c.token_id for c in contracts]
        self._poly_feed = PolymarketFeed(
            token_ids=token_ids,
            poll_interval_ms=settings.polymarket_poll_interval_ms,
            clob_base_url=settings.polymarket_clob_url,
            stale_alert_s=settings.polymarket_stale_price_alert_s,
            stale_drop_s=settings.polymarket_stale_price_max_s,
        )
        self._binance_feed = BinanceFeed(
            symbol=settings.target_symbols[0],
            on_price_update=self._on_price_update,
            ws_base_url=settings.binance_ws_url,
            max_reconnect_attempts=settings.reconnect_max_attempts,
            heartbeat_timeout_s=settings.heartbeat_timeout_s,
        )
        self._signal_engine = SignalEngine(
            contracts=contracts,
            min_edge_threshold=settings.edge_min_threshold,
            observation_log_threshold=settings.observation_log_threshold,
            volatility=settings.btc_volatility,
        )

        self._start_time = 0.0
        self._pending_logs: list[Coroutine[Any, Any, None]] = []

    async def run(self) -> None:
        """Start all components and run until shutdown signal.

        Handles startup, main loop, and clean shutdown sequentially.
        """
        self._start_time = time.monotonic()
        logger.info("Edge Validator starting", extra={"session_id": self._session_id})

        await self._startup()
        try:
            await self._run_loops()
        finally:
            await self._shutdown()

    async def _startup(self) -> None:
        """Connect to all infrastructure and send startup alert.

        Redis and Supabase failures are logged but do not abort startup —
        the observation loop can run without them (degraded mode).
        """
        await self._connect_redis()
        await self._connect_supabase()
        await self._telegram.send(
            f"Edge Validator starting | session={self._session_id}",
            AlertLevel.INFO,
        )
        logger.info("Startup complete", extra={"session_id": self._session_id})

    async def _connect_redis(self) -> None:
        """Attempt Redis connection; warn but continue if unavailable."""
        if not self._settings.redis_url:
            logger.warning("REDIS_URL not set — running without Redis")
            return
        try:
            await self._redis.connect()
            await self._redis.set(_REDIS_SESSION_ID, self._session_id)
            await self._redis.set(_REDIS_STATUS, "running")
        except RedisUnavailableError as exc:
            logger.warning(
                "Redis unavailable at startup — continuing without it",
                extra={"error": str(exc)},
            )

    async def _connect_supabase(self) -> None:
        """Attempt Supabase connection; warn but continue if unavailable."""
        if not self._settings.database_url:
            logger.warning("DATABASE_URL not set — observations will not be persisted")
            return
        try:
            await self._supabase.connect()
        except SupabaseUnavailableError as exc:
            logger.warning(
                "Supabase unavailable at startup — observations will not be persisted",
                extra={"error": str(exc)},
            )

    async def _run_loops(self) -> None:
        """Launch Polymarket polling, Binance WebSocket, and rotation task."""
        await self._poly_feed.start()
        rotation_task = asyncio.create_task(self._rotation_loop(), name="contract-rotation")
        try:
            await self._binance_feed.start()
        finally:
            rotation_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await rotation_task
            await self._poly_feed.stop()

    async def _rotation_loop(self) -> None:
        """Re-discover contracts at each 5-minute window boundary.

        Sleeps until the next 5m boundary plus a small buffer (to allow
        the Gamma API time to index the new market), then re-discovers and
        hot-swaps contracts without restarting any feed.
        """
        while True:
            sleep_s = seconds_until_next_5m_boundary() + ROTATION_BUFFER_S
            logger.debug("Next contract rotation in %.0fs", sleep_s)
            await asyncio.sleep(sleep_s)
            await self._rotate_contracts()

    async def _rotate_contracts(self) -> None:
        """Fetch new period contracts and hot-swap them into all components.

        On failure the existing contract set is kept so observations
        continue uninterrupted until the next rotation attempt.
        """
        logger.info("Rotating contracts to new period window")
        try:
            new_contracts = await discover_btc_contracts(
                gamma_base_url=self._settings.gamma_api_url,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("Contract rotation failed", extra={"error": str(exc)})
            return

        if not new_contracts:
            logger.warning("Rotation: no new contracts found, keeping current set")
            return

        self._contracts = new_contracts
        token_ids = [c.token_id for c in new_contracts]
        self._poly_feed.update_token_ids(token_ids)
        self._signal_engine.update_contracts(new_contracts)
        logger.info("Contracts rotated", extra={"count": len(new_contracts)})

    async def _on_price_update(self, update: BinancePriceUpdate) -> None:
        """Handle a single Binance price update.

        Called on every trade message. Computes signals, prints to console,
        and fires-and-forgets the Supabase log write.

        Args:
            update: Incoming BinancePriceUpdate from Binance WebSocket.
        """
        now_ms = int(time.time() * 1000)

        await self._update_heartbeat(update.exchange_timestamp_ms)

        market_prices = self._collect_market_prices()
        if not market_prices:
            return

        signals = self._signal_engine.process_price(
            price=update.price,
            exchange_timestamp_ms=update.exchange_timestamp_ms,
            received_at_ms=update.received_at_ms,
            market_prices=market_prices,
            now_ms=now_ms,
        )

        for signal in signals:
            self._print_signal(signal, update)
            asyncio.create_task(
                self._log_observation(signal, update, now_ms),
                name=f"log-{signal.token_id[:8]}",
            )
            if signal.above_min_threshold:
                asyncio.create_task(
                    self._increment_edge_counter(),
                    name="edge-counter",
                )

    def _collect_market_prices(self) -> dict[str, float]:
        """Collect current mid-prices from the Polymarket cache.

        Returns:
            Dict of token_id → mid_price for tokens with fresh prices.
        """
        prices: dict[str, float] = {}
        for spec in self._contracts:
            cached: ContractPrice | None = self._poly_feed.get_price(spec.token_id)
            if cached is not None:
                prices[spec.token_id] = cached.mid_price
        return prices

    def _print_signal(self, signal: EdgeSignal, update: BinancePriceUpdate) -> None:
        """Print the signal to stdout in the spec-defined console format.

        Args:
            signal: Computed edge signal.
            update: Original Binance price update (for receive timestamp).
        """
        dt = datetime.fromtimestamp(update.received_at_ms / 1000, tz=UTC)
        ts = dt.strftime("%H:%M:%S.%f")[:-3]
        if signal.above_min_threshold:
            msg = _EDGE_FMT.format(
                ts=ts,
                price=signal.binance_price,
                true=signal.true_prob,
                market=signal.market_prob,
                edge=signal.edge_size,
                direction=signal.edge_direction,
                age=signal.total_latency_ms,
            )
        else:
            msg = _BELOW_FMT.format(
                ts=ts,
                price=signal.binance_price,
                true=signal.true_prob,
                market=signal.market_prob,
                edge=signal.edge_size,
            )
        print(msg)  # noqa: T201 — intentional console output for observation mode

    async def _log_observation(
        self,
        signal: EdgeSignal,
        update: BinancePriceUpdate,
        now_ms: int,
    ) -> None:
        """Persist an edge observation record to Supabase.

        Failures are logged but never propagated — the observation loop
        must never stop because of a storage failure.

        Args:
            signal: Computed edge signal to log.
            update: Binance price update that triggered the signal.
            now_ms: Current timestamp in milliseconds.
        """
        observation_id = f"obs_{uuid.uuid4().hex}"
        cached = self._poly_feed.get_price(signal.token_id)
        if cached is None:
            return

        spec = next((c for c in self._contracts if c.token_id == signal.token_id), None)
        if spec is None:
            return

        time_to_res = (spec.resolution_timestamp_ms - now_ms) / 60_000.0
        poly_latency_ms = now_ms - cached.fetched_at_ms

        resolution_dt: datetime | None = None
        if spec.resolution_time_iso:
            with contextlib.suppress(ValueError, AttributeError):
                resolution_dt = datetime.fromisoformat(
                    spec.resolution_time_iso.replace("Z", "+00:00")
                )

        try:
            await self._supabase.execute(
                _INSERT_OBSERVATION,
                datetime.fromtimestamp(now_ms / 1000, tz=UTC),  # $1 timestamp
                observation_id,  # $2
                self._session_id,  # $3
                signal.market_id,  # $4
                spec.market_question,  # $5
                resolution_dt,  # $6 — datetime or None (asyncpg requires datetime, not str)
                round(time_to_res, 2),  # $7
                signal.binance_price,  # $8
                signal.binance_timestamp_ms,  # $9
                update.received_at_ms,  # $10
                cached.best_bid,  # $11
                cached.best_ask,  # $12
                cached.mid_price,  # $13
                cached.fetched_at_ms,  # $14
                signal.true_prob,  # $15
                signal.market_prob,  # $16
                signal.edge_size,  # $17
                signal.edge_direction,  # $18
                signal.above_min_threshold,  # $19
                update.receive_latency_ms,  # $20
                poly_latency_ms,  # $21
                signal.total_latency_ms,  # $22
            )
        except SupabaseUnavailableError as exc:
            logger.error(
                "Failed to log edge observation",
                extra={"observation_id": observation_id, "error": str(exc), "error_type": type(exc).__name__},
            )
            self._buffer_locally(observation_id, signal, update, now_ms)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "Unexpected error in _log_observation — write dropped",
                extra={"observation_id": observation_id, "error": str(exc), "error_type": type(exc).__name__},
            )
            self._buffer_locally(observation_id, signal, update, now_ms)

    def _buffer_locally(
        self,
        observation_id: str,
        signal: EdgeSignal,
        update: BinancePriceUpdate,
        now_ms: int,
    ) -> None:
        """Write observation to local file as fallback when Supabase is down.

        Args:
            observation_id: Unique ID for this observation.
            signal: Edge signal to buffer.
            update: Binance price update.
            now_ms: Current timestamp in milliseconds.
        """
        if not self._settings.edge_validator_log_to_file:
            return
        try:
            import json  # noqa: PLC0415
            from pathlib import Path  # noqa: PLC0415

            log_path = Path("edge_observations_backup.jsonl")
            record = {
                "observation_id": observation_id,
                "timestamp_ms": now_ms,
                "session_id": self._session_id,
                "token_id": signal.token_id,
                "binance_price": signal.binance_price,
                "true_prob": signal.true_prob,
                "market_prob": signal.market_prob,
                "edge_size": signal.edge_size,
                "edge_direction": signal.edge_direction,
            }
            with log_path.open("a") as f:
                f.write(json.dumps(record) + "\n")
        except OSError as exc:
            logger.error("Local buffer write failed", extra={"error": str(exc)})

    async def _update_heartbeat(self, exchange_timestamp_ms: int) -> None:
        """Update the Binance heartbeat key in Redis.

        Args:
            exchange_timestamp_ms: Exchange timestamp of the latest message.
        """
        with contextlib.suppress(RedisUnavailableError):
            await self._redis.set(_REDIS_HEARTBEAT_BINANCE, str(exchange_timestamp_ms))

    async def _increment_edge_counter(self) -> None:
        """Atomically increment today's edge counter in Redis."""
        with contextlib.suppress(RedisUnavailableError):
            await self._redis.increment(_REDIS_EDGES_TODAY)

    async def _shutdown(self) -> None:
        """Flush pending writes, send summary, and close all connections."""
        logger.info("Edge Validator shutting down...")
        runtime_s = time.monotonic() - self._start_time
        runtime_min = runtime_s / 60.0

        await self._send_session_summary(runtime_min)

        with contextlib.suppress(RedisUnavailableError):
            await self._redis.set(_REDIS_STATUS, "stopped")
            await self._redis.close()

        with contextlib.suppress(SupabaseUnavailableError):
            await self._supabase.close()

        logger.info(
            "Edge Validator stopped",
            extra={"session_id": self._session_id, "runtime_minutes": round(runtime_min, 1)},
        )

    async def _send_session_summary(self, runtime_min: float) -> None:
        """Query Supabase and send a Telegram session summary.

        Args:
            runtime_min: How long the session ran in minutes.
        """
        edges_today = await self._get_edges_today_count()
        h = int(runtime_min // 60)
        m = int(runtime_min % 60)
        summary_lines = [
            f"Session: {self._session_id}",
            f"Runtime: {h}h {m}m",
            f"Edges detected (>={self._settings.edge_min_threshold:.0%}): {edges_today}",
        ]
        await self._telegram.send_daily_summary(summary_lines)

    async def _get_edges_today_count(self) -> int:
        """Read today's edge count from Redis.

        Returns:
            Integer count of edges above threshold detected this session.
        """
        try:
            val = await self._redis.get(_REDIS_EDGES_TODAY)
            return int(val) if val is not None else 0
        except (RedisUnavailableError, ValueError):
            return 0


def build_contracts_from_env(settings: Settings) -> list[ContractSpec]:
    """Build ContractSpec list from TARGET_MARKETS env var.

    Expects TARGET_MARKETS to be a comma-separated list of strings in the
    format: "{token_id}:{market_id}:{strike_price}:{resolution_ms}:{question}"

    Args:
        settings: Application settings containing target_markets.

    Returns:
        List of ContractSpec objects to monitor, or empty list if none set.
    """
    specs: list[ContractSpec] = []
    for entry in settings.target_markets:
        try:
            parts = entry.split(":", 4)
            token_id, market_id, strike_str, res_ms_str, question = parts
            specs.append(
                ContractSpec(
                    token_id=token_id,
                    market_id=market_id,
                    market_question=question,
                    strike_price=float(strike_str),
                    resolution_time_iso="",
                    resolution_timestamp_ms=int(res_ms_str),
                )
            )
        except (ValueError, IndexError) as exc:
            logger.error(
                "Failed to parse TARGET_MARKETS entry",
                extra={"entry": entry, "error": str(exc)},
            )
    return specs


async def discover_and_build_contracts(settings: Settings) -> list[ContractSpec]:
    """Return contracts from TARGET_MARKETS, or auto-discover via Gamma API.

    If TARGET_MARKETS is set in the environment, parses those entries
    directly (fast path, no network call). If TARGET_MARKETS is empty,
    queries the Gamma API to find active BTC price contracts with short
    resolution times (up to discovery_max_resolution_hours).

    Args:
        settings: Application settings.

    Returns:
        List of ContractSpec objects to monitor. Empty list means the
        validator will run but produce no observations.
    """
    if settings.target_markets:
        logger.info(
            "Using TARGET_MARKETS from environment",
            extra={"count": len(settings.target_markets)},
        )
        return build_contracts_from_env(settings)

    logger.info(
        "TARGET_MARKETS not set — querying Gamma API for active BTC contracts",
        extra={"gamma_url": settings.gamma_api_url},
    )
    contracts = await discover_btc_contracts(gamma_base_url=settings.gamma_api_url)
    if not contracts:
        logger.warning(
            "Auto-discovery found no contracts. "
            "Set TARGET_MARKETS in .env to monitor specific contracts."
        )
    return contracts
