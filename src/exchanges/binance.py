"""Binance WebSocket price feed.

Connects to the Binance 24hr ticker stream for real-time price updates.
Implements receive-timeout detection and reconnection with exponential backoff.

This component is on the CRITICAL PATH — no LLM calls, minimal latency.

Stream used: {symbol}@ticker
    e.g. wss://stream.binance.us:9443/ws/btcusdt@ticker

Each message is a 24hrTicker event pushed every ~1 second. Field "c" carries
the last trade price and "E" carries the exchange event timestamp in ms.
The @trade stream is not used because Binance.US throttles it per-IP after
sustained high reconnect frequency; @ticker is not subject to that limit.
"""

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any

import aiohttp

logger = logging.getLogger(__name__)

# Reconnection backoff: 1s, 2s, 4s, 8s, 16s, then cap
_BACKOFF_INITIAL_S = 1.0
_BACKOFF_MULTIPLIER = 2.0
_BACKOFF_MAX_S = 16.0

# WebSocket heartbeat — if no message arrives within this window, reconnect.
# 30s accommodates low-volume pairs on Binance.US where trade gaps can exceed 10s.
_HEARTBEAT_TIMEOUT_S = 30.0


class BinancePriceUpdate:
    """A single trade price event received from Binance WebSocket.

    Attributes:
        symbol: Trading pair symbol, e.g. "BTCUSDT".
        price: Trade price as a float.
        exchange_timestamp_ms: Exchange-side trade timestamp in milliseconds.
        received_at_ms: Local timestamp when this message was received (ms).
        receive_latency_ms: Difference between received_at_ms and exchange_timestamp_ms.
    """

    __slots__ = ("symbol", "price", "exchange_timestamp_ms", "received_at_ms", "receive_latency_ms")

    def __init__(
        self,
        symbol: str,
        price: float,
        exchange_timestamp_ms: int,
        received_at_ms: int,
    ) -> None:
        """Construct a price update.

        Args:
            symbol: Trading pair symbol.
            price: Trade execution price.
            exchange_timestamp_ms: Exchange timestamp in milliseconds.
            received_at_ms: Local receive timestamp in milliseconds.
        """
        self.symbol = symbol
        self.price = price
        self.exchange_timestamp_ms = exchange_timestamp_ms
        self.received_at_ms = received_at_ms
        self.receive_latency_ms = received_at_ms - exchange_timestamp_ms


# Callback type: receives a BinancePriceUpdate, returns an awaitable
PriceCallback = Callable[[BinancePriceUpdate], Coroutine[Any, Any, None]]


