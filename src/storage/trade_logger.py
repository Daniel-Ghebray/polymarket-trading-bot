"""Structured trade logging to Supabase.

Logs every trade, skip, and outcome with the full 40+ field schema defined
in docs/specs/rich-logging.md. Feeds the learning loop and analysis pipeline.

All data classes are defined here alongside TradeLogger so callers can import
everything from a single module.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.config.settings import Settings
    from src.storage.supabase_client import SupabaseClient

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Context dataclasses
# ---------------------------------------------------------------------------


@dataclass
class MarketContext:
    """Identifies the Polymarket market being traded."""

    id: str
    type: str
    slug: str | None = None
    resolution_time: str | None = None
    time_to_resolution_minutes: float | None = None


@dataclass
class SignalContext:
    """Captures the edge signal at detection time."""

    detected_at: str
    signal_age_ms: float
    binance_price: float
    polymarket_prob: float
    true_prob: float
    edge_at_detection: float
    edge_at_submission: float | None = None
    edge_decay: float | None = None


@dataclass
class OrderContext:
    """Records the placed order parameters."""

    order_id: str
    side: str
    shares: int
    entry_price: float
    expected_price: float
    slippage: float
    position_size_usd: float
    kelly_fraction: float
    applied_fraction: float
    confidence_multiplier: float
    cap_reason: str


@dataclass
class ExecutionContext:
    """Records execution details — latency, gas, chain data."""

    execution_latency_ms: float
    gas_fee_usd: float = 0.0
    gas_price_gwei: float = 0.0
    tx_hash: str | None = None
    rpc_used: str = "paper"
    clock_offset_ms: float = 0.0


@dataclass
class SafetySnapshot:
    """Safety system state at the moment of the trade."""

    circuit_breaker_status: str
    rate_limit_headroom_binance: int
    rate_limit_headroom_polymarket: int
    duplicate_check: str
    slippage_check: str = "NOT_IMPLEMENTED"
    resolution_risk_check: str = "NOT_IMPLEMENTED"


@dataclass
class OutcomeContext:
    """Records trade outcome once the market resolves."""

    resolved_at: str
    resolution: str  # "YES" | "NO"
    exit_price: float
    pnl_usd: float
    signal_was_correct: bool
    hold_time_minutes: float
    actual_vs_expected_edge: str  # "BETTER" | "WORSE" | "AS_EXPECTED"


# ---------------------------------------------------------------------------
# TradeLogger
# ---------------------------------------------------------------------------

_INSERT_TRADE = """
INSERT INTO trade_logs (
    timestamp, event_type, session_id, trading_mode, order_id,
    market_id, market_type, resolution_time, time_to_resolution_minutes,
    signal_detected_at, signal_age_ms, binance_price, polymarket_prob,
    true_prob, edge_at_detection, edge_at_submission, edge_decay,
    side, shares, entry_price, expected_price, slippage,
    position_size_usd, kelly_fraction, applied_fraction,
    confidence_multiplier, cap_reason,
    execution_latency_ms, gas_fee_usd, gas_price_gwei, tx_hash,
    rpc_used, clock_offset_ms,
    circuit_breaker_status, rate_limit_headroom_binance,
    rate_limit_headroom_polymarket, duplicate_check,
    slippage_check, resolution_risk_check,
    raw_data
) VALUES (
    $1,  'trade', $2,  $3,  $4,
    $5,  $6,  $7,  $8,
    $9,  $10, $11, $12, $13, $14, $15, $16,
    $17, $18, $19, $20, $21, $22, $23, $24, $25, $26,
    $27, $28, $29, $30, $31, $32,
    $33, $34, $35, $36, $37, $38,
    $39
) RETURNING id::text
"""

_INSERT_SKIP = """
INSERT INTO trade_logs (
    timestamp, event_type, session_id, trading_mode,
    market_id, market_type,
    signal_detected_at, signal_age_ms, binance_price, polymarket_prob,
    true_prob, edge_at_detection,
    skip_reason, skip_details,
    circuit_breaker_status, daily_pnl_pct, total_exposure_pct, active_orders_count,
    raw_data
) VALUES (
    $1,  'skip', $2,  $3,
    $4,  $5,
    $6,  $7,  $8,  $9,  $10, $11,
    $12, $13,
    $14, $15, $16, $17,
    $18
) RETURNING id::text
"""

_UPDATE_OUTCOME = """
UPDATE trade_logs
SET
    event_type           = 'outcome',
    resolved_at          = $2,
    resolution           = $3,
    exit_price           = $4,
    pnl_usd              = $5,
    signal_was_correct   = $6,
    hold_time_minutes    = $7,
    actual_vs_expected_edge = $8,
    raw_data             = raw_data || $9::jsonb
