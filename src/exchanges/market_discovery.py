"""Deterministic slug-based discovery for Polymarket BTC Up/Down markets.

Polymarket publishes rolling binary markets for BTC price direction:
    - 5-minute:  slug = "btc-updown-5m-{window_ts}"  (window_ts % 300 == 0)
    - 15-minute: slug = "btc-updown-15m-{window_ts}" (window_ts % 900 == 0)

Slugs are fully deterministic: floor(time.time() / period_seconds) * period_seconds.
No keyword search needed — the slug is computed and queried directly.

Resolution is via Chainlink Data Streams: UP wins if the on-chain BTC/USD
price at end-of-period >= start-of-period price. The strike_price stored in
ContractSpec is the Binance BTC/USDT spot price at discovery time — a close
proxy for the Chainlink opening price.
"""

import asyncio
import json
import logging
import time
from datetime import UTC, datetime
from typing import Any

import aiohttp

from src.core.signal_engine import ContractSpec

# Polymarket API blocks requests with the default Python aiohttp User-Agent (returns 403).
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"
    )
}

logger = logging.getLogger(__name__)

# Period lengths in seconds
_PERIOD_5M_S = 300
_PERIOD_15M_S = 900
_PERIODS: dict[str, int] = {"5m": _PERIOD_5M_S, "15m": _PERIOD_15M_S}

# API settings
_GAMMA_TIMEOUT_S = 8.0
_BINANCE_TIMEOUT_S = 5.0
_BINANCE_TICKER_URL = "https://api.binance.us/api/v3/ticker/price"

# Exported for EdgeValidator rotation loop timing
ROTATION_BUFFER_S: float = 3.0


