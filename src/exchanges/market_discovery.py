"""Gamma API market discovery — auto-discover active BTC price contracts.

Queries https://gamma-api.polymarket.com/markets to find binary
"Will BTC be above $X?" contracts that resolve within a short window
(5 min, 15 min, 1 hour, 4 hour).

Used at startup when TARGET_MARKETS is not set in the environment.
All errors are logged and return empty lists — discovery failures never
crash the validator.
"""

import logging
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import aiohttp

from src.core.signal_engine import ContractSpec

logger = logging.getLogger(__name__)

_REQUEST_TIMEOUT_S = 10.0
_MARKETS_LIMIT = 100

# BTC price market detection
_BTC_KEYWORDS = ("btc", "bitcoin")
_PRICE_KEYWORDS = ("above", "over", "exceed", "higher than", "reach", "hit")
_STRIKE_RE = re.compile(r"\$\s*([\d,]+(?:\.\d+)?)")

# Resolution window bounds
_MIN_TTR_MINUTES = 5.0  # Never trade markets resolving in under 5 min
_MAX_TTR_MINUTES = 240.0  # 4 hours


@dataclass(frozen=True)
class DiscoveredMarket:
    """Parsed market data from the Gamma API, pre-validated.

    Attributes:
        condition_id: Polymarket market condition ID.
        question: Human-readable market question.
        end_date_iso: ISO-8601 resolution datetime string.
        yes_token_id: YES outcome token ID (used for price polling).
        strike_price: Extracted USD strike price from the question.
        time_to_resolution_minutes: Minutes until market resolves.
        liquidity_usd: Total market liquidity in USD.
    """

    condition_id: str
    question: str
    end_date_iso: str
    yes_token_id: str
    strike_price: float
    time_to_resolution_minutes: float
    liquidity_usd: float


async def discover_btc_contracts(
    gamma_base_url: str = "https://gamma-api.polymarket.com",
    max_resolution_hours: float = 4.0,
    min_liquidity_usd: float = 100.0,
) -> list[ContractSpec]:
    """Query the Gamma API and return active BTC price contracts.

    Filters for markets that are:
    - Active and not closed
    - BTC price-directional ("Will BTC be above $X?")
    - Resolving within max_resolution_hours (and at least 5 minutes away)
    - Above the min_liquidity_usd threshold

    Args:
        gamma_base_url: Gamma API base URL.
        max_resolution_hours: Upper bound on time-to-resolution in hours.
        min_liquidity_usd: Minimum market liquidity required.

    Returns:
        ContractSpec list sorted by time-to-resolution (shortest first).
        Empty list if discovery fails or no matching markets found.
    """
    raw_markets = await _fetch_active_markets(gamma_base_url)
    if not raw_markets:
        logger.warning("Gamma API returned no markets — cannot auto-discover contracts")
        return []

    now_ms = int(time.time() * 1000)
    max_minutes = max_resolution_hours * 60.0

    discovered: list[DiscoveredMarket] = []
    for raw in raw_markets:
        market = _parse_market(raw, now_ms, max_minutes, min_liquidity_usd)
        if market is not None:
            discovered.append(market)

    if not discovered:
        logger.warning(
            "No BTC price contracts found matching discovery filters",
            extra={
                "markets_checked": len(raw_markets),
                "max_resolution_hours": max_resolution_hours,
                "min_liquidity_usd": min_liquidity_usd,
            },
        )
        return []

    discovered.sort(key=lambda m: m.time_to_resolution_minutes)
    logger.info("Auto-discovered BTC contracts", extra={"count": len(discovered)})
    for m in discovered:
        logger.info(
            "  %s | strike=$%.0f | T-%.0fmin | liquidity=$%.0f",
            m.question[:70],
            m.strike_price,
            m.time_to_resolution_minutes,
            m.liquidity_usd,
        )
    return [_to_contract_spec(m) for m in discovered]


async def _fetch_active_markets(gamma_base_url: str) -> list[dict[str, Any]]:
    """Fetch active, non-closed markets from the Gamma API.

    Args:
        gamma_base_url: Gamma API base URL.

    Returns:
        List of raw market dicts, or empty list on any error.
    """
    url = f"{gamma_base_url.rstrip('/')}/markets"
    params = {"active": "true", "closed": "false", "limit": str(_MARKETS_LIMIT)}
    try:
        timeout = aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT_S)
        async with (
            aiohttp.ClientSession(timeout=timeout) as session,
            session.get(url, params=params) as resp,
        ):
            if resp.status != 200:  # noqa: PLR2004
                logger.error(
                    "Gamma API returned non-200",
                    extra={"status": resp.status, "url": url},
                )
                return []
            data: Any = await resp.json()
            if isinstance(data, list):
                return data
            if isinstance(data, dict) and "data" in data:
                return list(data["data"])
            logger.warning(
                "Unexpected Gamma API response shape",
                extra={"type": type(data).__name__},
            )
            return []
    except (aiohttp.ClientError, TimeoutError) as exc:
        logger.error("Gamma API fetch failed", extra={"error": str(exc)})
        return []


