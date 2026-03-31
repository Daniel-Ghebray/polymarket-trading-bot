"""Tests for the signal engine.

Validates: probability calculation, edge detection,
threshold filtering, signal schema.

Test scenarios from docs/specs/edge-validator.md.
"""

import pytest

from src.core.signal_engine import (
    ContractSpec,
    SignalEngine,
    calculate_true_probability,
    compute_edge,
)

# ---------------------------------------------------------------------------
# True probability calculation
# ---------------------------------------------------------------------------


class TestCalculateTrueProbability:
    """Tests for the Black-Scholes binary option probability model."""

    def test_above_strike_short_time(self) -> None:
        """Price well above strike with little time → high probability."""
        prob = calculate_true_probability(
            current_price=89240.0,
            strike_price=87000.0,
            time_to_resolution_minutes=5.0,
        )
        assert prob > 0.90, f"Expected >0.90 for near-certain YES, got {prob}"

    def test_just_above_strike_long_time(self) -> None:
        """Price barely above strike with lots of time → near 50%."""
        prob = calculate_true_probability(
            current_price=87100.0,
            strike_price=87000.0,
            time_to_resolution_minutes=60.0,
        )
        assert 0.45 <= prob <= 0.60, f"Expected ~0.52 for ambiguous case, got {prob}"

    def test_below_strike(self) -> None:
        """Price below strike → probability below 0.5."""
        prob = calculate_true_probability(
            current_price=86500.0,
            strike_price=87000.0,
            time_to_resolution_minutes=60.0,
        )
        assert prob < 0.50, f"Expected <0.50 for below strike, got {prob}"

    def test_at_resolution_above(self) -> None:
        """At resolution time with price above strike → probability = 1.0."""
        prob = calculate_true_probability(
            current_price=90000.0,
            strike_price=87000.0,
            time_to_resolution_minutes=0.0,
        )
        assert prob == 1.0

    def test_at_resolution_below(self) -> None:
        """At resolution time with price below strike → probability = 0.0."""
        prob = calculate_true_probability(
            current_price=86000.0,
            strike_price=87000.0,
            time_to_resolution_minutes=0.0,
        )
        assert prob == 0.0

    def test_past_resolution(self) -> None:
        """Negative time to resolution is treated as resolved."""
        prob = calculate_true_probability(
            current_price=90000.0,
            strike_price=87000.0,
            time_to_resolution_minutes=-5.0,
        )
        assert prob == 1.0

    def test_probability_bounded_zero_to_one(self) -> None:
        """Output must always be in [0, 1] regardless of extreme inputs."""
        extreme_cases = [
            (200000.0, 87000.0, 60.0),
            (1000.0, 87000.0, 60.0),
            (87000.0, 87000.0, 0.001),
        ]
        for price, strike, mins in extreme_cases:
            prob = calculate_true_probability(price, strike, mins)
            assert 0.0 <= prob <= 1.0, f"Out of range: {prob} for {price}/{strike}/{mins}"

    def test_invalid_current_price_raises(self) -> None:
        """Non-positive current_price must raise ValueError."""
        with pytest.raises(ValueError, match="current_price"):
            calculate_true_probability(0.0, 87000.0, 60.0)

    def test_invalid_strike_price_raises(self) -> None:
        """Non-positive strike_price must raise ValueError."""
        with pytest.raises(ValueError, match="strike_price"):
            calculate_true_probability(89000.0, -1.0, 60.0)

    def test_returns_rounded_to_4dp(self) -> None:
        """Return value must be rounded to 4 decimal places."""
        prob = calculate_true_probability(89240.0, 87000.0, 60.0)
        assert prob == round(prob, 4)

    def test_higher_volatility_widens_distribution(self) -> None:
        """Higher volatility → probability closer to 0.5 for same inputs."""
        prob_low_vol = calculate_true_probability(89240.0, 87000.0, 60.0, volatility=0.01)
        prob_high_vol = calculate_true_probability(89240.0, 87000.0, 60.0, volatility=0.10)
        # Higher vol means more uncertainty → closer to 0.5 from above
        assert prob_high_vol < prob_low_vol, (
            f"Higher vol should reduce probability above 0.5, "
            f"low={prob_low_vol}, high={prob_high_vol}"
        )


# ---------------------------------------------------------------------------
# Edge computation
# ---------------------------------------------------------------------------


