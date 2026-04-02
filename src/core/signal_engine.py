"""Signal engine — converts Binance price updates into edge signals.

Calculates the true probability that a binary Polymarket contract resolves
YES, given the current crypto price and time to resolution. Compares the
true probability to the Polymarket market price to determine the edge.

This module is on the CRITICAL PATH — pure math, no I/O, no LLM calls.

True probability model:
    Simplified Black-Scholes for binary options (digital cash-or-nothing).
    Uses the standard normal CDF approximation via math.erf.
    More sophisticated models can be added after edge validation confirms
    the edge is real and worth optimising.
"""

import logging
from dataclasses import dataclass
from math import erf, sqrt

logger = logging.getLogger(__name__)

# sqrt(2) precomputed — used in every probability calculation
_SQRT2 = sqrt(2)


@dataclass(frozen=True)
class EdgeSignal:
    """A computed edge between true probability and market price.

    Attributes:
        token_id: Polymarket outcome token ID this signal applies to.
        market_id: Parent market condition ID.
        binance_price: BTC price from Binance at signal detection time.
        true_prob: Model-calculated probability of YES resolution (0–1).
        market_prob: Polymarket mid-price at signal detection time (0–1).
        edge_size: Absolute difference: |true_prob - market_prob|.
        edge_direction: "YES" if true_prob > market_prob, else "NO".
        above_min_threshold: True if edge_size >= min_edge_threshold.
        above_log_threshold: True if edge_size >= observation_log_threshold.
        binance_timestamp_ms: Exchange timestamp of the Binance price.
        polymarket_fetched_at_ms: When the Polymarket price was last fetched.
        total_latency_ms: Approx time from Binance event to this signal (ms).
    """

    token_id: str
    market_id: str
    binance_price: float
    true_prob: float
    market_prob: float
    edge_size: float
    edge_direction: str
    above_min_threshold: bool
    above_log_threshold: bool
    binance_timestamp_ms: int
    polymarket_fetched_at_ms: int
    total_latency_ms: int


@dataclass(frozen=True)
class ContractSpec:
    """Specification for a binary "price above X" Polymarket contract.

    Attributes:
        token_id: Polymarket outcome token ID (YES side).
        market_id: Parent market condition ID.
        market_question: Human-readable question string.
        strike_price: The price threshold (e.g. 87000.0 for "BTC > $87k").
        resolution_time_iso: ISO-8601 string of the resolution datetime.
        resolution_timestamp_ms: Unix ms of resolution_time_iso (pre-parsed).
    """

    token_id: str
    market_id: str
    market_question: str
    strike_price: float
    resolution_time_iso: str
    resolution_timestamp_ms: int


def calculate_true_probability(
    current_price: float,
    strike_price: float,
    time_to_resolution_minutes: float,
    volatility: float = 0.02,
) -> float:
    """Calculate the true probability that price is above strike at resolution.

    Uses a simplified Black-Scholes digital option model. Maps the
    distance from the strike (in volatility units) to a probability via
    the standard normal CDF approximation.

    For Polymarket "Up/Down" markets (resolved by Chainlink Data Streams),
    strike_price should be the BTC/USD opening price at the start of the
    period. The function then returns P(price_at_resolution >= opening_price),
    i.e. the true probability that the market resolves UP.

    Args:
        current_price: Current asset price (e.g. BTC/USDT from Binance).
        strike_price: Opening price of the period (for Up/Down markets) or
            a fixed threshold (for "above $X" markets).
        time_to_resolution_minutes: Minutes until contract resolves.
        volatility: Short-term annualised-equivalent vol fraction (default 0.02).

    Returns:
        Probability in [0.0, 1.0] that the asset price is above strike
        at resolution. Returns 1.0 if already at/past resolution.

    Raises:
        ValueError: If current_price or strike_price is non-positive.
    """
    if current_price <= 0:
        raise ValueError(f"current_price must be positive, got {current_price}")
    if strike_price <= 0:
        raise ValueError(f"strike_price must be positive, got {strike_price}")

    if time_to_resolution_minutes <= 0:
        # At or past resolution — outcome is determined by current price
        return 1.0 if current_price > strike_price else 0.0

    distance_pct = (current_price - strike_price) / strike_price
    vol_adjustment = volatility * (time_to_resolution_minutes / 60.0) ** 0.5

    if vol_adjustment == 0.0:
        return 1.0 if distance_pct > 0 else 0.0

    z_score = distance_pct / vol_adjustment
    probability = 0.5 * (1.0 + erf(z_score / _SQRT2))
    return round(min(max(probability, 0.0), 1.0), 4)