WHERE order_id = $1
RETURNING id::text
"""

_SELECT_RECENT = """
SELECT * FROM trade_logs
WHERE event_type IN ('trade', 'outcome')
ORDER BY timestamp DESC
LIMIT $1
"""

_SELECT_SESSION_SUMMARY = """
SELECT
    COUNT(*) FILTER (WHERE event_type = 'trade')                           AS trade_count,
    COUNT(*) FILTER (WHERE event_type = 'skip')                            AS skip_count,
    COUNT(*) FILTER (WHERE event_type = 'outcome')                         AS outcome_count,
    COUNT(*) FILTER (WHERE event_type = 'outcome' AND signal_was_correct)  AS wins,
    SUM(pnl_usd)                                                           AS total_pnl_usd
FROM trade_logs
WHERE session_id = $1
"""

_SELECT_SKIP_SUMMARY = """
SELECT skip_reason, COUNT(*) AS cnt
FROM trade_logs
WHERE session_id = $1 AND event_type = 'skip'
GROUP BY skip_reason
ORDER BY cnt DESC
"""


class TradeLogger:
    """Logs trade events, skips, and outcomes to the Supabase trade_logs table.

    Controlled by the LOG_ENABLED and LOG_SKIP_SIGNALS settings. When
    LOG_ENABLED is False, all methods are no-ops that return an empty string.

    Example:
        tl = TradeLogger(supabase_client=db, settings=settings)
        log_id = await tl.log_trade(session_id, market, signal, order, exec_, safety)
    """

    def __init__(self, supabase_client: SupabaseClient, settings: Settings) -> None:
        """Initialise the logger.

        Args:
            supabase_client: Connected SupabaseClient instance.
            settings: Application settings (controls LOG_ENABLED etc.).
        """
        self._db = supabase_client
        self._settings = settings

    async def log_trade(
        self,
        session_id: str,
        market: MarketContext,
        signal: SignalContext,
        order: OrderContext,
        execution: ExecutionContext,
        safety: SafetySnapshot,
    ) -> str:
        """Log a trade event to Supabase.

        Args:
            session_id: Unique identifier for this bot run.
            market: Market context for the trade.
            signal: Signal context at detection and submission.
            order: Order parameters as placed.
            execution: Execution details (latency, gas, chain).
            safety: Safety system state snapshot.

        Returns:
            The UUID of the created trade_logs row, or "" if logging is disabled.
        """
        if not self._settings.log_enabled:
            return ""

        raw: dict[str, Any] = {
            "event_type": "trade",
            "session_id": session_id,
            "trading_mode": self._settings.trading_mode,
            "market": asdict(market),
            "signal": asdict(signal),
            "order": asdict(order),
            "execution": asdict(execution),
            "safety": asdict(safety),
        }

        row = await self._db.fetch_one(
            _INSERT_TRADE,
            datetime.fromisoformat(signal.detected_at),
            session_id,
            self._settings.trading_mode,
            order.order_id,
            # market
            market.id,
            market.type,
            datetime.fromisoformat(market.resolution_time) if market.resolution_time else None,
            market.time_to_resolution_minutes,
            # signal
            datetime.fromisoformat(signal.detected_at),
            signal.signal_age_ms,
            signal.binance_price,
            signal.polymarket_prob,
            signal.true_prob,
            signal.edge_at_detection,
            signal.edge_at_submission,
            signal.edge_decay,
            # order
            order.side,
            order.shares,
            order.entry_price,
            order.expected_price,
            order.slippage,
            order.position_size_usd,
            order.kelly_fraction,
            order.applied_fraction,
            order.confidence_multiplier,
            order.cap_reason,
            # execution
            execution.execution_latency_ms,
            execution.gas_fee_usd,
            execution.gas_price_gwei,
            execution.tx_hash,
            execution.rpc_used,
            execution.clock_offset_ms,
            # safety
            safety.circuit_breaker_status,
            safety.rate_limit_headroom_binance,
            safety.rate_limit_headroom_polymarket,
            safety.duplicate_check,
            safety.slippage_check,
            safety.resolution_risk_check,
            # raw
            json.dumps(raw),
        )
        log_id: str = row["id"] if row else ""
        logger.info(
            "Trade logged",
            extra={"log_id": log_id, "order_id": order.order_id, "session_id": session_id},
        )
        return log_id

    async def log_skip(
        self,
        session_id: str,
        market: MarketContext,
        signal: SignalContext,
        skip_reason: str,
        skip_details: str,
        safety_snapshot: dict[str, Any],
    ) -> str:
        """Log a skipped signal to Supabase.

        Args:
            session_id: Unique identifier for this bot run.
            market: Market context for the skipped signal.
            signal: Signal context at detection time.
            skip_reason: Machine-readable reason code (e.g. "edge_below_threshold").
            skip_details: Human-readable explanation of the skip.
            safety_snapshot: Dict with keys: circuit_breaker_status, daily_pnl_pct,
                total_exposure_pct, active_orders.

        Returns:
            The UUID of the created trade_logs row, or "" if logging is disabled.
        """
        if not self._settings.log_enabled:
            return ""
        if not self._settings.log_skip_signals:
            return ""

        raw: dict[str, Any] = {
            "event_type": "skip",
            "session_id": session_id,
            "trading_mode": self._settings.trading_mode,
            "market": asdict(market),
            "signal": asdict(signal),
            "skip_reason": skip_reason,
            "skip_details": skip_details,
            "safety_snapshot": safety_snapshot,
        }

        row = await self._db.fetch_one(
            _INSERT_SKIP,
            datetime.fromisoformat(signal.detected_at),
            session_id,
            self._settings.trading_mode,
            market.id,
            market.type,
            datetime.fromisoformat(signal.detected_at),
            signal.signal_age_ms,
            signal.binance_price,
            signal.polymarket_prob,
            signal.true_prob,
            signal.edge_at_detection,
            skip_reason,
            skip_details,
            safety_snapshot.get("circuit_breaker_status"),
            safety_snapshot.get("daily_pnl_pct"),
            safety_snapshot.get("total_exposure_pct"),
            safety_snapshot.get("active_orders"),
            json.dumps(raw),
        )
        log_id: str = row["id"] if row else ""
        logger.info(
            "Skip logged",
            extra={"log_id": log_id, "skip_reason": skip_reason, "session_id": session_id},
        )
        return log_id

    async def log_outcome(
        self,
        order_id: str,
        outcome: OutcomeContext,
    ) -> str:
        """Log trade outcome when the market resolves.

        Updates the existing trade record in-place, changing event_type to
        'outcome' and populating all outcome fields.

        Args:
            order_id: The order_id from the original log_trade call.
            outcome: Resolved trade outcome data.

        Returns:
            The UUID of the updated trade_logs row, or "" if logging is disabled.
        """
        if not self._settings.log_enabled:
            return ""

        row = await self._db.fetch_one(
            _UPDATE_OUTCOME,
            order_id,
            datetime.fromisoformat(outcome.resolved_at),
            outcome.resolution,
            outcome.exit_price,
            outcome.pnl_usd,
            outcome.signal_was_correct,
            outcome.hold_time_minutes,
            outcome.actual_vs_expected_edge,
            json.dumps({"outcome": asdict(outcome)}),
        )
        log_id: str = row["id"] if row else ""
        logger.info(
            "Outcome logged",
            extra={"log_id": log_id, "order_id": order_id, "pnl_usd": outcome.pnl_usd},
        )
        return log_id

    async def get_recent_trades(self, limit: int = 20) -> list[dict[str, Any]]:
        """Fetch recent trade/outcome logs ordered by timestamp descending.

        Args:
            limit: Maximum number of records to return (default 20).

        Returns:
            List of row dicts from trade_logs.
        """
        return await self._db.fetch_many(_SELECT_RECENT, limit)

    async def get_session_summary(self, session_id: str) -> dict[str, Any]:
        """Return aggregate stats for a trading session.

        Args:
            session_id: The session to summarise.

        Returns:
            Dict with keys: trade_count, skip_count, outcome_count, wins,
            win_rate (0.0–1.0), total_pnl_usd.
        """
        row = await self._db.fetch_one(_SELECT_SESSION_SUMMARY, session_id)
        if not row:
            return {
                "trade_count": 0,
                "skip_count": 0,
                "outcome_count": 0,
                "wins": 0,
                "win_rate": 0.0,
                "total_pnl_usd": 0.0,
            }

        outcome_count = int(row.get("outcome_count") or 0)
        wins = int(row.get("wins") or 0)
        win_rate = wins / outcome_count if outcome_count > 0 else 0.0
        return {
            "trade_count": int(row.get("trade_count") or 0),
            "skip_count": int(row.get("skip_count") or 0),
            "outcome_count": outcome_count,
            "wins": wins,
            "win_rate": win_rate,
            "total_pnl_usd": float(row.get("total_pnl_usd") or 0.0),
        }

    async def get_skip_summary(self, session_id: str) -> dict[str, int]:
        """Return skip reason breakdown for a session.

        Args:
            session_id: The session to summarise.

        Returns:
            Dict mapping skip_reason → count, ordered by count descending.
        """
        rows = await self._db.fetch_many(_SELECT_SKIP_SUMMARY, session_id)
        return {row["skip_reason"]: int(row["cnt"]) for row in rows}