class BinanceFeed:
    """Async Binance WebSocket feed with auto-reconnect.

    Subscribes to the @trade stream for a given symbol. Calls
    on_price_update for every valid trade message received.

    Reconnects on disconnect with exponential backoff. Alerts the
    caller via on_reconnect_failure after max_reconnect_attempts fails.

    Example:
        async def handle(update: BinancePriceUpdate) -> None:
            print(update.price)

        feed = BinanceFeed(
            symbol="BTCUSDT",
            on_price_update=handle,
            ws_base_url="wss://stream.binance.com:9443/ws",
        )
        await feed.start()
    """

    def __init__(
        self,
        symbol: str,
        on_price_update: PriceCallback,
        ws_base_url: str = "wss://stream.binance.com:9443/ws",
        max_reconnect_attempts: int = 10,
        heartbeat_timeout_s: float = _HEARTBEAT_TIMEOUT_S,
    ) -> None:
        """Initialise the feed (does not connect yet).

        Args:
            symbol: Binance symbol to subscribe to, e.g. "BTCUSDT".
            on_price_update: Async callback invoked for each price update.
            ws_base_url: Binance WebSocket base URL.
            max_reconnect_attempts: Max consecutive reconnect attempts before giving up.
            heartbeat_timeout_s: Seconds without a message before reconnecting.
        """
        self._symbol = symbol.lower()
        self._on_price_update = on_price_update
        self._ws_url = f"{ws_base_url}/{self._symbol}@ticker"
        self._max_reconnect_attempts = max_reconnect_attempts
        self._heartbeat_timeout_s = heartbeat_timeout_s
        self._running = False

    async def start(self) -> None:
        """Connect and begin streaming price updates.

        Runs indefinitely until stop() is called or max reconnect
        attempts are exhausted. Call from a long-running asyncio task.

        Raises:
            RuntimeError: If max reconnect attempts are exhausted.
        """
        self._running = True
        attempt = 0
        backoff = _BACKOFF_INITIAL_S

        while self._running:
            try:
                await self._connect_and_stream()
                # Clean exit — stream ended without error (e.g. stop() was called)
                break
            except (aiohttp.ClientError, TimeoutError, ConnectionError) as exc:
                if not self._running:
                    break
                attempt += 1
                logger.warning(
                    "Binance WebSocket disconnected",
                    extra={
                        "attempt": attempt,
                        "max": self._max_reconnect_attempts,
                        "error": str(exc),
                    },
                )
                if attempt >= self._max_reconnect_attempts:
                    logger.error("Binance WebSocket max reconnect attempts exhausted")
                    raise RuntimeError(
                        f"Binance WebSocket failed after {attempt} attempts"
                    ) from exc
                logger.info("Reconnecting in %.1fs...", backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * _BACKOFF_MULTIPLIER, _BACKOFF_MAX_S)
            else:
                attempt = 0
                backoff = _BACKOFF_INITIAL_S

    def stop(self) -> None:
        """Signal the feed to stop after the current message.

        Non-blocking. The stream will exit on the next iteration.
        """
        self._running = False

    async def _connect_and_stream(self) -> None:
        """Open a WebSocket connection and process messages until disconnect.

        Application-level silence is detected via asyncio.wait_for in
        _iterate_messages. No aiohttp heartbeat param is used — Binance.US
        stops delivering trade messages when it receives client-initiated PINGs.

        Raises:
            aiohttp.ClientError: On connection or protocol errors.
            ConnectionError: If the server closes the connection or silence exceeds timeout.
        """
        logger.info("Connecting to Binance WebSocket", extra={"url": self._ws_url})

        async with (
            aiohttp.ClientSession() as session,
            session.ws_connect(self._ws_url) as ws,
        ):
            logger.info("Binance WebSocket connected", extra={"symbol": self._symbol})

            async for update in self._iterate_messages(ws):
                await self._on_price_update(update)

    async def _iterate_messages(
        self, ws: aiohttp.ClientWebSocketResponse
    ) -> AsyncIterator[BinancePriceUpdate]:
        """Yield parsed BinancePriceUpdate objects from the WebSocket.

        Ping/pong heartbeat is handled by aiohttp at the connection level.
        This method only processes application messages.

        Args:
            ws: Active aiohttp WebSocket connection.

        Yields:
            BinancePriceUpdate for each valid trade message.

        Raises:
            ConnectionError: If the server closes the connection or no message
                arrives within heartbeat_timeout_s seconds.
        """
        while self._running:
            try:
                msg = await asyncio.wait_for(ws.receive(), timeout=self._heartbeat_timeout_s)
            except asyncio.TimeoutError:
                raise ConnectionError(
                    f"No message for {self._heartbeat_timeout_s:.0f}s — reconnecting"
                )

            if msg.type == aiohttp.WSMsgType.TEXT:
                update = self._parse_trade_message(msg.data)
                if update is not None:
                    yield update

            elif msg.type == aiohttp.WSMsgType.PING:
                await ws.pong()

            elif msg.type in {
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.ERROR,
                aiohttp.WSMsgType.CLOSED,
            }:
                raise ConnectionError(f"WebSocket closed: type={msg.type}")

    def _parse_trade_message(self, raw: str) -> BinancePriceUpdate | None:
        """Parse a raw JSON 24hrTicker message into a BinancePriceUpdate.

        Expected Binance ticker stream format:
            {"e":"24hrTicker","E":1711389781000,"s":"BTCUSDT","c":"89240.50",...}

        Fields used: "c" = last price, "E" = event timestamp ms.

        Args:
            raw: Raw JSON string from WebSocket.

        Returns:
            BinancePriceUpdate if the message is valid, None otherwise.
        """
        import json  # noqa: PLC0415 — local import keeps the hot path import-free

        received_at_ms = int(time.time() * 1000)
        try:
            data = json.loads(raw)
            if data.get("e") != "24hrTicker":
                return None
            price = float(data["c"])  # last trade price
            exchange_ts = int(data["E"])  # event timestamp
            symbol = str(data["s"])
            if price <= 0:
                logger.warning("Received non-positive price from Binance", extra={"price": price})
                return None
            return BinancePriceUpdate(
                symbol=symbol,
                price=price,
                exchange_timestamp_ms=exchange_ts,
                received_at_ms=received_at_ms,
            )
        except (KeyError, ValueError, TypeError) as exc:
            logger.warning(
                "Failed to parse Binance message",
                extra={"error": str(exc), "raw_preview": raw[:100]},
            )
            return None
