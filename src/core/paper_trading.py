"""Paper Trading Engine — orchestrates all six safety systems into a live loop.

Uses real Binance + Polymarket price data with every safety system running
for real. Orders are simulated (instant fill at current Polymarket mid-price)
rather than submitted to the blockchain. This lets us validate the complete
system — including circuit breaker, position sizing, rate limiting, order
state machine, reconnection, and rich logging — before risking any capital.

Architecture follows the EdgeValidator pattern: BinanceFeed callbacks drive the
main loop, Polymarket is polled in the background, and the SignalEngine converts
price updates into EdgeSignals.

Spec: docs/specs/paper-trading.md
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from src.alerts.telegram import AlertLevel
from src.core.signal_engine import ContractSpec, EdgeSignal, SignalEngine
from src.exchanges.binance import BinanceFeed, BinancePriceUpdate
from src.exchanges.market_discovery import (
    ROTATION_BUFFER_S,
    discover_btc_contracts,
    seconds_until_next_5m_boundary,
)
from src.exchanges.polymarket import ContractPrice, PolymarketFeed
from src.safety.order_state import DuplicateOrderError, OrderManager, OrderState
from src.storage.redis_client import RedisUnavailableError
from src.storage.trade_logger import (
    ExecutionContext,
    MarketContext,
    OrderContext,
    OutcomeContext,
    SafetySnapshot,
    SignalContext,
    TradeLogger,
)

if TYPE_CHECKING:
    from src.alerts.telegram import TelegramAlerter
    from src.config.settings import Settings
    from src.safety.circuit_breaker import CircuitBreaker
    from src.safety.position_sizer import PositionSizer, PositionSizeResult
    from src.safety.rate_limiter import RateLimiter
    from src.safety.reconnection import ReconnectionManager

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class PaperPosition:
    """An open simulated position awaiting contract resolution.

    Attributes:
        order_id: Unique ID of the simulated order.
        market_id: Polymarket market condition ID.
        slug: Market slug for display purposes.
        side: "YES" or "NO" — which outcome we bought.
        shares: Number of shares purchased.
        entry_price: Price paid per share (Polymarket mid-price at fill).
        size_usd: Total position value in USD.
        opened_at: ISO-8601 timestamp when the position was opened.
        resolution_time: UTC datetime when this contract expires.
        strike_price: BTC opening price for this period (resolution threshold).
        signal_edge: Edge at signal detection (for outcome analysis).
        session_id: Session that created this position.
    """

    order_id: str
    market_id: str
    slug: str
    side: str  # "YES" | "NO"
    shares: int
    entry_price: float
    size_usd: float
    opened_at: str  # ISO timestamp
    resolution_time: datetime
    strike_price: float
    signal_edge: float
    session_id: str


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class PaperTradingEngine:
    """Runs the complete trading loop in paper mode.

    Wires together all six safety systems and the full signal pipeline.
    Creates BinanceFeed, PolymarketFeed, and SignalEngine internally
    (following the EdgeValidator pattern) so the callback chain is clean.

    All safety systems are injected — they are pre-constructed by run_paper.py
    so they can be independently tested and monitored.

    Example:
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
        )
        await engine.start()
    """

    def __init__(
        self,
        settings: Settings,
        contracts: list[ContractSpec],
        circuit_breaker: CircuitBreaker,
        position_sizer: PositionSizer,
        rate_limiter: RateLimiter,
        order_manager: OrderManager,
        trade_logger: TradeLogger,
        reconnection_manager: ReconnectionManager,
        telegram: TelegramAlerter,
        session_id: str | None = None,
    ) -> None:
        """Initialise the engine and build internal feed + signal objects.

        Args:
            settings: Full application configuration (PT_ settings used here).
            contracts: Initial set of ContractSpecs to monitor.
            circuit_breaker: Initialised CircuitBreaker (Concern 6).
            position_sizer: Initialised PositionSizer (Concern 5).
            rate_limiter: Initialised RateLimiter (Concern 2).
            order_manager: Initialised OrderManager (Concern 8).
            trade_logger: Initialised TradeLogger (Concern 12).
            reconnection_manager: Initialised ReconnectionManager (Concern 4).
            telegram: TelegramAlerter for trade and session alerts.
            session_id: Override session ID (auto-generated if None).
        """
        self._settings = settings
        self._contracts = contracts
        self._cb = circuit_breaker
        self._ps = position_sizer
        self._rl = rate_limiter
        self._om = order_manager
        self._tl = trade_logger
        self._rc = reconnection_manager
        self._telegram = telegram

        self._session_id = session_id or f"paper_{uuid.uuid4().hex[:12]}"
        self._active_positions: dict[str, PaperPosition] = {}
        # Markets currently being processed by a concurrent _on_signal task.
        # Updated without an intervening await so the GIL guarantees atomicity.
        # Prevents duplicate positions when multiple asyncio tasks all pass the
        # _active_positions check before any of them writes to it.
        self._pending_markets: set[str] = set()
        self._last_binance_price: float = 0.0
        self._start_time: float = 0.0
        self._running: bool = False
        self._last_price_at: float = 0.0
        self._binance_task: asyncio.Task[None] | None = None

        # Session-level stats (also queryable for dashboard)
        self._total_trades: int = 0
        self._total_wins: int = 0
        self._total_pnl: float = 0.0

        # Build internal feed + signal objects
        self._poly_feed = PolymarketFeed(
            token_ids=[c.token_id for c in contracts],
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
            min_edge_threshold=settings.min_edge_threshold,
            observation_log_threshold=settings.observation_log_threshold,
            volatility=settings.btc_volatility,
        )

        # Background task handles
        self._resolution_task: asyncio.Task[None] | None = None
        self._rotation_task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start all subsystems and the trading loop. Blocks until shutdown."""
        self._start_time = time.monotonic()
        self._running = True
        logger.info("Paper Trading Engine starting", extra={"session_id": self._session_id})
        await self._startup()
        try:
            await self._run_loops()
        finally:
            await self._shutdown()

    async def stop(self) -> None:
        """Signal a graceful shutdown. Trading loop exits after current tick."""
        self._running = False

    async def get_status(self) -> dict[str, Any]:
        """Return current engine status for the dashboard.

        Returns:
            Dict with session_id, running, open_positions, total_trades,
            total_wins, total_pnl_usd, win_rate, uptime_seconds.
        """
        win_rate = self._total_wins / self._total_trades if self._total_trades > 0 else 0.0
        return {
            "session_id": self._session_id,
            "running": self._running,
            "open_positions": len(self._active_positions),
            "total_trades": self._total_trades,
            "total_wins": self._total_wins,
            "total_pnl_usd": round(self._total_pnl, 4),
            "win_rate": round(win_rate, 4),
            "uptime_seconds": round(time.monotonic() - self._start_time, 1),
        }

    # ------------------------------------------------------------------
    # Startup / shutdown
    # ------------------------------------------------------------------

    async def _startup(self) -> None:
        """Register feeds with reconnection manager and send startup alert."""
        # Clear all cb:* and pos:* Redis state so every session starts clean.
        # This runs before any feed connects or trade is recorded, ensuring
        # breakers start open and exposure starts at zero regardless of how
        # the previous session ended.
        await self._cb.clear_state()
        await self._ps.clear_state()
        logger.info("Session Redis state cleared", extra={"session_id": self._session_id})

        from src.safety.reconnection import FeedConfig

        async def _validate_binance() -> bool:
            return (time.time() - self._last_price_at) < 15.0

        async def _reconnect_binance() -> bool:
            if self._binance_task is None or self._binance_task.done():
                logger.warning(
                    "BinanceFeed task dead — restarting", extra={"feed": "binance_btc"}
                )
                self._binance_task = asyncio.create_task(
                    self._binance_feed.start(), name="binance-feed"
                )
            return True

        async def _noop() -> bool:
            return True

        self._rc.register_feed(
            FeedConfig(
                name="binance_btc",
                heartbeat_timeout_s=self._settings.heartbeat_timeout_s,
                reconnect_callback=_reconnect_binance,
                validate_callback=_validate_binance,
                max_reconnect_attempts=self._settings.reconnect_max_attempts,
            )
        )
        self._rc.register_feed(
            FeedConfig(
                name="polymarket_prices",
                heartbeat_timeout_s=self._settings.rc_default_heartbeat_timeout_s * 2,
                reconnect_callback=_noop,
                validate_callback=_noop,
                max_reconnect_attempts=self._settings.rc_max_reconnect_attempts,
            )
        )
        await self._rc.start_monitoring()

        await self._telegram.send(
            f"Paper Trading started | session={self._session_id} | "
            f"capital=${self._settings.starting_capital:,.0f}",
            AlertLevel.INFO,
        )
        logger.info("Paper Trading startup complete", extra={"session_id": self._session_id})

    async def _run_loops(self) -> None:
        """Start background tasks and Binance feed. Blocks until Binance exits."""
        await self._poly_feed.start()
        self._resolution_task = asyncio.create_task(
            self._resolution_monitor(), name="resolution-monitor"
        )
        self._rotation_task = asyncio.create_task(self._rotation_loop(), name="contract-rotation")
        self._binance_task = asyncio.create_task(
            self._binance_feed.start(), name="binance-feed"
        )
        try:
            await self._binance_task
        finally:
            for task in (self._resolution_task, self._rotation_task, self._binance_task):
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            await self._poly_feed.stop()

    async def _shutdown(self) -> None:
        """Force-resolve open positions, send session summary, stop monitoring."""
        logger.info("Paper Trading shutting down...", extra={"session_id": self._session_id})

        for position in list(self._active_positions.values()):
            await self._resolve_position(position)

        await self._rc.stop_monitoring()

        win_rate_pct = (self._total_wins / self._total_trades * 100) if self._total_trades else 0.0
        await self._telegram.send(
            f"Paper Trading stopped | trades={self._total_trades} | "
            f"P&L=${self._total_pnl:+.2f} | win_rate={win_rate_pct:.1f}%",
            AlertLevel.INFO,
        )
        logger.info(
            "Paper Trading stopped",
            extra={
                "session_id": self._session_id,
                "trades": self._total_trades,
                "total_pnl": self._total_pnl,
            },
        )

    # ------------------------------------------------------------------
    # Price update handler (main loop entry point)
    # ------------------------------------------------------------------

    async def _on_price_update(self, update: BinancePriceUpdate) -> None:
        """Handle every Binance price tick. Called on each WebSocket message.

        Updates the last known price, refreshes the Binance heartbeat, then
        runs the signal engine over all active contracts. Any signal above the
        trading threshold spawns an async task to run the safety gate.

        Args:
            update: New price update from the Binance WebSocket feed.
        """
        self._last_binance_price = update.price
        self._last_price_at = time.time()
        now_ms = int(time.time() * 1000)

        with contextlib.suppress(RedisUnavailableError):
            await self._rc.report_message("binance_btc")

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
            if signal.above_min_threshold:
                asyncio.create_task(
                    self._on_signal(signal, now_ms),
                    name=f"signal-{signal.token_id[:8]}",
                )

    def _collect_market_prices(self) -> dict[str, float]:
        """Collect current Polymarket mid-prices from the in-memory cache.

        Returns:
            Dict of token_id → mid_price for tokens with fresh data.
        """
        prices: dict[str, float] = {}
        for spec in self._contracts:
            cached: ContractPrice | None = self._poly_feed.get_price(spec.token_id)
            if cached is not None:
                prices[spec.token_id] = cached.mid_price
        return prices

    # ------------------------------------------------------------------
    # Signal handling
    # ------------------------------------------------------------------

    async def _on_signal(self, signal: EdgeSignal, now_ms: int) -> None:
        """Handle a single edge signal. Runs safety gate then simulates order.

        Called as a background task for each qualifying signal. Skips are
        logged automatically by _safety_gate.

        Args:
            signal: Edge signal above the min threshold.
            now_ms: Current timestamp in milliseconds (at signal detection).
        """
        spec = next((c for c in self._contracts if c.token_id == signal.token_id), None)
        if spec is None:
            return

        # Claim this market synchronously before any await. Two concurrent tasks
        # for the same market both read _active_positions as empty before either
        # writes to it — the GIL gives no protection across await points. Because
        # there is no await between the membership test and add(), only one task
        # can enter per market at a time.
        if spec.market_id in self._pending_markets:
            return
        self._pending_markets.add(spec.market_id)

        try:
            # All contracts discovered are UP-side tokens (see market_discovery.py).
            # UP signal → true_prob > market_prob → YES is underpriced → buy YES.
            # DOWN signal → true_prob < market_prob → NO is underpriced → buy NO.
            side = "YES" if signal.edge_direction == "UP" else "NO"
            entry_price = signal.market_prob if side == "YES" else (1.0 - signal.market_prob)
            detected_at = datetime.fromtimestamp(now_ms / 1000, tz=UTC).isoformat()

            allowed, _reason = await self._safety_gate(
                signal=signal,
                spec=spec,
                side=side,
                entry_price=entry_price,
                detected_at=detected_at,
                now_ms=now_ms,
            )
            if not allowed:
                return

            # Re-calculate position size for the order (gate has already approved it)
            size_result = await self._ps.calculate_position_size(
                edge=signal.edge_size,
                entry_price=entry_price,
                side=side,
            )
            if not size_result.allowed or size_result.shares == 0:
                return

            order_id = await self._simulate_order(
                signal=signal,
                spec=spec,
                side=side,
                entry_price=entry_price,
                size_result=size_result,
                detected_at=detected_at,
                signal_age_ms=float(now_ms - signal.binance_timestamp_ms),
                now_ms=now_ms,
            )
            if order_id:
                self._total_trades += 1
        finally:
            self._pending_markets.discard(spec.market_id)

    async def _safety_gate(
        self,
        signal: EdgeSignal,
        spec: ContractSpec,
        side: str,
        entry_price: float,
        detected_at: str,
        now_ms: int,
    ) -> tuple[bool, str]:
        """Run all safety checks in the order defined by the spec.

        Fail-fast: returns on the first block. The skip is logged before
        returning so callers do not need to log separately.

        Check order:
          a. Trading blackout hours
          b. Circuit breaker
          c. Edge threshold
          d. Duplicate order
          e. Position sizing
          f. Rate limiter
          g. Concurrent position cap

        Args:
            signal: Edge signal to evaluate.
            spec: Contract specification.
            side: Trade side ("YES" or "NO").
            entry_price: Price per share.
            detected_at: ISO timestamp of detection.
            now_ms: Current time in ms.

        Returns:
            (True, "") if all checks pass.
            (False, skip_reason) on first failure.
        """
        time_to_res = (spec.resolution_timestamp_ms - now_ms) / 60_000.0
        market_ctx = MarketContext(
            id=spec.market_id,
            type="crypto_price_5m",
            slug=spec.market_id,
            resolution_time=spec.resolution_time_iso,
            time_to_resolution_minutes=time_to_res,
        )
        signal_ctx = SignalContext(
            detected_at=detected_at,
            signal_age_ms=float(now_ms - signal.binance_timestamp_ms),
            binance_price=signal.binance_price,
            polymarket_prob=signal.market_prob,
            true_prob=signal.true_prob,
            edge_at_detection=signal.edge_size,
        )

        async def _skip(reason: str, details: str) -> tuple[bool, str]:
            snap = self._build_skip_snapshot()
            await self._tl.log_skip(
                session_id=self._session_id,
                market=market_ctx,
                signal=signal_ctx,
                skip_reason=reason,
                skip_details=details,
                safety_snapshot=snap,
            )
            logger.debug("Signal skipped: %s — %s", reason, details)
            return False, reason

        # a. Trading blackout hours (UTC) — skip loss-making time windows (Rec 1)
        current_hour_utc = datetime.now(UTC).hour
        if current_hour_utc in self._settings.pt_blackout_hours_utc:
            blackout = self._settings.pt_blackout_hours_utc
            return await _skip(
                "blackout_hour",
                f"UTC hour {current_hour_utc:02d}:xx is in blackout window {blackout}",
            )

        # b. Circuit breaker
        can_trade, cb_reason = await self._cb.check_can_trade()
        if not can_trade:
            return await _skip("circuit_breaker_halted", cb_reason or "Circuit breaker HALTED")

        # c. Edge threshold (redundant guard — signals already filtered above)
        if signal.edge_size < self._settings.min_edge_threshold:
            return await _skip(
                "edge_below_threshold",
                f"Edge {signal.edge_size:.1%} < minimum {self._settings.min_edge_threshold:.1%}",
            )

        # d. Duplicate position check — use in-memory active_positions, not Redis.
        # OrderManager.check_duplicate relies on a dup key that is deleted when
        # an order reaches TERMINAL_STATE (including FILLED). Paper orders reach
        # FILLED in ~200ms, so the Redis key vanishes long before the 5-minute
        # contract resolves, allowing unlimited re-entries on the same market.
        # _active_positions is the authoritative open-position ledger for paper
        # trading: entries are added at fill and removed only at contract resolution.
        if any(p.market_id == spec.market_id for p in self._active_positions.values()):
            existing = next(
                p for p in self._active_positions.values() if p.market_id == spec.market_id
            )
            return await _skip(
                "duplicate_order",
                f"Position {existing.order_id} already open on {spec.market_id}",
            )

        # e. Position sizing
        size_result = await self._ps.calculate_position_size(
            edge=signal.edge_size,
            entry_price=entry_price,
            side=side,
        )
        if not size_result.allowed or size_result.shares == 0:
            return await _skip(size_result.cap_reason, size_result.reasoning)

        # f. Rate limiter
        rl_result = await self._rl.acquire("polymarket", "orders")
        if not rl_result.allowed:
            return await _skip("rate_limited", "No rate-limit slot available for polymarket/orders")

        # g. Concurrent position cap
        if len(self._active_positions) >= self._settings.pt_max_concurrent_positions:
            return await _skip(
                "exposure_limit",
                f"Max concurrent positions ({self._settings.pt_max_concurrent_positions}) reached",
            )

        return True, ""

    # ------------------------------------------------------------------
    # Order simulation
    # ------------------------------------------------------------------

    async def _simulate_order(
        self,
        signal: EdgeSignal,
        spec: ContractSpec,
        side: str,
        entry_price: float,
        size_result: PositionSizeResult,
        detected_at: str,
        signal_age_ms: float,
        now_ms: int,
    ) -> str:
        """Simulate instant paper order execution.

        Runs the full state machine (CREATED → SUBMITTED → PENDING → CONFIRMED
        → FILLED) with all transitions happening immediately. Logs the trade
        to Supabase, updates position sizer and circuit breaker, and adds the
        position to active_positions.

        Args:
            signal: Edge signal that triggered this trade.
            spec: Contract specification.
            side: "YES" or "NO".
            entry_price: Simulated fill price (Polymarket mid-price).
            size_result: Position sizing decision.
            detected_at: ISO timestamp of signal detection.
            signal_age_ms: Milliseconds from Binance event to this call.
            now_ms: Current time in ms.

        Returns:
            order_id on success, empty string on any failure.
        """
        order_id = f"paper_{uuid.uuid4().hex[:16]}"
        signal_hash = hashlib.md5(  # noqa: S324
            f"{spec.market_id}:{side}:{signal.binance_timestamp_ms}".encode(),
            usedforsecurity=False,
        ).hexdigest()
        fill_start = time.time()

        try:
            await self._om.create_order(
                market_id=spec.market_id,
                side=side,
                shares=size_result.shares,
                entry_price=entry_price,
                size_usd=size_result.size_usd,
                order_id=order_id,
                signal_hash=signal_hash,
            )
            await self._om.transition(order_id, OrderState.SUBMITTED, reason="paper:submitted")
            await self._om.transition(order_id, OrderState.PENDING, reason="paper:pending")
            await self._om.transition(order_id, OrderState.CONFIRMED, reason="paper:confirmed")
            await self._om.transition(order_id, OrderState.FILLED, reason="paper:filled")
        except DuplicateOrderError as exc:
            logger.warning("Duplicate blocked at create", extra={"error": str(exc)})
            return ""
        except Exception as exc:
            logger.error(
                "Order simulation failed",
                extra={"order_id": order_id, "error": str(exc)},
            )
            return ""

        execution_latency_ms = (time.time() - fill_start) * 1000

        # Update safety systems
        await self._ps.record_open(spec.market_id, size_result.size_usd)
        await self._cb.record_trade()

        # Build SafetySnapshot from live state
        safety_ctx = await self._build_trade_safety_snapshot()

        time_to_res = (spec.resolution_timestamp_ms - now_ms) / 60_000.0
        await self._tl.log_trade(
            session_id=self._session_id,
            market=MarketContext(
                id=spec.market_id,
                type="crypto_price_5m",
                slug=spec.market_id,
                resolution_time=spec.resolution_time_iso,
                time_to_resolution_minutes=time_to_res,
            ),
            signal=SignalContext(
                detected_at=detected_at,
                signal_age_ms=signal_age_ms,
                binance_price=signal.binance_price,
                polymarket_prob=signal.market_prob,
                true_prob=signal.true_prob,
                edge_at_detection=signal.edge_size,
            ),
            order=OrderContext(
                order_id=order_id,
                side=side,
                shares=size_result.shares,
                entry_price=entry_price,
                expected_price=entry_price,
                slippage=0.0,
                position_size_usd=size_result.size_usd,
                kelly_fraction=size_result.kelly_fraction,
                applied_fraction=size_result.applied_fraction,
                confidence_multiplier=size_result.confidence_multiplier,
                cap_reason=size_result.cap_reason,
            ),
            execution=ExecutionContext(
                execution_latency_ms=execution_latency_ms,
                rpc_used="paper",
            ),
            safety=safety_ctx,
        )

        # Track open position
        resolution_dt = datetime.fromtimestamp(spec.resolution_timestamp_ms / 1000, tz=UTC)
        self._active_positions[order_id] = PaperPosition(
            order_id=order_id,
            market_id=spec.market_id,
            slug=spec.market_id,
            side=side,
            shares=size_result.shares,
            entry_price=entry_price,
            size_usd=size_result.size_usd,
            opened_at=detected_at,
            resolution_time=resolution_dt,
            strike_price=spec.strike_price,
            signal_edge=signal.edge_size,
            session_id=self._session_id,
        )

        if self._settings.pt_trade_alert_enabled:
            await self._telegram.send(
                f"PAPER BUY {side} | edge={signal.edge_size:.0%} | "
                f"size=${size_result.size_usd:.0f} | {spec.market_id[:30]}",
                AlertLevel.INFO,
            )

        logger.info(
            "Paper trade placed",
            extra={
                "order_id": order_id,
                "side": side,
                "shares": size_result.shares,
                "size_usd": size_result.size_usd,
                "edge": signal.edge_size,
                "session_id": self._session_id,
            },
        )
        return order_id

    # ------------------------------------------------------------------
    # Resolution monitor
    # ------------------------------------------------------------------

    async def _resolution_monitor(self) -> None:
        """Background task: check for expired positions every second."""
        while self._running:
            try:
                await self._check_resolutions()
            except Exception as exc:
                logger.error("Error in resolution monitor", extra={"error": str(exc)})
            await asyncio.sleep(self._settings.pt_resolution_check_interval_s)

    async def _check_resolutions(self) -> None:
        """Resolve all positions whose resolution_time has passed."""
        now = datetime.now(UTC)
        expired = [p for p in self._active_positions.values() if now >= p.resolution_time]
        for position in expired:
            await self._resolve_position(position)

    async def _resolve_position(self, position: PaperPosition) -> None:
        """Determine outcome, calculate P&L, and close a position.

        Uses the last known Binance price as the resolution price.
        Contracts are always UP-side tokens: YES wins if price >= strike.

        P&L formula (from spec):
          WIN:  shares × (1.0 - entry_price) × (1 - taker_fee)
          LOSS: -(shares × entry_price)

        Args:
            position: The PaperPosition to close.
        """
        resolution_price = self._last_binance_price or position.strike_price

        # UP-side token: YES wins if resolution_price >= strike_price
        resolved_yes = resolution_price >= position.strike_price
        resolution = "YES" if resolved_yes else "NO"
        signal_was_correct = (position.side == "YES") == resolved_yes

        taker_fee = self._settings.pt_taker_fee
        if signal_was_correct:
            pnl_usd = position.shares * (1.0 - position.entry_price) * (1.0 - taker_fee)
        else:
            pnl_usd = -(position.shares * position.entry_price)
        pnl_usd = round(pnl_usd, 4)

        # Update safety systems with outcome
        await self._cb.record_outcome(pnl_usd=pnl_usd, won=signal_was_correct)
        await self._ps.record_close(
            market_id=position.market_id,
            size_usd=position.size_usd,
            pnl_usd=pnl_usd,
        )

        # Log outcome
        now_utc = datetime.now(UTC)
        opened = datetime.fromisoformat(position.opened_at.replace("Z", "+00:00"))
        hold_minutes = (now_utc - opened).total_seconds() / 60.0

        edge_assessment = "BETTER" if signal_was_correct else "WORSE"
        await self._tl.log_outcome(
            order_id=position.order_id,
            outcome=OutcomeContext(
                resolved_at=now_utc.isoformat(),
                resolution=resolution,
                exit_price=1.0 if signal_was_correct else 0.0,
                pnl_usd=pnl_usd,
                signal_was_correct=signal_was_correct,
                hold_time_minutes=round(hold_minutes, 2),
                actual_vs_expected_edge=edge_assessment,
            ),
        )

        # Update session totals
        self._total_pnl += pnl_usd
        if signal_was_correct:
            self._total_wins += 1

        # Remove position
        self._active_positions.pop(position.order_id, None)

        # Telegram outcome alert
        if signal_was_correct:
            await self._telegram.send(
                f"WIN +${pnl_usd:.2f} | edge was correct | total P&L: ${self._total_pnl:+.2f}",
                AlertLevel.INFO,
            )
        else:
            await self._telegram.send(
                f"LOSS ${pnl_usd:.2f} | total P&L: ${self._total_pnl:+.2f}",
                AlertLevel.WARNING,
            )

        logger.info(
            "Position resolved",
            extra={
                "order_id": position.order_id,
                "resolution": resolution,
                "pnl_usd": pnl_usd,
                "signal_was_correct": signal_was_correct,
            },
        )

    # ------------------------------------------------------------------
    # Contract rotation
    # ------------------------------------------------------------------

    async def _rotation_loop(self) -> None:
        """Re-discover contracts at each 5-minute boundary."""
        while True:
            sleep_s = seconds_until_next_5m_boundary() + ROTATION_BUFFER_S
            logger.debug("Next contract rotation in %.0fs", sleep_s)
            await asyncio.sleep(sleep_s)
            await self._rotate_contracts()

    async def _rotate_contracts(self) -> None:
        """Hot-swap contracts to the new 5m window without restarting feeds."""
        try:
            new_contracts = await discover_btc_contracts(
                gamma_base_url=self._settings.gamma_api_url,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("Contract rotation failed", extra={"error": str(exc)})
            return

        if not new_contracts:
            logger.warning("Rotation: no new contracts found — keeping current set")
            return

        self._contracts = new_contracts
        token_ids = [c.token_id for c in new_contracts]
        self._poly_feed.update_token_ids(token_ids)
        self._signal_engine.update_contracts(new_contracts)
        logger.info("Contracts rotated", extra={"count": len(new_contracts)})

    # ------------------------------------------------------------------
    # Daily summary
    # ------------------------------------------------------------------

    async def send_daily_summary(self) -> None:
        """Send the daily P&L summary via Telegram."""
        win_rate_pct = (self._total_wins / self._total_trades * 100) if self._total_trades else 0.0
        losses = self._total_trades - self._total_wins
        await self._telegram.send_daily_summary(
            [
                f"Session: {self._session_id}",
                f"Trades: {self._total_trades} | W/L: {self._total_wins}/{losses}",
                f"P&L: ${self._total_pnl:+.2f}",
                f"Win rate: {win_rate_pct:.1f}%",
                f"Open positions: {len(self._active_positions)}",
            ]
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _build_skip_snapshot(self) -> dict[str, Any]:
        """Build a minimal safety snapshot dict for skip log entries.

        Returns:
            Dict with circuit_breaker_status, daily_pnl_pct,
            total_exposure_pct, and active_orders.
        """
        return {
            "circuit_breaker_status": "TRADING",
            "daily_pnl_pct": round(self._total_pnl / self._settings.starting_capital, 4),
            "total_exposure_pct": 0.0,
            "active_orders": len(self._active_positions),
        }

    async def _build_trade_safety_snapshot(self) -> SafetySnapshot:
        """Build the full SafetySnapshot for trade log entries.

        Reads live headroom values from the rate limiter and circuit
        breaker status from Redis.

        Returns:
            SafetySnapshot populated from the current system state.
        """
        cb_status = "TRADING"
        with contextlib.suppress(Exception):
            can_trade, _ = await self._cb.check_can_trade()
            cb_status = "TRADING" if can_trade else "HALTED"

        try:
            rl_binance = await self._rl.acquire("binance", "market_data")
            binance_headroom = rl_binance.headroom
        except Exception:  # noqa: BLE001
            binance_headroom = 0

        try:
            rl_poly = await self._rl.acquire("polymarket", "orders")
            poly_headroom = rl_poly.headroom
        except Exception:  # noqa: BLE001
            poly_headroom = 0

        return SafetySnapshot(
            circuit_breaker_status=cb_status,
            rate_limit_headroom_binance=binance_headroom,
            rate_limit_headroom_polymarket=poly_headroom,
            duplicate_check="PASSED",
        )