def _parse_market(
    raw: dict[str, Any],
    now_ms: int,
    max_resolution_minutes: float,
    min_liquidity_usd: float,
) -> DiscoveredMarket | None:
    """Validate and parse one Gamma API market dict.

    Returns None if the market fails any filter (wrong type, bad TTR,
    low liquidity, unparseable strike price, or missing token ID).

    Args:
        raw: Raw market dict from the Gamma API.
        now_ms: Current time in milliseconds.
        max_resolution_minutes: Upper bound on time-to-resolution.
        min_liquidity_usd: Minimum liquidity required.

    Returns:
        DiscoveredMarket on success, None on any filter failure.
    """
    try:
        question = str(raw.get("question", ""))
        if not _is_btc_price_market(question):
            return None

        end_date_iso = str(raw.get("endDateIso") or raw.get("endDate") or "")
        if not end_date_iso:
            return None

        ttr = _time_to_resolution_minutes(end_date_iso, now_ms)
        if ttr is None or ttr < _MIN_TTR_MINUTES or ttr > max_resolution_minutes:
            return None

        liquidity = float(raw.get("liquidity") or raw.get("liquidityNum") or 0.0)
        if liquidity < min_liquidity_usd:
            return None

        strike = _parse_strike_price(question)
        if strike is None or strike <= 0.0:
            return None

        yes_token_id = _extract_yes_token_id(raw)
        if not yes_token_id:
            return None

        condition_id = str(raw.get("conditionId") or raw.get("id") or "")
        if not condition_id:
            return None

        return DiscoveredMarket(
            condition_id=condition_id,
            question=question,
            end_date_iso=end_date_iso,
            yes_token_id=yes_token_id,
            strike_price=strike,
            time_to_resolution_minutes=ttr,
            liquidity_usd=liquidity,
        )
    except (KeyError, TypeError, ValueError) as exc:
        logger.debug("Failed to parse Gamma market entry", extra={"error": str(exc)})
        return None


def _is_btc_price_market(question: str) -> bool:
    """Return True if the question describes a BTC price-directional market.

    Args:
        question: Market question string.

    Returns:
        True if both a BTC keyword and a price-direction keyword are present.
    """
    lower = question.lower()
    has_btc = any(kw in lower for kw in _BTC_KEYWORDS)
    has_price_direction = any(kw in lower for kw in _PRICE_KEYWORDS) or "$" in lower
    return has_btc and has_price_direction


def _parse_strike_price(question: str) -> float | None:
    """Extract the USD dollar strike price from a market question.

    Handles "$90,000", "$90000", "$90,500.50".

    Args:
        question: Market question string.

    Returns:
        Strike price as float, or None if no dollar amount found.
    """
    match = _STRIKE_RE.search(question)
    if match is None:
        return None
    try:
        return float(match.group(1).replace(",", ""))
    except ValueError:
        return None


def _time_to_resolution_minutes(end_date_iso: str, now_ms: int) -> float | None:
    """Calculate minutes from now until market resolution.

    Args:
        end_date_iso: ISO-8601 resolution datetime string.
        now_ms: Current time in milliseconds.

    Returns:
        Minutes until resolution, or None if the date cannot be parsed.
    """
    try:
        end_dt = datetime.fromisoformat(end_date_iso.replace("Z", "+00:00"))
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=UTC)
        end_ms = end_dt.timestamp() * 1000
        return (end_ms - now_ms) / 60_000.0
    except (ValueError, OSError):
        return None


def _extract_yes_token_id(raw: dict[str, Any]) -> str:
    """Extract the YES outcome token ID from a Gamma API market dict.

    Checks ``tokens`` (list of dicts with ``outcome`` field) first,
    then falls back to ``clobTokenIds`` (list of [yes_id, no_id]).

    Args:
        raw: Raw market dict from the Gamma API.

    Returns:
        YES token ID string, or empty string if not found.
    """
    tokens: list[Any] = raw.get("tokens") or []
    for token in tokens:
        if not isinstance(token, dict):
            continue
        outcome = str(token.get("outcome", "")).lower()
        token_id = str(token.get("tokenId") or token.get("token_id") or "")
        if outcome in ("yes", "1") and token_id:
            return token_id

    # Fallback: clobTokenIds is ordered [yes_token_id, no_token_id]
    clob_ids: list[Any] = raw.get("clobTokenIds") or []
    if clob_ids and isinstance(clob_ids[0], str):
        return str(clob_ids[0])

    # Last resort: first entry in tokens list
    if tokens and isinstance(tokens[0], dict):
        return str(tokens[0].get("tokenId") or tokens[0].get("token_id") or "")
    return ""


def _to_contract_spec(market: DiscoveredMarket) -> ContractSpec:
    """Convert a DiscoveredMarket into a ContractSpec.

    Args:
        market: Validated market data from the Gamma API.

    Returns:
        ContractSpec ready to pass to the SignalEngine and EdgeValidator.
    """
    end_dt = datetime.fromisoformat(market.end_date_iso.replace("Z", "+00:00"))
    if end_dt.tzinfo is None:
        end_dt = end_dt.replace(tzinfo=UTC)
    resolution_ms = int(end_dt.timestamp() * 1000)
    return ContractSpec(
        token_id=market.yes_token_id,
        market_id=market.condition_id,
        market_question=market.question,
        strike_price=market.strike_price,
        resolution_time_iso=market.end_date_iso,
        resolution_timestamp_ms=resolution_ms,
    )
