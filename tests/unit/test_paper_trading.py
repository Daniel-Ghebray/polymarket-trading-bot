"""Unit tests for the Paper Trading Engine.

Tests safety gate logic, simulated order execution, position resolution,
and session-level accounting. All external I/O is mocked — no Redis,
Supabase, or network connections required.

Structure:
    TestSafetyGate          — six gate checks, each with a pass and fail case
    TestSimulateOrder       — state machine, position tracking, safety updates
    TestResolvePosition     — P&L maths, outcome logging, win/loss accounting
    TestPositionAccounting  — concurrent positions, session totals
    TestGetStatus           — dashboard status dict
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.config.settings import Settings
from src.core.paper_trading import PaperPosition, PaperTradingEngine
from src.core.signal_engine import ContractSpec, EdgeSignal
from src.safety.position_sizer import PositionSizeResult
from src.safety.rate_limiter import AcquireResult

pytestmark = pytest.mark.asyncio

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_STRIKE = 87_000.0
_NOW_MS = 1_700_000_000_000
_RES_MS = _NOW_MS + 5 * 60 * 1_000  # 5 minutes from now


def _make_contract(
    token_id: str = "tok_001",
    market_id: str = "market_001",
    strike: float = _STRIKE,
) -> ContractSpec:
    res_dt = datetime.fromtimestamp(_RES_MS / 1000, tz=UTC)
    return ContractSpec(
        token_id=token_id,
        market_id=market_id,
        market_question=f"Will BTC be above ${strike:,.0f}?",
        strike_price=strike,
        resolution_time_iso=res_dt.isoformat(),
        resolution_timestamp_ms=_RES_MS,
    )


def _make_signal(
    token_id: str = "tok_001",
    market_id: str = "market_001",
    edge_size: float = 0.20,
    edge_direction: str = "UP",
    market_prob: float = 0.55,
) -> EdgeSignal:
    true_prob = market_prob + edge_size if edge_direction == "UP" else market_prob - edge_size
    return EdgeSignal(
        token_id=token_id,
        market_id=market_id,
        binance_price=_STRIKE + 100.0,
        true_prob=true_prob,
        market_prob=market_prob,
        edge_size=edge_size,
        edge_direction=edge_direction,
        above_min_threshold=True,
        above_log_threshold=True,
        binance_timestamp_ms=_NOW_MS - 10,
        polymarket_fetched_at_ms=_NOW_MS - 5,
        total_latency_ms=15,
    )


def _good_size_result() -> PositionSizeResult:
    return PositionSizeResult(
        size_usd=100.0,
        shares=100,
        kelly_fraction=0.04,
        hard_cap_fraction=0.02,
        applied_fraction=0.02,
        confidence_multiplier=1.0,
        cap_reason="hard_cap",
        reasoning="Hard cap binding.",
        allowed=True,
    )


def _blocked_size_result(reason: str = "daily_loss_limit") -> PositionSizeResult:
    return PositionSizeResult(
        size_usd=0.0,
        shares=0,
        kelly_fraction=0.0,
        hard_cap_fraction=0.02,
        applied_fraction=0.0,
        confidence_multiplier=0.0,
        cap_reason=reason,
        reasoning="Daily loss limit reached.",
        allowed=False,
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

TEST_SETTINGS = Settings(
    starting_capital=5000.0,
    min_edge_threshold=0.05,
    pt_enabled=True,
    pt_taker_fee=0.072,
    pt_max_concurrent_positions=10,
    pt_resolution_check_interval_s=1.0,
    pt_trade_alert_enabled=True,
    target_symbols=["BTCUSDT"],
)


@pytest.fixture
def mock_cb() -> AsyncMock:
    cb = AsyncMock()
    cb.check_can_trade = AsyncMock(return_value=(True, None))
    cb.record_trade = AsyncMock()
    cb.record_outcome = AsyncMock()
    return cb


@pytest.fixture
def mock_ps() -> AsyncMock:
    ps = AsyncMock()
    ps.calculate_position_size = AsyncMock(return_value=_good_size_result())
    ps.record_open = AsyncMock()
    ps.record_close = AsyncMock()
    return ps


@pytest.fixture
def mock_rl() -> AsyncMock:
    rl = AsyncMock()
    rl.acquire = AsyncMock(return_value=AcquireResult(allowed=True, headroom=100))
    return rl


@pytest.fixture
def mock_om() -> AsyncMock:
    om = AsyncMock()
    om.check_duplicate = AsyncMock(return_value=None)
    om.create_order = AsyncMock()
    om.transition = AsyncMock()
    return om


@pytest.fixture
def mock_tl() -> AsyncMock:
    tl = AsyncMock()
    tl.log_trade = AsyncMock(return_value=42)
    tl.log_skip = AsyncMock()
    tl.log_outcome = AsyncMock()
    return tl


@pytest.fixture
def mock_rc() -> AsyncMock:
    rc = AsyncMock()
    rc.register_feed = MagicMock()
    rc.start_monitoring = AsyncMock()
    rc.stop_monitoring = AsyncMock()
    rc.report_message = AsyncMock()
    return rc


@pytest.fixture
def mock_telegram() -> AsyncMock:
    tg = AsyncMock()
    tg.send = AsyncMock(return_value=True)
    tg.send_daily_summary = AsyncMock()
    return tg


@pytest.fixture
def contracts() -> list[ContractSpec]:
    return [_make_contract()]


@pytest.fixture
def engine(
    mock_cb: AsyncMock,
    mock_ps: AsyncMock,
    mock_rl: AsyncMock,
    mock_om: AsyncMock,
    mock_tl: AsyncMock,
    mock_rc: AsyncMock,
    mock_telegram: AsyncMock,
    contracts: list[ContractSpec],
) -> PaperTradingEngine:
    """PaperTradingEngine with all internal feeds patched to avoid network calls."""
    with (
        patch("src.core.paper_trading.BinanceFeed"),
        patch("src.core.paper_trading.PolymarketFeed"),
        patch("src.core.paper_trading.SignalEngine"),
    ):
        eng = PaperTradingEngine(
            settings=TEST_SETTINGS,
            contracts=contracts,
            circuit_breaker=mock_cb,
            position_sizer=mock_ps,
            rate_limiter=mock_rl,
            order_manager=mock_om,
            trade_logger=mock_tl,
            reconnection_manager=mock_rc,
            telegram=mock_telegram,
            session_id="test-paper-001",
        )
    return eng


# ---------------------------------------------------------------------------
# Helpers to call gate directly (bypasses mock feed setup)
# ---------------------------------------------------------------------------

async def _run_gate(engine: PaperTradingEngine, signal: EdgeSignal | None = None) -> tuple[bool, str]:
    sig = signal or _make_signal()
    spec = next(c for c in engine._contracts if c.token_id == sig.token_id)
    side = "YES" if sig.edge_direction == "UP" else "NO"
    entry_price = sig.market_prob if side == "YES" else (1.0 - sig.market_prob)
    detected_at = datetime.now(UTC).isoformat()
    return await engine._safety_gate(
        signal=sig,
        spec=spec,
        side=side,
        entry_price=entry_price,
        detected_at=detected_at,
        now_ms=_NOW_MS,
    )


def _make_open_position(
    order_id: str = "paper_abc",
    side: str = "YES",
    shares: int = 100,
    entry_price: float = 0.55,
    size_usd: float = 55.0,
    strike_price: float = _STRIKE,
    resolution_offset_s: int = -1,  # negative = already expired
    market_id: str = "market_001",
) -> PaperPosition:
    res_time = datetime.now(UTC) + timedelta(seconds=resolution_offset_s)
    return PaperPosition(
        order_id=order_id,
        market_id=market_id,
        slug=market_id,
        side=side,
        shares=shares,
        entry_price=entry_price,
        size_usd=size_usd,
        opened_at=datetime.now(UTC).isoformat(),
        resolution_time=res_time,
        strike_price=strike_price,
        signal_edge=0.20,
        session_id="test-paper-001",
    )


# ===========================================================================
# TestSafetyGate
# ===========================================================================


class TestSafetyGate:
    """Safety gate: six checks in order, fail-fast on first block."""

    async def test_all_checks_pass_returns_true(self, engine: PaperTradingEngine) -> None:
        allowed, reason = await _run_gate(engine)
        assert allowed is True
        assert reason == ""

    async def test_circuit_breaker_halted_returns_false(
        self, engine: PaperTradingEngine, mock_cb: AsyncMock
    ) -> None:
        mock_cb.check_can_trade.return_value = (False, "velocity limit hit")
        allowed, reason = await _run_gate(engine)
        assert allowed is False
        assert reason == "circuit_breaker_halted"

    async def test_circuit_breaker_halted_logs_skip(
        self, engine: PaperTradingEngine, mock_cb: AsyncMock, mock_tl: AsyncMock
    ) -> None:
        mock_cb.check_can_trade.return_value = (False, "velocity limit hit")
        await _run_gate(engine)
        mock_tl.log_skip.assert_called_once()
        call_kwargs = mock_tl.log_skip.call_args.kwargs
        assert call_kwargs["skip_reason"] == "circuit_breaker_halted"

    async def test_edge_below_threshold_returns_false(
        self, engine: PaperTradingEngine
    ) -> None:
        low_edge_signal = _make_signal(edge_size=0.02)  # below 5% threshold
        allowed, reason = await _run_gate(engine, low_edge_signal)
        assert allowed is False
        assert reason == "edge_below_threshold"

    async def test_edge_at_threshold_passes(self, engine: PaperTradingEngine) -> None:
        signal = _make_signal(edge_size=0.05)  # exactly at threshold
        allowed, _ = await _run_gate(engine, signal)
        assert allowed is True

    async def test_duplicate_order_returns_false(
        self, engine: PaperTradingEngine
    ) -> None:
        # Simulate an already-open position on the same market
        engine._active_positions["existing_order"] = _make_open_position(
            order_id="existing_order", market_id="market_001"
        )
        allowed, reason = await _run_gate(engine)
        assert allowed is False
        assert reason == "duplicate_order"

    async def test_duplicate_order_logs_skip(
        self, engine: PaperTradingEngine, mock_tl: AsyncMock
    ) -> None:
        engine._active_positions["existing_order"] = _make_open_position(
            order_id="existing_order", market_id="market_001"
        )
        await _run_gate(engine)
        call_kwargs = mock_tl.log_skip.call_args.kwargs
        assert call_kwargs["skip_reason"] == "duplicate_order"

    async def test_position_sizer_blocked_returns_false(
        self, engine: PaperTradingEngine, mock_ps: AsyncMock
    ) -> None:
        mock_ps.calculate_position_size.return_value = _blocked_size_result()
        allowed, reason = await _run_gate(engine)
        assert allowed is False
        assert reason == "daily_loss_limit"

    async def test_position_sizer_blocked_logs_skip(
        self, engine: PaperTradingEngine, mock_ps: AsyncMock, mock_tl: AsyncMock
    ) -> None:
        mock_ps.calculate_position_size.return_value = _blocked_size_result("daily_loss_limit")
        await _run_gate(engine)
        call_kwargs = mock_tl.log_skip.call_args.kwargs
        assert call_kwargs["skip_reason"] == "daily_loss_limit"

    async def test_rate_limited_returns_false(
        self, engine: PaperTradingEngine, mock_rl: AsyncMock
    ) -> None:
        mock_rl.acquire.return_value = AcquireResult(allowed=False, reason="window full")
        allowed, reason = await _run_gate(engine)
        assert allowed is False
        assert reason == "rate_limited"

    async def test_rate_limited_logs_skip(
        self, engine: PaperTradingEngine, mock_rl: AsyncMock, mock_tl: AsyncMock
    ) -> None:
        mock_rl.acquire.return_value = AcquireResult(allowed=False, reason="window full")
        await _run_gate(engine)
        call_kwargs = mock_tl.log_skip.call_args.kwargs
        assert call_kwargs["skip_reason"] == "rate_limited"

    async def test_concurrent_position_cap_returns_false(
        self, engine: PaperTradingEngine
    ) -> None:
        # Fill active positions to the max using distinct market IDs so the
        # per-market duplicate check does not fire before the concurrent cap.
        for i in range(TEST_SETTINGS.pt_max_concurrent_positions):
            engine._active_positions[f"order_{i}"] = _make_open_position(
                order_id=f"order_{i}", market_id=f"other_market_{i}"
            )
        allowed, reason = await _run_gate(engine)
        assert allowed is False
        assert reason == "exposure_limit"

    async def test_checks_run_in_order_cb_before_edge(
        self, engine: PaperTradingEngine, mock_cb: AsyncMock, mock_tl: AsyncMock
    ) -> None:
        """Circuit breaker fires before edge check — only one skip logged."""
        mock_cb.check_can_trade.return_value = (False, "halted")
        low_edge_signal = _make_signal(edge_size=0.02)
        await _run_gate(engine, low_edge_signal)
        assert mock_tl.log_skip.call_count == 1
        assert mock_tl.log_skip.call_args.kwargs["skip_reason"] == "circuit_breaker_halted"


# ===========================================================================
# TestSimulateOrder
# ===========================================================================


class TestSimulateOrder:
    """_simulate_order: state machine, position tracking, safety system updates."""

    async def _run_simulate(
        self,
        engine: PaperTradingEngine,
        side: str = "YES",
        entry_price: float = 0.55,
    ) -> str:
        sig = _make_signal()
        spec = engine._contracts[0]
        size = _good_size_result()
        return await engine._simulate_order(
            signal=sig,
            spec=spec,
            side=side,
            entry_price=entry_price,
            size_result=size,
            detected_at=datetime.now(UTC).isoformat(),
            signal_age_ms=15.0,
            now_ms=_NOW_MS,
        )

    async def test_returns_nonempty_order_id(self, engine: PaperTradingEngine) -> None:
        order_id = await self._run_simulate(engine)
        assert order_id.startswith("paper_")
        assert len(order_id) > 6

    async def test_full_state_machine_transitions(
        self, engine: PaperTradingEngine, mock_om: AsyncMock
    ) -> None:
        from src.safety.order_state import OrderState
        await self._run_simulate(engine)
        # create_order called once
        mock_om.create_order.assert_called_once()
        # transition called 4× (SUBMITTED, PENDING, CONFIRMED, FILLED)
        assert mock_om.transition.call_count == 4
        states = [call.args[1] for call in mock_om.transition.call_args_list]
        assert states == [
            OrderState.SUBMITTED,
            OrderState.PENDING,
            OrderState.CONFIRMED,
            OrderState.FILLED,
        ]

    async def test_position_added_to_active_positions(
        self, engine: PaperTradingEngine
    ) -> None:
        order_id = await self._run_simulate(engine)
        assert order_id in engine._active_positions

    async def test_position_fields_correct(self, engine: PaperTradingEngine) -> None:
        order_id = await self._run_simulate(engine, side="YES", entry_price=0.55)
        pos = engine._active_positions[order_id]
        assert pos.side == "YES"
        assert pos.entry_price == 0.55
        assert pos.shares == 100
        assert pos.size_usd == 100.0
        assert pos.strike_price == _STRIKE
        assert pos.session_id == "test-paper-001"

    async def test_position_sizer_record_open_called(
        self, engine: PaperTradingEngine, mock_ps: AsyncMock
    ) -> None:
        await self._run_simulate(engine)
        mock_ps.record_open.assert_called_once_with("market_001", 100.0)

    async def test_circuit_breaker_record_trade_called(
        self, engine: PaperTradingEngine, mock_cb: AsyncMock
    ) -> None:
        await self._run_simulate(engine)
        mock_cb.record_trade.assert_called_once()

    async def test_trade_logger_called(
        self, engine: PaperTradingEngine, mock_tl: AsyncMock
    ) -> None:
        await self._run_simulate(engine)
        mock_tl.log_trade.assert_called_once()

    async def test_telegram_alert_sent_when_enabled(
        self, engine: PaperTradingEngine, mock_telegram: AsyncMock
    ) -> None:
        await self._run_simulate(engine)
        mock_telegram.send.assert_called()

    async def test_duplicate_order_error_returns_empty_string(
        self, engine: PaperTradingEngine, mock_om: AsyncMock
    ) -> None:
        from src.safety.order_state import DuplicateOrderError
        mock_om.create_order.side_effect = DuplicateOrderError("dup")
        order_id = await self._run_simulate(engine)
        assert order_id == ""

    async def test_exception_returns_empty_string(
        self, engine: PaperTradingEngine, mock_om: AsyncMock
    ) -> None:
        mock_om.create_order.side_effect = RuntimeError("network error")
        order_id = await self._run_simulate(engine)
        assert order_id == ""

    async def test_no_position_on_failure(
        self, engine: PaperTradingEngine, mock_om: AsyncMock
    ) -> None:
        mock_om.create_order.side_effect = RuntimeError("fail")
        await self._run_simulate(engine)
        assert len(engine._active_positions) == 0


# ===========================================================================
# TestResolvePosition
# ===========================================================================


class TestResolvePosition:
    """_resolve_position: P&L maths, win/loss accounting, system updates."""

    async def test_yes_wins_when_price_above_strike(
        self, engine: PaperTradingEngine
    ) -> None:
        engine._last_binance_price = _STRIKE + 500  # above strike
        pos = _make_open_position(side="YES", shares=100, entry_price=0.55)
        engine._active_positions[pos.order_id] = pos
        await engine._resolve_position(pos)
        # 100 × (1.0 - 0.55) × (1 - 0.072) = 100 × 0.45 × 0.928 = 41.76
        assert round(engine._total_pnl, 2) == 41.76
        assert engine._total_wins == 1

    async def test_yes_loses_when_price_below_strike(
        self, engine: PaperTradingEngine
    ) -> None:
        engine._last_binance_price = _STRIKE - 500  # below strike
        pos = _make_open_position(side="YES", shares=100, entry_price=0.55)
        engine._active_positions[pos.order_id] = pos
        await engine._resolve_position(pos)
        # -(100 × 0.55) = -55.0
        assert round(engine._total_pnl, 2) == -55.0
        assert engine._total_wins == 0

    async def test_no_wins_when_price_below_strike(
        self, engine: PaperTradingEngine
    ) -> None:
        engine._last_binance_price = _STRIKE - 500  # below strike → NO wins
        pos = _make_open_position(side="NO", shares=100, entry_price=0.45)
        engine._active_positions[pos.order_id] = pos
        await engine._resolve_position(pos)
        # Win: 100 × (1.0 - 0.45) × (1 - 0.072) = 100 × 0.55 × 0.928 = 51.04
        assert round(engine._total_pnl, 2) == 51.04
        assert engine._total_wins == 1

    async def test_no_loses_when_price_above_strike(
        self, engine: PaperTradingEngine
    ) -> None:
        engine._last_binance_price = _STRIKE + 500  # above strike → YES wins, NO loses
        pos = _make_open_position(side="NO", shares=100, entry_price=0.45)
        engine._active_positions[pos.order_id] = pos
        await engine._resolve_position(pos)
        # Loss: -(100 × 0.45) = -45.0
        assert round(engine._total_pnl, 2) == -45.0
        assert engine._total_wins == 0

    async def test_position_removed_from_active(self, engine: PaperTradingEngine) -> None:
        engine._last_binance_price = _STRIKE + 500
        pos = _make_open_position()
        engine._active_positions[pos.order_id] = pos
        await engine._resolve_position(pos)
        assert pos.order_id not in engine._active_positions

    async def test_circuit_breaker_updated_with_outcome(
        self, engine: PaperTradingEngine, mock_cb: AsyncMock
    ) -> None:
        engine._last_binance_price = _STRIKE + 500
        pos = _make_open_position(side="YES")
        engine._active_positions[pos.order_id] = pos
        await engine._resolve_position(pos)
        mock_cb.record_outcome.assert_called_once()
        call_kwargs = mock_cb.record_outcome.call_args.kwargs
        assert call_kwargs["won"] is True

    async def test_position_sizer_record_close_called(
        self, engine: PaperTradingEngine, mock_ps: AsyncMock
    ) -> None:
        engine._last_binance_price = _STRIKE + 500
        pos = _make_open_position()
        engine._active_positions[pos.order_id] = pos
        await engine._resolve_position(pos)
        mock_ps.record_close.assert_called_once_with(
            market_id="market_001",
            size_usd=pos.size_usd,
            pnl_usd=pytest.approx(41.76, abs=0.01),
        )

    async def test_outcome_logged(
        self, engine: PaperTradingEngine, mock_tl: AsyncMock
    ) -> None:
        engine._last_binance_price = _STRIKE + 500
        pos = _make_open_position()
        engine._active_positions[pos.order_id] = pos
        await engine._resolve_position(pos)
        mock_tl.log_outcome.assert_called_once()
        call_kwargs = mock_tl.log_outcome.call_args.kwargs
        assert call_kwargs["order_id"] == pos.order_id
        assert call_kwargs["outcome"].signal_was_correct is True

    async def test_telegram_win_alert_sent(
        self, engine: PaperTradingEngine, mock_telegram: AsyncMock
    ) -> None:
        engine._last_binance_price = _STRIKE + 500
        pos = _make_open_position(side="YES")
        engine._active_positions[pos.order_id] = pos
        await engine._resolve_position(pos)
        calls = [str(c) for c in mock_telegram.send.call_args_list]
        assert any("WIN" in c for c in calls)

    async def test_telegram_loss_alert_sent(
        self, engine: PaperTradingEngine, mock_telegram: AsyncMock
    ) -> None:
        engine._last_binance_price = _STRIKE - 500
        pos = _make_open_position(side="YES")
        engine._active_positions[pos.order_id] = pos
        await engine._resolve_position(pos)
        calls = [str(c) for c in mock_telegram.send.call_args_list]
        assert any("LOSS" in c for c in calls)

    async def test_fallback_to_strike_when_no_binance_price(
        self, engine: PaperTradingEngine
    ) -> None:
        """When no Binance price known, fall back to strike_price (draw → YES wins)."""
        engine._last_binance_price = 0.0
        pos = _make_open_position(side="YES", strike_price=_STRIKE)
        engine._active_positions[pos.order_id] = pos
        # resolution_price = strike_price → resolved_yes = True → YES wins
        await engine._resolve_position(pos)
        assert engine._total_wins == 1


# ===========================================================================
# TestPositionAccounting
# ===========================================================================


class TestPositionAccounting:
    """Session totals accumulate correctly across multiple positions."""

    async def test_total_pnl_accumulates(self, engine: PaperTradingEngine) -> None:
        engine._last_binance_price = _STRIKE + 500  # all YES positions win

        for i in range(3):
            pos = _make_open_position(
                order_id=f"order_{i}",
                side="YES",
                shares=100,
                entry_price=0.55,
            )
            engine._active_positions[pos.order_id] = pos
            await engine._resolve_position(pos)

        # Each WIN: 100 × 0.45 × 0.928 = 41.76
        assert round(engine._total_pnl, 1) == round(41.76 * 3, 1)

    async def test_total_wins_accumulates(self, engine: PaperTradingEngine) -> None:
        engine._last_binance_price = _STRIKE + 500

        for i in range(5):
            pos = _make_open_position(order_id=f"order_{i}")
            engine._active_positions[pos.order_id] = pos
            await engine._resolve_position(pos)

        assert engine._total_wins == 5

    async def test_mixed_wins_and_losses(self, engine: PaperTradingEngine) -> None:
        # Two YES positions at STRIKE+500 → both win
        for i in range(2):
            pos = _make_open_position(order_id=f"win_{i}", side="YES", entry_price=0.55)
            engine._active_positions[pos.order_id] = pos
            engine._last_binance_price = _STRIKE + 500
            await engine._resolve_position(pos)

        # One YES position at STRIKE-500 → loses
        loss_pos = _make_open_position(order_id="loss_0", side="YES", entry_price=0.55)
        engine._active_positions[loss_pos.order_id] = loss_pos
        engine._last_binance_price = _STRIKE - 500
        await engine._resolve_position(loss_pos)

        assert engine._total_wins == 2
        assert engine._total_trades == 0  # _total_trades updated by _on_signal, not resolve
        assert round(engine._total_pnl, 2) == round(41.76 * 2 - 55.0, 2)

    async def test_all_positions_cleared_after_resolution(
        self, engine: PaperTradingEngine
    ) -> None:
        engine._last_binance_price = _STRIKE + 500

        for i in range(4):
            pos = _make_open_position(order_id=f"order_{i}")
            engine._active_positions[pos.order_id] = pos
            await engine._resolve_position(pos)

        assert len(engine._active_positions) == 0

    async def test_check_resolutions_only_resolves_expired(
        self, engine: PaperTradingEngine
    ) -> None:
        engine._last_binance_price = _STRIKE + 500

        # One expired, one not expired
        expired = _make_open_position(order_id="expired", resolution_offset_s=-1)
        future = _make_open_position(
            order_id="future",
            resolution_offset_s=300,  # 5 minutes in the future
        )
        engine._active_positions["expired"] = expired
        engine._active_positions["future"] = future

        await engine._check_resolutions()

        assert "expired" not in engine._active_positions
        assert "future" in engine._active_positions


# ===========================================================================
# TestGetStatus
# ===========================================================================


class TestGetStatus:
    """get_status returns correct dashboard dict."""

    async def test_status_fields_present(self, engine: PaperTradingEngine) -> None:
        engine._running = True
        engine._start_time = 0.0
        status = await engine.get_status()
        assert "session_id" in status
        assert "running" in status
        assert "open_positions" in status
        assert "total_trades" in status
        assert "total_wins" in status
        assert "total_pnl_usd" in status
        assert "win_rate" in status
        assert "uptime_seconds" in status

    async def test_session_id_matches(self, engine: PaperTradingEngine) -> None:
        status = await engine.get_status()
        assert status["session_id"] == "test-paper-001"

    async def test_win_rate_zero_when_no_trades(self, engine: PaperTradingEngine) -> None:
        status = await engine.get_status()
        assert status["win_rate"] == 0.0

    async def test_win_rate_calculated_correctly(self, engine: PaperTradingEngine) -> None:
        engine._total_trades = 10
        engine._total_wins = 7
        status = await engine.get_status()
        assert status["win_rate"] == pytest.approx(0.7, abs=1e-4)

    async def test_pnl_rounded_to_4dp(self, engine: PaperTradingEngine) -> None:
        engine._total_pnl = 123.456789
        status = await engine.get_status()
        assert status["total_pnl_usd"] == 123.4568

    async def test_open_positions_count(self, engine: PaperTradingEngine) -> None:
        engine._active_positions["a"] = _make_open_position(order_id="a")
        engine._active_positions["b"] = _make_open_position(order_id="b")
        status = await engine.get_status()
        assert status["open_positions"] == 2


# ===========================================================================
# TestPendingMarketsRaceCondition
# ===========================================================================


class TestPendingMarketsRaceCondition:
    """_pending_markets prevents duplicate positions from concurrent tasks.

    The race condition: multiple asyncio tasks spawned for the same market
    all read _active_positions as empty before any of them writes to it.
    _pending_markets is updated without an intervening await so the GIL
    guarantees only one task can claim a market at a time.
    """

    async def test_second_concurrent_task_returns_immediately(
        self, engine: PaperTradingEngine
    ) -> None:
        """If a market is already pending, _on_signal exits before the gate."""
        contract = _make_contract()
        engine._contracts = [contract]
        signal = _make_signal()

        # Pre-claim the market as if another task is in flight
        engine._pending_markets.add(contract.market_id)

        with patch.object(engine, "_safety_gate", new=AsyncMock()) as mock_gate:
            await engine._on_signal(signal, _NOW_MS)
            mock_gate.assert_not_called()

    async def test_pending_market_cleared_after_gate_rejects(
        self, engine: PaperTradingEngine, mock_cb: AsyncMock
    ) -> None:
        """Claim is released even when the safety gate rejects the signal."""
        contract = _make_contract()
        engine._contracts = [contract]
        signal = _make_signal()

        mock_cb.check_can_trade.return_value = (False, "halted")

        await engine._on_signal(signal, _NOW_MS)

        # Claim must be released so the next signal for this market can proceed
        assert contract.market_id not in engine._pending_markets

    async def test_pending_market_cleared_after_success(
        self, engine: PaperTradingEngine, mock_om: AsyncMock
    ) -> None:
        """Claim is released after a position is successfully opened."""
        contract = _make_contract()
        engine._contracts = [contract]
        signal = _make_signal()

        await engine._on_signal(signal, _NOW_MS)

        assert contract.market_id not in engine._pending_markets

    async def test_concurrent_tasks_only_one_position_created(
        self, engine: PaperTradingEngine
    ) -> None:
        """Two concurrent _on_signal calls for the same market create at most one position."""
        contract = _make_contract()
        engine._contracts = [contract]
        signal = _make_signal()

        # Run two concurrent tasks for the same market
        await asyncio.gather(
            engine._on_signal(signal, _NOW_MS),
            engine._on_signal(signal, _NOW_MS),
        )

        # At most one position should have been created
        positions_on_market = [
            p for p in engine._active_positions.values()
            if p.market_id == contract.market_id
        ]
        assert len(positions_on_market) <= 1
