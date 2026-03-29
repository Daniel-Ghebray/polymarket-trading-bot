"""Telegram notification system.

Sends alerts for: circuit breaker triggers, connection drops,
deployment events, daily summary, and critical errors.

Non-blocking — alert failures never block the trading or observation loop.
All sends are best-effort: logged on failure, never raised to caller.

Requires env vars:
    TELEGRAM_BOT_TOKEN  — bot token from @BotFather
    TELEGRAM_CHAT_ID    — target chat or channel ID
"""

import logging
from enum import StrEnum

import aiohttp

logger = logging.getLogger(__name__)

_TELEGRAM_API_BASE = "https://api.telegram.org/bot"
_SEND_TIMEOUT_S = 10


class AlertLevel(StrEnum):
    """Alert severity levels mapped to emoji prefixes."""

    INFO = "ℹ️"
    WARNING = "⚠️"
    CRITICAL = "🚨"
    SUMMARY = "📊"


class TelegramAlerter:
    """Async Telegram alert sender.

    Sends messages to a single chat/channel. Failures are logged but
    never propagated — the observation loop must not stop for alerts.

    Example:
        alerter = TelegramAlerter(token=settings.telegram_bot_token,
                                  chat_id=settings.telegram_chat_id)
        await alerter.send("Edge Validator starting", AlertLevel.INFO)
    """

    def __init__(self, token: str, chat_id: str) -> None:
        """Initialise with bot credentials.

        Args:
            token: Telegram bot token (from @BotFather).
            chat_id: Target chat ID (user, group, or channel).
        """
        self._token = token
        self._chat_id = chat_id
        self._base_url = f"{_TELEGRAM_API_BASE}{token}"

    async def send(self, message: str, level: AlertLevel = AlertLevel.INFO) -> bool:
        """Send a message to the configured chat.

        Prefixes the message with the level emoji. Failures are logged
        and swallowed — returns False on failure, True on success.

        Args:
            message: Plain text or Markdown message body.
            level: Alert severity (controls emoji prefix).

        Returns:
            True if the message was sent successfully, False otherwise.
        """
        if not self._token or not self._chat_id:
            logger.warning(
                "Telegram not configured — skipping alert",
                extra={"message_preview": message[:60]},
            )
            return False

        full_message = f"{level} {message}"
        return await self._send_raw(full_message)

    async def send_daily_summary(self, summary_lines: list[str]) -> bool:
        """Send a structured daily summary report.

        Args:
            summary_lines: Lines of the summary body (will be joined with newlines).

        Returns:
            True if the message was sent successfully, False otherwise.
        """
        body = "\n".join(summary_lines)
        full_message = f"{AlertLevel.SUMMARY} Edge Validator Daily Report\n{'━' * 28}\n{body}"
        return await self._send_raw(full_message)

    async def verify(self) -> bool:
        """Call getMe to confirm the bot token is valid.

        Returns:
            True if the bot is reachable and the token is valid, False otherwise.
        """
        if not self._token:
            return False
        try:
            timeout = aiohttp.ClientTimeout(total=_SEND_TIMEOUT_S)
            async with aiohttp.ClientSession() as session:
                url = f"{self._base_url}/getMe"
                async with session.get(url, timeout=timeout) as resp:
                    data = await resp.json()
                    return bool(data.get("ok"))
        except aiohttp.ClientError as exc:
            logger.error("Telegram getMe failed", extra={"error": str(exc)})
            return False

    async def _send_raw(self, text: str) -> bool:
        """POST a message to the Telegram sendMessage endpoint.

        Args:
            text: Full message text to send (with any prefix already applied).

        Returns:
            True if delivered, False on any error.
        """
        try:
            async with aiohttp.ClientSession() as session:
                url = f"{self._base_url}/sendMessage"
                payload = {
                    "chat_id": self._chat_id,
                    "text": text,
                    "parse_mode": "Markdown",
                }
                timeout = aiohttp.ClientTimeout(total=_SEND_TIMEOUT_S)
                async with session.post(url, json=payload, timeout=timeout) as resp:
                    if resp.status == 200:  # noqa: PLR2004
                        return True
                    body = await resp.text()
                    logger.warning(
                        "Telegram sendMessage returned non-200",
                        extra={"status": resp.status, "body_preview": body[:200]},
                    )
                    return False
        except aiohttp.ClientError as exc:
            logger.error("Telegram send failed", extra={"error": str(exc)})
            return False