def compute_window_ts(period_seconds: int) -> int:
    """Return the start Unix timestamp of the current period window.

    Args:
        period_seconds: Period length in seconds (e.g. 300 for 5m).

    Returns:
        Unix timestamp (seconds) of the current period's start.
    """
    return int(time.time() // period_seconds) * period_seconds


def seconds_until_next_5m_boundary() -> float:
    """Return seconds until the next 5-minute window boundary.

    Returns:
        Seconds between now and the next 5m boundary (0.0 – 300.0).
    """
    now = time.time()
    next_boundary = (int(now // _PERIOD_5M_S) + 1) * _PERIOD_5M_S
    return next_boundary - now


async def discover_btc_contracts(
    gamma_base_url: str = "https://gamma-api.polymarket.com",
) -> list[ContractSpec]:
    """Discover active BTC Up/Down contracts for 5m and 15m periods.

    Computes deterministic slugs from the wall clock, queries the Gamma
    API events endpoint, and returns UP-side ContractSpecs. Falls back to
    the previous window if the current one is not yet indexed.

    The strike_price on each ContractSpec is the Binance BTC/USDT spot
    price at discovery time — used as the Chainlink opening price proxy.

    Args:
        gamma_base_url: Gamma API base URL.

    Returns:
        List of ContractSpec objects, 5m first. Empty list on failure.
    """
    async with aiohttp.ClientSession(headers=_HEADERS) as session:
        strike = await _fetch_btc_price(session) or 0.0
        results = await asyncio.gather(
            *[
                _discover_period(label, period_s, strike, gamma_base_url, session)
                for label, period_s in _PERIODS.items()
            ]
        )
        contracts = [spec for spec in results if spec is not None]

    if not contracts:
        logger.warning("No BTC Up/Down contracts discovered from Gamma API")
    else:
        logger.info("Discovered %d BTC Up/Down contract(s)", len(contracts))
    return contracts


async def _discover_period(
    label: str,
    period_s: int,
    strike: float,
    gamma_base_url: str,
    session: aiohttp.ClientSession,
) -> ContractSpec | None:
    """Discover the active contract for one timeframe (5m or 15m).

    Tries the current window timestamp, then the previous window as a
    fallback for the first few seconds after a new period starts.

    Args:
        label: Period label, e.g. "5m" or "15m".
        period_s: Period length in seconds.
        strike: BTC price at discovery time (opening price proxy).
        gamma_base_url: Gamma API base URL.
        session: Shared aiohttp session.

    Returns:
        ContractSpec for the UP token, or None if not found.
    """
    current_ts = compute_window_ts(period_s)
    for window_ts in (current_ts, current_ts - period_s):
        slug = f"btc-updown-{label}-{window_ts}"
        spec = await _fetch_contract_for_slug(slug, gamma_base_url, session, strike)
        if spec is not None:
            is_prev = window_ts != current_ts
            logger.info(
                "Discovered %s contract | slug=%s | prev=%s | strike=$%.0f",
                label,
                slug,
                is_prev,
                strike,
            )
            return spec

    logger.warning("No active %s contract found (current and previous window tried)", label)
    return None


async def _fetch_contract_for_slug(
    slug: str,
    gamma_base_url: str,
    session: aiohttp.ClientSession,
    strike: float,
) -> ContractSpec | None:
    """Query Gamma API for a slug and return a ContractSpec.

    Tries /events?slug={slug} first (preferred), then /markets?slug={slug}
    as a fallback in case the event is not indexed.

    Args:
        slug: Full market slug, e.g. "btc-updown-5m-1234567800".
        gamma_base_url: Gamma API base URL.
        session: Shared aiohttp session.
        strike: BTC opening price to assign to the returned spec.

    Returns:
        ContractSpec for the UP token, or None on miss or error.
    """
    base = gamma_base_url.rstrip("/")
    timeout = aiohttp.ClientTimeout(total=_GAMMA_TIMEOUT_S)
    for endpoint, is_event in (("/events", True), ("/markets", False)):
        url = f"{base}{endpoint}"
        try:
            async with session.get(url, params={"slug": slug}, timeout=timeout) as resp:
                if resp.status != 200:  # noqa: PLR2004
                    continue
                data: Any = await resp.json()
                spec = _parse_response(data, slug, strike, is_event=is_event)
                if spec is not None:
                    return spec
        except (aiohttp.ClientError, TimeoutError) as exc:
            logger.debug("Gamma %s query failed for %s: %s", endpoint, slug, exc)
    return None


def _parse_response(
    data: Any,
    slug: str,
    strike: float,
    *,
    is_event: bool,
) -> ContractSpec | None:
    """Parse a Gamma API response into a ContractSpec.

    Handles both /events (event → markets[]) and /markets (direct market)
    response shapes.

    Args:
        data: Parsed JSON from the Gamma API (list or dict).
        slug: The queried slug (used as question fallback and for logging).
        strike: BTC opening price to assign to the spec.
        is_event: True if data came from /events (has nested markets array).

    Returns:
        ContractSpec on success, None on any parsing failure.
    """
    try:
        items: list[Any] = data if isinstance(data, list) else [data]
        if not items:
            return None
        item = items[0]
        market = (item.get("markets") or [item])[0] if is_event else item

        clob_ids_raw = market.get("clobTokenIds") or []
        # Gamma API returns clobTokenIds as a JSON-encoded string, not an array
        if isinstance(clob_ids_raw, str):
            clob_ids: list[Any] = json.loads(clob_ids_raw)
        else:
            clob_ids = list(clob_ids_raw)
        if not clob_ids:
            return None

        up_token_id = str(clob_ids[0])
        condition_id = str(market.get("conditionId") or market.get("id") or "")
        question = str(market.get("question") or item.get("title") or slug)
        end_date_iso = str(
            market.get("endDate") or market.get("endDateIso") or item.get("endDate") or ""
        )

        if not condition_id or not end_date_iso:
            return None
        end_dt = _parse_iso(end_date_iso)
        if end_dt is None:
            return None

        return ContractSpec(
            token_id=up_token_id,
            market_id=condition_id,
            market_question=question,
            strike_price=strike,
            resolution_time_iso=end_date_iso,
            resolution_timestamp_ms=int(end_dt.timestamp() * 1000),
        )
    except (KeyError, IndexError, TypeError) as exc:
        logger.debug("Failed to parse Gamma response for slug=%s: %s", slug, exc)
        return None


def _parse_iso(iso_str: str) -> datetime | None:
    """Parse an ISO-8601 datetime string to a timezone-aware datetime.

    Args:
        iso_str: ISO-8601 string, optionally ending with "Z".

    Returns:
        Timezone-aware datetime, or None if parsing fails.
    """
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except (ValueError, AttributeError):
        return None


async def _fetch_btc_price(session: aiohttp.ClientSession) -> float | None:
    """Fetch the current BTC/USDT spot price from Binance REST.

    Used to initialise strike_price on newly discovered contracts.

    Args:
        session: Shared aiohttp session.

    Returns:
        BTC price as float, or None on any error.
    """
    timeout = aiohttp.ClientTimeout(total=_BINANCE_TIMEOUT_S)
    try:
        async with session.get(
            _BINANCE_TICKER_URL,
            params={"symbol": "BTCUSDT"},
            timeout=timeout,
        ) as resp:
            if resp.status == 200:  # noqa: PLR2004
                payload = await resp.json()
                return float(payload["price"])
    except (aiohttp.ClientError, TimeoutError, KeyError, ValueError) as exc:
        logger.warning("Binance REST price fetch failed: %s", exc)
    return None
