"""Unit tests for TradeLogger (Concern 12 — Rich Logging).

Organised by method under test:
  1. log_trade
  2. log_skip
  3. log_outcome
  4. get_session_summary
  5. get_skip_summary
  6. get_recent_trades
  7. Edge cases (LOG_ENABLED=False, LOG_SKIP_SIGNALS=False, missing optionals)
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from src.config.settings import Settings
from src.storage.trade_logger import (
    ExecutionContext,
    MarketContext,
    OrderContext,
    OutcomeContext,
    SafetySnapshot,
    SignalContext,
    TradeLogger,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

FAKE_LOG_ID = "aaaabbbb-cccc-dddd-eeee-ffffffffffff"


@pytest.fixture
def log_settings() -> Settings:
    """Settings with logging enabled and paper trading mode."""
    return Settings(log_enabled=True, log_skip_signals=True, trading_mode="paper")


@pytest.fixture
def mock_db() -> AsyncMock:
    """Mock SupabaseClient — returns a fake UUID for all INSERT/UPDATE."""
    db = AsyncMock()
    db.fetch_one = AsyncMock(return_value={"id": FAKE_LOG_ID})
    db.fetch_many = AsyncMock(return_value=[])
    return db


@pytest.fixture
def tl(mock_db: AsyncMock, log_settings: Settings) -> TradeLogger:
    return TradeLogger(supabase_client=mock_db, settings=log_settings)


@pytest.fixture
def market() -> MarketContext:
    return MarketContext(
        id="btc-updown-5m-1743609600",
        type="crypto_price_5m",
        slug="btc-updown-5m-1743609600",
        resolution_time="2026-04-02T15:00:00Z",
        time_to_resolution_minutes=36.8,
    )


@pytest.fixture
def signal() -> SignalContext:
    return SignalContext(
        detected_at="2026-04-02T14:23:01.000Z",
        signal_age_ms=87.0,
        binance_price=89240.50,
        polymarket_prob=0.45,
        true_prob=0.67,
        edge_at_detection=0.22,
        edge_at_submission=0.19,
        edge_decay=0.03,
    )


@pytest.fixture
def order() -> OrderContext:
    return OrderContext(
        order_id="ord_xyz789",
        side="YES",
        shares=100,
        entry_price=0.451,
        expected_price=0.45,
        slippage=0.001,
        position_size_usd=45.10,
        kelly_fraction=0.11,
        applied_fraction=0.02,
        confidence_multiplier=1.0,
        cap_reason="hard_cap_applied",
    )


@pytest.fixture
def execution() -> ExecutionContext:
    return ExecutionContext(
        execution_latency_ms=87.0,
        gas_fee_usd=0.0,
        gas_price_gwei=0.0,
        tx_hash=None,
        rpc_used="paper",
        clock_offset_ms=0.0,
    )


@pytest.fixture
def safety() -> SafetySnapshot:
    return SafetySnapshot(
        circuit_breaker_status="TRADING",
        rate_limit_headroom_binance=1195,
        rate_limit_headroom_polymarket=9,
        duplicate_check="PASSED",
    )


@pytest.fixture
def safety_snap() -> dict:
    return {
        "circuit_breaker_status": "TRADING",
        "daily_pnl_pct": -0.5,
        "total_exposure_pct": 12.0,
        "active_orders": 2,
    }


@pytest.fixture
def outcome() -> OutcomeContext:
    return OutcomeContext(
        resolved_at="2026-04-02T15:00:00Z",
        resolution="YES",
        exit_price=1.00,
        pnl_usd=54.90,
        signal_was_correct=True,
        hold_time_minutes=36.8,
        actual_vs_expected_edge="BETTER",
    )


# ---------------------------------------------------------------------------
# 1. log_trade
# ---------------------------------------------------------------------------


class TestLogTrade:
    async def test_returns_log_id(
        self, tl: TradeLogger, market, signal, order, execution, safety
    ) -> None:
        log_id = await tl.log_trade("sess-001", market, signal, order, execution, safety)
        assert log_id == FAKE_LOG_ID

    async def test_calls_fetch_one_once(
        self, tl: TradeLogger, mock_db: AsyncMock, market, signal, order, execution, safety
    ) -> None:
        await tl.log_trade("sess-001", market, signal, order, execution, safety)
        mock_db.fetch_one.assert_called_once()

    async def test_sql_is_insert_trade(
        self, tl: TradeLogger, mock_db: AsyncMock, market, signal, order, execution, safety
    ) -> None:
        await tl.log_trade("sess-001", market, signal, order, execution, safety)
        sql: str = mock_db.fetch_one.call_args[0][0]
        assert "INSERT INTO trade_logs" in sql
        assert "'trade'" in sql
        assert "RETURNING id" in sql

    async def test_order_id_is_bound(
        self, tl: TradeLogger, mock_db: AsyncMock, market, signal, order, execution, safety
    ) -> None:
        await tl.log_trade("sess-001", market, signal, order, execution, safety)
        args = mock_db.fetch_one.call_args[0]
        assert order.order_id in args

    async def test_session_id_is_bound(
        self, tl: TradeLogger, mock_db: AsyncMock, market, signal, order, execution, safety
    ) -> None:
        await tl.log_trade("my-session", market, signal, order, execution, safety)
        args = mock_db.fetch_one.call_args[0]
        assert "my-session" in args

    async def test_trading_mode_is_bound(
        self, tl: TradeLogger, mock_db: AsyncMock, market, signal, order, execution, safety
    ) -> None:
        await tl.log_trade("sess-001", market, signal, order, execution, safety)
        args = mock_db.fetch_one.call_args[0]
        assert "paper" in args

    async def test_binance_price_is_bound(
        self, tl: TradeLogger, mock_db: AsyncMock, market, signal, order, execution, safety
    ) -> None:
        await tl.log_trade("sess-001", market, signal, order, execution, safety)
        args = mock_db.fetch_one.call_args[0]
        assert 89240.50 in args

    async def test_raw_data_is_json_string(
        self, tl: TradeLogger, mock_db: AsyncMock, market, signal, order, execution, safety
    ) -> None:
        import json

        await tl.log_trade("sess-001", market, signal, order, execution, safety)
        args = mock_db.fetch_one.call_args[0]
        raw_json = args[-1]  # last argument is raw_data
        parsed = json.loads(raw_json)
        assert parsed["event_type"] == "trade"
        assert parsed["market"]["id"] == market.id
        assert parsed["order"]["order_id"] == order.order_id

    async def test_no_op_when_disabled(self, mock_db: AsyncMock) -> None:
        disabled_settings = Settings(log_enabled=False, trading_mode="paper")
        logger = TradeLogger(supabase_client=mock_db, settings=disabled_settings)
        result = await logger.log_trade(
            "sess-001",
            MarketContext(id="m1", type="t1"),
            SignalContext(
                detected_at="2026-01-01T00:00:00Z",
                signal_age_ms=10.0,
                binance_price=1.0,
                polymarket_prob=0.5,
                true_prob=0.6,
                edge_at_detection=0.1,
            ),
            OrderContext(
                order_id="o1",
                side="YES",
                shares=1,
                entry_price=0.5,
                expected_price=0.5,
                slippage=0.0,
                position_size_usd=1.0,
                kelly_fraction=0.1,
                applied_fraction=0.02,
                confidence_multiplier=1.0,
                cap_reason="none",
            ),
            ExecutionContext(execution_latency_ms=10.0),
            SafetySnapshot(
                circuit_breaker_status="TRADING",
                rate_limit_headroom_binance=100,
                rate_limit_headroom_polymarket=5,
                duplicate_check="PASSED",
            ),
        )
        assert result == ""
        mock_db.fetch_one.assert_not_called()


# ---------------------------------------------------------------------------
# 2. log_skip
# ---------------------------------------------------------------------------

_SKIP_REASONS = [
    "edge_below_threshold",
    "edge_decay",
    "signal_too_old",
    "circuit_breaker_halted",
    "daily_loss_limit",
    "exposure_limit",
    "rate_limited",
    "duplicate_order",
    "resolution_risk",
    "slippage_too_high",
]


class TestLogSkip:
    async def test_returns_log_id(self, tl: TradeLogger, market, signal, safety_snap) -> None:
        log_id = await tl.log_skip(
            "sess-001", market, signal, "edge_below_threshold", "Edge 3% < 5%", safety_snap
        )
        assert log_id == FAKE_LOG_ID

    async def test_calls_fetch_one_once(
        self, tl: TradeLogger, mock_db: AsyncMock, market, signal, safety_snap
    ) -> None:
        await tl.log_skip(
            "sess-001", market, signal, "edge_below_threshold", "Edge 3% < 5%", safety_snap
        )
        mock_db.fetch_one.assert_called_once()

    async def test_sql_is_insert_skip(
        self, tl: TradeLogger, mock_db: AsyncMock, market, signal, safety_snap
    ) -> None:
        await tl.log_skip(
            "sess-001", market, signal, "edge_below_threshold", "Edge 3% < 5%", safety_snap
        )
        sql: str = mock_db.fetch_one.call_args[0][0]
        assert "INSERT INTO trade_logs" in sql
        assert "'skip'" in sql

    @pytest.mark.parametrize("reason", _SKIP_REASONS)
    async def test_all_skip_reasons_produce_valid_call(
        self, tl: TradeLogger, mock_db: AsyncMock, market, signal, safety_snap, reason: str
    ) -> None:
        mock_db.fetch_one.reset_mock()
        result = await tl.log_skip(
            "sess-001", market, signal, reason, f"details for {reason}", safety_snap
        )
        assert result == FAKE_LOG_ID
        mock_db.fetch_one.assert_called_once()
        args = mock_db.fetch_one.call_args[0]
        assert reason in args

    async def test_safety_snapshot_fields_bound(
        self, tl: TradeLogger, mock_db: AsyncMock, market, signal, safety_snap
    ) -> None:
        await tl.log_skip("sess-001", market, signal, "rate_limited", "details", safety_snap)
        args = mock_db.fetch_one.call_args[0]
        assert "TRADING" in args
        assert -0.5 in args
        assert 12.0 in args
        assert 2 in args

    async def test_raw_data_contains_snapshot(
        self, tl: TradeLogger, mock_db: AsyncMock, market, signal, safety_snap
    ) -> None:
        import json

        await tl.log_skip(
            "sess-001", market, signal, "edge_below_threshold", "details", safety_snap
        )
        args = mock_db.fetch_one.call_args[0]
        raw_json = args[-1]
        parsed = json.loads(raw_json)
        assert parsed["event_type"] == "skip"
        assert parsed["safety_snapshot"] == safety_snap

    async def test_no_op_when_disabled(
        self, mock_db: AsyncMock, market, signal, safety_snap
    ) -> None:
        disabled_settings = Settings(log_enabled=False, trading_mode="paper")
        logger = TradeLogger(supabase_client=mock_db, settings=disabled_settings)
        result = await logger.log_skip(
            "sess-001", market, signal, "edge_below_threshold", "x", safety_snap
        )
        assert result == ""
        mock_db.fetch_one.assert_not_called()

    async def test_no_op_when_skip_signals_disabled(
        self, mock_db: AsyncMock, market, signal, safety_snap
    ) -> None:
        settings = Settings(log_enabled=True, log_skip_signals=False, trading_mode="paper")
        logger = TradeLogger(supabase_client=mock_db, settings=settings)
        result = await logger.log_skip(
            "sess-001", market, signal, "edge_below_threshold", "x", safety_snap
        )
        assert result == ""
        mock_db.fetch_one.assert_not_called()


# ---------------------------------------------------------------------------
# 3. log_outcome
# ---------------------------------------------------------------------------


class TestLogOutcome:
    async def test_returns_log_id(self, tl: TradeLogger, outcome) -> None:
        log_id = await tl.log_outcome("ord_xyz789", outcome)
        assert log_id == FAKE_LOG_ID

    async def test_calls_fetch_one_once(self, tl: TradeLogger, mock_db: AsyncMock, outcome) -> None:
        await tl.log_outcome("ord_xyz789", outcome)
        mock_db.fetch_one.assert_called_once()

    async def test_sql_is_update(self, tl: TradeLogger, mock_db: AsyncMock, outcome) -> None:
        await tl.log_outcome("ord_xyz789", outcome)
        sql: str = mock_db.fetch_one.call_args[0][0]
        assert "UPDATE trade_logs" in sql
        assert "event_type" in sql
        assert "'outcome'" in sql
        assert "RETURNING id" in sql

    async def test_order_id_is_bound(self, tl: TradeLogger, mock_db: AsyncMock, outcome) -> None:
        await tl.log_outcome("ord_xyz789", outcome)
        args = mock_db.fetch_one.call_args[0]
        assert "ord_xyz789" in args

    async def test_pnl_is_bound(self, tl: TradeLogger, mock_db: AsyncMock, outcome) -> None:
        await tl.log_outcome("ord_xyz789", outcome)
        args = mock_db.fetch_one.call_args[0]
        assert 54.90 in args

    async def test_signal_was_correct_is_bound(
        self, tl: TradeLogger, mock_db: AsyncMock, outcome
    ) -> None:
        await tl.log_outcome("ord_xyz789", outcome)
        args = mock_db.fetch_one.call_args[0]
        assert True in args

    async def test_raw_data_contains_outcome(
        self, tl: TradeLogger, mock_db: AsyncMock, outcome
    ) -> None:
        import json

        await tl.log_outcome("ord_xyz789", outcome)
        args = mock_db.fetch_one.call_args[0]
        raw_json = args[-1]
        parsed = json.loads(raw_json)
        assert parsed["outcome"]["resolution"] == "YES"
        assert parsed["outcome"]["pnl_usd"] == 54.90

    async def test_no_op_when_disabled(self, mock_db: AsyncMock, outcome) -> None:
        disabled_settings = Settings(log_enabled=False, trading_mode="paper")
        logger = TradeLogger(supabase_client=mock_db, settings=disabled_settings)
        result = await logger.log_outcome("ord_xyz789", outcome)
        assert result == ""
        mock_db.fetch_one.assert_not_called()


# ---------------------------------------------------------------------------
# 4. get_session_summary
# ---------------------------------------------------------------------------


class TestGetSessionSummary:
    async def test_returns_correct_counts(self, tl: TradeLogger, mock_db: AsyncMock) -> None:
        mock_db.fetch_one.return_value = {
            "trade_count": 10,
            "skip_count": 25,
            "outcome_count": 8,
            "wins": 6,
            "total_pnl_usd": 123.45,
        }
        summary = await tl.get_session_summary("sess-001")
        assert summary["trade_count"] == 10
        assert summary["skip_count"] == 25
        assert summary["outcome_count"] == 8
        assert summary["wins"] == 6
        assert summary["total_pnl_usd"] == pytest.approx(123.45)

    async def test_win_rate_calculated_correctly(self, tl: TradeLogger, mock_db: AsyncMock) -> None:
        mock_db.fetch_one.return_value = {
            "trade_count": 5,
            "skip_count": 0,
            "outcome_count": 4,
            "wins": 3,
            "total_pnl_usd": 50.0,
        }
        summary = await tl.get_session_summary("sess-001")
        assert summary["win_rate"] == pytest.approx(0.75)

    async def test_win_rate_zero_when_no_outcomes(
        self, tl: TradeLogger, mock_db: AsyncMock
    ) -> None:
        mock_db.fetch_one.return_value = {
            "trade_count": 3,
            "skip_count": 0,
            "outcome_count": 0,
            "wins": 0,
            "total_pnl_usd": None,
        }
        summary = await tl.get_session_summary("sess-001")
        assert summary["win_rate"] == 0.0
        assert summary["total_pnl_usd"] == 0.0

    async def test_empty_result_returns_defaults(self, tl: TradeLogger, mock_db: AsyncMock) -> None:
        mock_db.fetch_one.return_value = None
        summary = await tl.get_session_summary("unknown-session")
        assert summary["trade_count"] == 0
        assert summary["win_rate"] == 0.0
        assert summary["total_pnl_usd"] == 0.0

    async def test_session_id_passed_to_query(self, tl: TradeLogger, mock_db: AsyncMock) -> None:
        mock_db.fetch_one.return_value = {
            "trade_count": 0,
            "skip_count": 0,
            "outcome_count": 0,
            "wins": 0,
            "total_pnl_usd": None,
        }
        await tl.get_session_summary("target-session")
        args = mock_db.fetch_one.call_args[0]
        assert "target-session" in args


# ---------------------------------------------------------------------------
# 5. get_skip_summary
# ---------------------------------------------------------------------------


class TestGetSkipSummary:
    async def test_returns_reason_counts(self, tl: TradeLogger, mock_db: AsyncMock) -> None:
        mock_db.fetch_many.return_value = [
            {"skip_reason": "edge_below_threshold", "cnt": 42},
            {"skip_reason": "signal_too_old", "cnt": 7},
            {"skip_reason": "circuit_breaker_halted", "cnt": 3},
        ]
        summary = await tl.get_skip_summary("sess-001")
        assert summary["edge_below_threshold"] == 42
        assert summary["signal_too_old"] == 7
        assert summary["circuit_breaker_halted"] == 3

    async def test_empty_when_no_skips(self, tl: TradeLogger, mock_db: AsyncMock) -> None:
        mock_db.fetch_many.return_value = []
        summary = await tl.get_skip_summary("sess-001")
        assert summary == {}

    async def test_session_id_passed_to_query(self, tl: TradeLogger, mock_db: AsyncMock) -> None:
        mock_db.fetch_many.return_value = []
        await tl.get_skip_summary("my-session")
        args = mock_db.fetch_many.call_args[0]
        assert "my-session" in args


# ---------------------------------------------------------------------------
# 6. get_recent_trades
# ---------------------------------------------------------------------------


class TestGetRecentTrades:
    async def test_returns_rows(self, tl: TradeLogger, mock_db: AsyncMock) -> None:
        mock_db.fetch_many.return_value = [{"id": "1"}, {"id": "2"}]
        rows = await tl.get_recent_trades(limit=2)
        assert len(rows) == 2

    async def test_default_limit_20(self, tl: TradeLogger, mock_db: AsyncMock) -> None:
        mock_db.fetch_many.return_value = []
        await tl.get_recent_trades()
        args = mock_db.fetch_many.call_args[0]
        assert 20 in args

    async def test_custom_limit_passed(self, tl: TradeLogger, mock_db: AsyncMock) -> None:
        mock_db.fetch_many.return_value = []
        await tl.get_recent_trades(limit=5)
        args = mock_db.fetch_many.call_args[0]
        assert 5 in args


# ---------------------------------------------------------------------------
# 7. Edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    async def test_log_trade_with_minimal_signal(self, mock_db: AsyncMock) -> None:
        """Signal with only required fields (no edge_at_submission / edge_decay)."""
        settings = Settings(log_enabled=True, trading_mode="paper")
        tl = TradeLogger(supabase_client=mock_db, settings=settings)
        minimal_signal = SignalContext(
            detected_at="2026-01-01T00:00:00Z",
            signal_age_ms=50.0,
            binance_price=90000.0,
            polymarket_prob=0.4,
            true_prob=0.5,
            edge_at_detection=0.10,
            # edge_at_submission and edge_decay intentionally omitted
        )
        result = await tl.log_trade(
            "sess-001",
            MarketContext(id="m1", type="t1"),
            minimal_signal,
            OrderContext(
                order_id="o1",
                side="YES",
                shares=10,
                entry_price=0.4,
                expected_price=0.4,
                slippage=0.0,
                position_size_usd=4.0,
                kelly_fraction=0.05,
                applied_fraction=0.02,
                confidence_multiplier=0.25,
                cap_reason="confidence_tier",
            ),
            ExecutionContext(execution_latency_ms=55.0),
            SafetySnapshot(
                circuit_breaker_status="TRADING",
                rate_limit_headroom_binance=500,
                rate_limit_headroom_polymarket=5,
                duplicate_check="PASSED",
            ),
        )
        assert result == FAKE_LOG_ID
        # None values for optional fields must be included in bound params
        args = mock_db.fetch_one.call_args[0]
        assert None in args  # edge_at_submission=None and edge_decay=None

    async def test_log_skip_with_partial_snapshot(self, mock_db: AsyncMock, market, signal) -> None:
        """Safety snapshot with only some keys — missing keys become None."""
        settings = Settings(log_enabled=True, log_skip_signals=True, trading_mode="paper")
        tl = TradeLogger(supabase_client=mock_db, settings=settings)
        partial_snap = {"circuit_breaker_status": "TRADING"}
        result = await tl.log_skip(
            "sess-001", market, signal, "edge_below_threshold", "details", partial_snap
        )
        assert result == FAKE_LOG_ID
        args = mock_db.fetch_one.call_args[0]
        # daily_pnl_pct, total_exposure_pct, active_orders all None
        assert args.count(None) >= 3
