"""Polymarket CLOB REST client — contract price polling.

Polls the Polymarket CLOB API for order book data on monitored contracts.
Provides a lightweight in-memory cache so the observation loop always has
a recent price even if a fetch is in-flight.

This is NOT on the critical trading path for the edge validator —
it runs in a background polling loop at ~500ms intervals.

API base: https://clob.polymarket.com
Endpoints used:
    GET /markets/{condition_id}  — market metadata + question
    GET /book?token_id={token_id} — order book (best bid/ask)
"""

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import aiohttp

logger = logging.getLogger(__name__)

_REQUEST_TIMEOUT_S = 5.0
_STALE_ALERT_THRESHOLD_S = 5.0
_STALE_DROP_THRESHOLD_S = 10.0
_ERROR_BODY_MAX_CHARS = 300  # Max response body chars to log on non-200

# Polymarket CLOB is behind Cloudflare and rejects plain aiohttp User-Agents.
# A full browser header set reduces the chance of a 403 challenge response.
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Origin": "https://polymarket.com",
    "Referer": "https://polymarket.com/",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-site",
    "Connection": "keep-alive",
}

# Exponential backoff state for 403 responses (Cloudflare blocks).
# Starts at 5s, doubles each consecutive 403, caps at 60s. Resets on success.
_403_BACKOFF_INITIAL_S = 5.0
_403_BACKOFF_MAX_S = 60.0
_403_ERROR_THRESHOLD = 5  # escalate from WARNING to ERROR after this many consecutive 403s


@dataclass
class ContractPrice:
    """Cached price snapshot for one Polymarket contract token.

    Attributes:
        token_id: Polymarket outcome token ID.
        market_id: Parent market condition ID.
        market_question: Human-readable market question (may be empty).
        best_bid: Best bid price (0–1 probability).
        best_ask: Best ask price (0–1 probability).
        mid_price: (best_bid + best_ask) / 2.
        fetched_at_ms: Local timestamp when this price was fetched (ms).
        resolution_time: ISO-8601 resolution datetime string (may be empty).
        is_stale: True if fetched_at_ms is older than STALE_ALERT_THRESHOLD_S.
    """

    token_id: str
    market_id: str
    market_question: str
    best_bid: float
    best_ask: float
    mid_price: float
    fetched_at_ms: int
    resolution_time: str = field(default="")

    @property
    def is_stale(self) -> bool:
        """Return True if the price is older than the alert threshold."""
        age_s = (time.time() * 1000 - self.fetched_at_ms) / 1000
        return age_s > _STALE_ALERT_THRESHOLD_S

    @property
    def age_ms(self) -> int:
        """Return price age in milliseconds."""
        return int(time.time() * 1000 - self.fetched_at_ms)


@dataclass
class MarketInfo:
    """Metadata for a Polymarket market.

    Attributes:
        condition_id: Unique market condition ID.
        question: Human-readable market question.
        resolution_time: ISO-8601 resolution datetime string.
        tokens: List of outcome token IDs (typically YES and NO).
    """

    condition_id: str
    question: str
    resolution_time: str
    tokens: list[str]