class TestComputeEdge:
    """Tests for the edge detection logic."""

    def test_yes_edge_above_thresholds(self) -> None:
        """true_prob=0.67, market=0.45 → edge=0.22, direction=YES."""
        edge, direction, above_min, above_log = compute_edge(
            true_prob=0.67,
            market_prob=0.45,
            min_edge_threshold=0.03,
            observation_log_threshold=0.01,
        )
        assert edge == pytest.approx(0.22, abs=0.001)
        assert direction == "UP"
        assert above_min is True
        assert above_log is True

    def test_no_edge(self) -> None:
        """true_prob=0.30, market=0.55 → edge=0.25, direction=NO."""
        edge, direction, above_min, above_log = compute_edge(
            true_prob=0.30,
            market_prob=0.55,
            min_edge_threshold=0.03,
            observation_log_threshold=0.01,
        )
        assert edge == pytest.approx(0.25, abs=0.001)
        assert direction == "DOWN"
        assert above_min is True
        assert above_log is True

    def test_edge_below_min_threshold(self) -> None:
        """Edge of 2% < 3% min threshold → above_min_threshold=False."""
        edge, _, above_min, above_log = compute_edge(
            true_prob=0.52,
            market_prob=0.50,
            min_edge_threshold=0.03,
            observation_log_threshold=0.01,
        )
        assert edge == pytest.approx(0.02, abs=0.001)
        assert above_min is False
        assert above_log is True  # Still above 1% log threshold

    def test_edge_below_log_threshold(self) -> None:
        """Edge of 0.5% < 1% log threshold → both flags False."""
        _, _, above_min, above_log = compute_edge(
            true_prob=0.505,
            market_prob=0.500,
            min_edge_threshold=0.03,
            observation_log_threshold=0.01,
        )
        assert above_min is False
        assert above_log is False

    def test_exact_threshold_boundary(self) -> None:
        """Edge exactly at min_threshold → above_min_threshold=True."""
        _, _, above_min, _ = compute_edge(
            true_prob=0.53,
            market_prob=0.50,
            min_edge_threshold=0.03,
            observation_log_threshold=0.01,
        )
        assert above_min is True

    def test_edge_rounded_to_4dp(self) -> None:
        """Returned edge_size must be rounded to 4 decimal places."""
        edge, _, _, _ = compute_edge(0.6789, 0.4321, 0.03, 0.01)
        assert edge == round(edge, 4)


# ---------------------------------------------------------------------------
# SignalEngine.process_price
# ---------------------------------------------------------------------------


def _make_spec(
    token_id: str = "tok_yes",
    strike: float = 87000.0,
    resolution_ms: int = 9_999_999_999_000,  # Far future
) -> ContractSpec:
    """Build a minimal ContractSpec for testing."""
    return ContractSpec(
        token_id=token_id,
        market_id="mkt_btc_87k",
        market_question="Will BTC be above $87,000?",
        strike_price=strike,
        resolution_time_iso="2099-01-01T00:00:00Z",
        resolution_timestamp_ms=resolution_ms,
    )