def compute_edge(
    true_prob: float,
    market_prob: float,
    min_edge_threshold: float,
    observation_log_threshold: float,
) -> tuple[float, str, bool, bool]:
    """Compute edge metrics from true and market probabilities.

    Args:
        true_prob: Model probability of YES (0–1).
        market_prob: Polymarket mid-price / market probability (0–1).
        min_edge_threshold: Edge size required to flag as a trading signal.
        observation_log_threshold: Edge size required to log for analysis.

    Returns:
        Tuple of (edge_size, edge_direction, above_min_threshold, above_log_threshold).
        edge_direction is "UP" if true_prob > market_prob (favour the UP/YES
        side), else "DOWN". For "above $X" markets UP/DOWN map to YES/NO.
    """
    edge_size = round(abs(true_prob - market_prob), 4)
    edge_direction = "UP" if true_prob > market_prob else "DOWN"
    above_min = edge_size >= min_edge_threshold
    above_log = edge_size >= observation_log_threshold
    return edge_size, edge_direction, above_min, above_log


class SignalEngine:
    """Converts price updates into EdgeSignal objects.

    Holds the set of active ContractSpecs and computes a signal for each
    on every Binance price update. Pure computation — no I/O.

    Example:
        engine = SignalEngine(
            contracts=[spec1, spec2],
            min_edge_threshold=0.03,
            observation_log_threshold=0.01,
            volatility=0.02,
        )
        signals = engine.process_price(
            price=89240.0,
            exchange_timestamp_ms=1711389781000,
            received_at_ms=1711389781012,
        )
    """

    def __init__(
        self,
        contracts: list[ContractSpec],
        min_edge_threshold: float,
        observation_log_threshold: float,
        volatility: float,
    ) -> None:
        """Initialise the engine with contract specs and thresholds.

        Args:
            contracts: Active contracts to evaluate on each price update.
            min_edge_threshold: Minimum edge to flag as a trading-worthy signal.
            observation_log_threshold: Minimum edge to log for analysis.
            volatility: BTC short-term volatility estimate (fraction).
        """
        self._contracts = contracts
        self._min_edge_threshold = min_edge_threshold
        self._observation_log_threshold = observation_log_threshold
        self._volatility = volatility

    def process_price(
        self,
        price: float,
        exchange_timestamp_ms: int,
        received_at_ms: int,
        market_prices: dict[str, float],
        now_ms: int,
    ) -> list[EdgeSignal]:
        """Compute edge signals for all active contracts against a new price.

        Args:
            price: Current BTC price from Binance.
            exchange_timestamp_ms: Exchange-side timestamp of the price (ms).
            received_at_ms: Local timestamp when price was received (ms).
            market_prices: Dict of token_id → current Polymarket mid-price.
            now_ms: Current local timestamp in milliseconds.

        Returns:
            List of EdgeSignal objects — one per contract with edge above
            observation_log_threshold. Empty list if no edges qualify.
        """
        signals: list[EdgeSignal] = []

        for spec in self._contracts:
            market_prob = market_prices.get(spec.token_id)
            if market_prob is None:
                continue

            time_to_res = self._minutes_to_resolution(spec.resolution_timestamp_ms, now_ms)
            if time_to_res < 0:
                logger.debug(
                    "Contract past resolution, skipping",
                    extra={"token_id": spec.token_id},
                )
                continue

            try:
                true_prob = calculate_true_probability(
                    current_price=price,
                    strike_price=spec.strike_price,
                    time_to_resolution_minutes=time_to_res,
                    volatility=self._volatility,
                )
            except ValueError as exc:
                logger.warning(
                    "True probability calculation failed",
                    extra={"error": str(exc), "token_id": spec.token_id},
                )
                continue

            edge_size, direction, above_min, above_log = compute_edge(
                true_prob=true_prob,
                market_prob=market_prob,
                min_edge_threshold=self._min_edge_threshold,
                observation_log_threshold=self._observation_log_threshold,
            )

            if not above_log:
                continue

            signal = EdgeSignal(
                token_id=spec.token_id,
                market_id=spec.market_id,
                binance_price=price,
                true_prob=true_prob,
                market_prob=market_prob,
                edge_size=edge_size,
                edge_direction=direction,
                above_min_threshold=above_min,
                above_log_threshold=above_log,
                binance_timestamp_ms=exchange_timestamp_ms,
                polymarket_fetched_at_ms=0,  # caller fills in from cache metadata
                total_latency_ms=now_ms - exchange_timestamp_ms,
            )
            signals.append(signal)

        return signals

    def update_contracts(self, new_contracts: list[ContractSpec]) -> None:
        """Replace the active contract set for the current period.

        Safe to call from the rotation loop while process_price is running —
        asyncio is single-threaded so assignment is atomic.

        Args:
            new_contracts: Replacement list of ContractSpec objects.
        """
        self._contracts = new_contracts
        logger.info("Signal engine contracts updated", extra={"count": len(new_contracts)})

    @staticmethod
    def _minutes_to_resolution(resolution_timestamp_ms: int, now_ms: int) -> float:
        """Compute minutes remaining until contract resolution.

        Args:
            resolution_timestamp_ms: Contract resolution time in Unix ms.
            now_ms: Current time in Unix ms.

        Returns:
            Float minutes remaining; negative if already past resolution.
        """
        return (resolution_timestamp_ms - now_ms) / 60_000.0