class PolymarketFeed:
    """Async Polymarket CLOB REST poller.

    Fetches order book data for a list of outcome tokens on a configurable
    interval. Stores results in an in-memory cache keyed by token_id.

    The polling loop runs as a background asyncio task. Fetch errors are
    logged but never crash the loop — the last known price remains in cache.

    Example:
        feed = PolymarketFeed(
            token_ids=["0xabc...", "0xdef..."],
            poll_interval_ms=500,
            clob_base_url="https://clob.polymarket.com",
        )
        await feed.start()
        price = feed.get_price("0xabc...")
        await feed.stop()
    """

    def __init__(
        self,
        token_ids: list[str],
        poll_interval_ms: int = 500,
        clob_base_url: str = "https://clob.polymarket.com",
        stale_alert_s: float = _STALE_ALERT_THRESHOLD_S,
        stale_drop_s: float = _STALE_DROP_THRESHOLD_S,
    ) -> None:
        """Initialise the feed (does not start polling yet).

        Args:
            token_ids: List of Polymarket outcome token IDs to monitor.
            poll_interval_ms: How often to poll each token (milliseconds).
            clob_base_url: Polymarket CLOB API base URL.
            stale_alert_s: Age threshold in seconds before price is marked stale.
            stale_drop_s: Age threshold in seconds before price is discarded.
        """
        self._token_ids = list(token_ids)
        self._poll_interval_s = poll_interval_ms / 1000.0
        self._base_url = clob_base_url.rstrip("/")
        self._stale_alert_s = stale_alert_s
        self._stale_drop_s = stale_drop_s
        self._cache: dict[str, ContractPrice] = {}
        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._403_consecutive: int = 0  # consecutive 403 count for backoff

    async def start(self) -> None:
        """Launch the background polling loop as an asyncio Task."""
        self._running = True
        self._task = asyncio.create_task(self._poll_loop(), name="polymarket-poll")
        logger.info(
            "Polymarket polling started",
            extra={
                "token_count": len(self._token_ids),
                "interval_ms": int(self._poll_interval_s * 1000),
            },
        )

    async def stop(self) -> None:
        """Stop the polling loop and await task completion."""
        self._running = False
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        logger.info("Polymarket polling stopped")

    def get_price(self, token_id: str) -> ContractPrice | None:
        """Return the cached price for a token, or None if not available.

        Args:
            token_id: Polymarket outcome token ID.

        Returns:
            ContractPrice snapshot, or None if token was never fetched or
            has exceeded the stale_drop_s threshold.
        """
        price = self._cache.get(token_id)
        if price is None:
            return None
        age_s = price.age_ms / 1000.0
        if age_s > self._stale_drop_s:
            logger.warning(
                "Polymarket price dropped (too stale)",
                extra={"token_id": token_id, "age_s": round(age_s, 1)},
            )
            return None
        return price

    def all_prices(self) -> dict[str, ContractPrice]:
        """Return a snapshot of all current cached prices.

        Returns:
            Dict mapping token_id → ContractPrice for all cached tokens.
        """
        return dict(self._cache)

    def update_token_ids(self, new_ids: list[str]) -> None:
        """Replace the list of monitored token IDs.

        Safe to call while the polling loop is running — asyncio is
        single-threaded so there is no data race. Cache entries for
        tokens no longer in new_ids are evicted immediately.

        Args:
            new_ids: Replacement list of Polymarket outcome token IDs.
        """
        removed = set(self._token_ids) - set(new_ids)
        self._token_ids = list(new_ids)
        for token_id in removed:
            self._cache.pop(token_id, None)
        logger.info(
            "Polymarket token list updated",
            extra={"new_count": len(new_ids), "evicted": len(removed)},
        )

    async def fetch_market_info(self, condition_id: str) -> MarketInfo | None:
        """Fetch metadata for a market by its condition ID.

        Args:
            condition_id: Polymarket market condition ID.

        Returns:
            MarketInfo if found, None on any error.
        """
        url = f"{self._base_url}/markets/{condition_id}"
        try:
            timeout = aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT_S)
            async with (
                aiohttp.ClientSession(timeout=timeout, headers=_HEADERS) as session,
                session.get(url) as resp,
            ):
                if resp.status != 200:  # noqa: PLR2004
                    logger.warning(
                        "Market fetch returned non-200",
                        extra={"status": resp.status, "condition_id": condition_id},
                    )
                    return None
                data = await resp.json()
                return self._parse_market_info(data)
        except aiohttp.ClientError as exc:
            logger.error(
                "Market info fetch failed",
                extra={"condition_id": condition_id, "error": str(exc)},
            )
            return None

    async def _poll_loop(self) -> None:
        """Background loop — fetch all token prices on interval.

        Runs until stop() is called. Each iteration fetches all tokens
        sequentially and then sleeps for poll_interval_s.
        """
        timeout = aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT_S)
        async with aiohttp.ClientSession(timeout=timeout, headers=_HEADERS) as session:
            while self._running:
                start = time.monotonic()
                for token_id in self._token_ids:
                    if not self._running:
                        break
                    await self._fetch_and_cache(session, token_id)
                elapsed = time.monotonic() - start
                sleep_s = max(0.0, self._poll_interval_s - elapsed)
                await asyncio.sleep(sleep_s)

    async def _fetch_and_cache(self, session: aiohttp.ClientSession, token_id: str) -> None:
        """Fetch the midpoint price for one token and update the cache.

        Uses GET /midpoint?token_id=... (public, no auth required).
        The /book endpoint has a known stale-data issue (returns ghost
        state 0.99/0.01); /midpoint is the accurate alternative.

        Args:
            session: Shared aiohttp session for connection reuse.
            token_id: Polymarket outcome token ID to fetch.
        """
        url = f"{self._base_url}/midpoint"
        fetch_start_ms = int(time.time() * 1000)
        try:
            async with session.get(url, params={"token_id": token_id}) as resp:
                if resp.status == 429:  # noqa: PLR2004
                    logger.warning("Polymarket rate limited (429) — backing off 2s")
                    await asyncio.sleep(2.0)
                    return
                if resp.status == 403:  # noqa: PLR2004
                    self._403_consecutive += 1
                    backoff = min(
                        _403_BACKOFF_INITIAL_S * (2.0 ** (self._403_consecutive - 1)),
                        _403_BACKOFF_MAX_S,
                    )
                    log_fn = (
                        logger.error
                        if self._403_consecutive >= _403_ERROR_THRESHOLD
                        else logger.warning
                    )
                    log_fn(
                        "Polymarket 403 (Cloudflare block) — price cache will go stale",
                        extra={
                            "consecutive_403s": self._403_consecutive,
                            "backoff_s": backoff,
                            "token_id": token_id[:20],
                        },
                    )
                    await asyncio.sleep(backoff)
                    return
                if resp.status != 200:  # noqa: PLR2004
                    body = (await resp.text())[:_ERROR_BODY_MAX_CHARS]
                    logger.warning(
                        "Polymarket midpoint fetch non-200 [status=%s token=%s body=%s]",
                        resp.status,
                        token_id[:20],
                        body[:200],
                    )
                    return
                data = await resp.json()
                price = self._parse_midpoint(token_id, data, fetch_start_ms)
                if price is not None:
                    self._cache[token_id] = price
                    self._403_consecutive = 0  # reset backoff on any successful fetch
        except (aiohttp.ClientError, ValueError) as exc:
            logger.error(
                "Polymarket midpoint fetch failed",
                extra={"token_id": token_id[:20], "error": str(exc)},
            )

    def _parse_midpoint(
        self, token_id: str, data: dict[str, Any], fetched_at_ms: int
    ) -> ContractPrice | None:
        """Parse a /midpoint response into a ContractPrice.

        The /midpoint endpoint returns {"mid": "0.65"} where mid is a
        string-encoded float. best_bid and best_ask are both set to the
        midpoint — sufficient for observation mode. For live trading,
        upgrade to /price?side=BUY and /price?side=SELL for the spread.

        Args:
            token_id: Token ID this midpoint belongs to.
            data: Raw JSON dict from the /midpoint endpoint.
            fetched_at_ms: Timestamp when the fetch was initiated.

        Returns:
            ContractPrice if parsing succeeds, None if mid is missing/null.
        """
        try:
            raw_mid = data.get("mid")
            if raw_mid is None:
                logger.debug(
                    "Midpoint is null (market inactive or expired)",
                    extra={"token_id": token_id[:20]},
                )
                return None
            mid = round(float(raw_mid), 8)
            existing = self._cache.get(token_id)
            return ContractPrice(
                token_id=token_id,
                market_id=existing.market_id if existing else "",
                market_question=existing.market_question if existing else "",
                best_bid=mid,
                best_ask=mid,
                mid_price=mid,
                fetched_at_ms=fetched_at_ms,
                resolution_time=existing.resolution_time if existing else "",
            )
        except (ValueError, TypeError) as exc:
            logger.warning(
                "Failed to parse Polymarket midpoint",
                extra={"token_id": token_id[:20], "error": str(exc)},
            )
            return None

    def _parse_market_info(self, data: dict[str, Any]) -> MarketInfo | None:
        """Parse raw market metadata into a MarketInfo.

        Args:
            data: Raw JSON dict from the /markets/{condition_id} endpoint.

        Returns:
            MarketInfo if parsing succeeds, None otherwise.
        """
        try:
            tokens = [t["token_id"] for t in data.get("tokens", [])]
            return MarketInfo(
                condition_id=str(data["condition_id"]),
                question=str(data.get("question", "")),
                resolution_time=str(data.get("end_date_iso", "")),
                tokens=tokens,
            )
        except (KeyError, TypeError) as exc:
            logger.warning("Failed to parse Polymarket market info", extra={"error": str(exc)})
            return None