class TestSignalEngine:
    """Tests for the SignalEngine orchestration class."""

    def _engine(
        self,
        specs: list[ContractSpec] | None = None,
        min_edge: float = 0.03,
        log_threshold: float = 0.01,
        volatility: float = 0.06,
    ) -> SignalEngine:
        """Build a SignalEngine with sensible test defaults."""
        return SignalEngine(
            contracts=specs or [_make_spec()],
            min_edge_threshold=min_edge,
            observation_log_threshold=log_threshold,
            volatility=volatility,
        )

    def test_returns_signal_when_edge_above_threshold(self) -> None:
        """BTC well above strike with low market price → signal produced."""
        spec = _make_spec(strike=87000.0)
        engine = self._engine(specs=[spec], volatility=0.06)
        now_ms = 1_700_000_000_000

        signals = engine.process_price(
            price=89240.0,
            exchange_timestamp_ms=now_ms - 20,
            received_at_ms=now_ms - 10,
            market_prices={"tok_yes": 0.45},
            now_ms=now_ms,
        )
        assert len(signals) == 1
        sig = signals[0]
        assert sig.token_id == "tok_yes"
        assert sig.edge_direction == "UP"
        assert sig.edge_size > 0.03
        assert sig.above_min_threshold is True

    def test_no_signal_when_no_market_price(self) -> None:
        """Missing Polymarket price → no signal produced."""
        engine = self._engine()
        now_ms = 1_700_000_000_000
        signals = engine.process_price(
            price=89240.0,
            exchange_timestamp_ms=now_ms,
            received_at_ms=now_ms,
            market_prices={},
            now_ms=now_ms,
        )
        assert signals == []

    def test_no_signal_when_edge_below_log_threshold(self) -> None:
        """Edge below log threshold → not included in output."""
        spec = _make_spec(strike=87000.0)
        # Set log_threshold so high that nothing qualifies
        engine = self._engine(specs=[spec], volatility=0.06, log_threshold=0.99)
        now_ms = 1_700_000_000_000
        signals = engine.process_price(
            price=89240.0,
            exchange_timestamp_ms=now_ms,
            received_at_ms=now_ms,
            market_prices={"tok_yes": 0.65},
            now_ms=now_ms,
        )
        assert signals == []

    def test_above_min_threshold_flag_correctly_false(self) -> None:
        """Signal above log but below min threshold has above_min=False."""
        spec = _make_spec(strike=87000.0)
        # min_edge very high so it won't be met
        engine = self._engine(specs=[spec], min_edge=0.95, log_threshold=0.01, volatility=0.06)
        now_ms = 1_700_000_000_000
        signals = engine.process_price(
            price=89240.0,
            exchange_timestamp_ms=now_ms,
            received_at_ms=now_ms,
            market_prices={"tok_yes": 0.75},
            now_ms=now_ms,
        )
        if signals:
            assert signals[0].above_min_threshold is False
            assert signals[0].above_log_threshold is True

    def test_skips_past_resolution_contract(self) -> None:
        """Contract past its resolution time → no signal."""
        spec = _make_spec(resolution_ms=1_000)  # In the past
        engine = self._engine(specs=[spec])
        now_ms = 1_700_000_000_000
        signals = engine.process_price(
            price=89240.0,
            exchange_timestamp_ms=now_ms,
            received_at_ms=now_ms,
            market_prices={"tok_yes": 0.10},
            now_ms=now_ms,
        )
        assert signals == []

    def test_signal_schema_completeness(self) -> None:
        """Every field on EdgeSignal is populated (no zeros for key fields)."""
        spec = _make_spec(strike=87000.0)
        engine = self._engine(specs=[spec], volatility=0.06)
        now_ms = 1_700_000_000_000

        signals = engine.process_price(
            price=89240.0,
            exchange_timestamp_ms=now_ms - 30,
            received_at_ms=now_ms - 10,
            market_prices={"tok_yes": 0.45},
            now_ms=now_ms,
        )
        assert len(signals) == 1
        sig = signals[0]

        assert sig.token_id == "tok_yes"
        assert sig.market_id == "mkt_btc_87k"
        assert sig.binance_price == 89240.0
        assert 0.0 < sig.true_prob <= 1.0
        assert sig.market_prob == 0.45
        assert sig.edge_size > 0
        assert sig.edge_direction in ("UP", "DOWN")
        assert isinstance(sig.above_min_threshold, bool)
        assert isinstance(sig.above_log_threshold, bool)
        assert sig.binance_timestamp_ms == now_ms - 30
        assert sig.total_latency_ms == 30

    def test_multiple_contracts_independent(self) -> None:
        """Multiple contracts each receive an independent signal evaluation."""
        specs = [
            _make_spec(token_id="tok_a", strike=87000.0),
            _make_spec(token_id="tok_b", strike=90000.0),
        ]
        engine = self._engine(specs=specs, volatility=0.06)
        now_ms = 1_700_000_000_000
        signals = engine.process_price(
            price=89240.0,
            exchange_timestamp_ms=now_ms,
            received_at_ms=now_ms,
            market_prices={"tok_a": 0.45, "tok_b": 0.45},
            now_ms=now_ms,
        )
        token_ids = {s.token_id for s in signals}
        # tok_a (strike 87k): BTC well above → edge expected
        assert "tok_a" in token_ids

    def test_only_token_in_market_prices_produces_signal(self) -> None:
        """Only tokens present in market_prices dict are evaluated."""
        specs = [
            _make_spec(token_id="tok_a"),
            _make_spec(token_id="tok_b"),
        ]
        engine = self._engine(specs=specs)
        now_ms = 1_700_000_000_000
        # Only provide price for tok_a
        signals = engine.process_price(
            price=89240.0,
            exchange_timestamp_ms=now_ms,
            received_at_ms=now_ms,
            market_prices={"tok_a": 0.45},
            now_ms=now_ms,
        )
        token_ids = {s.token_id for s in signals}
        assert "tok_b" not in token_ids
