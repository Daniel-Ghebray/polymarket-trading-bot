"""Position sizing and risk management.

Controls how much capital to risk per trade using four layers of protection:
  1. Kelly Criterion (Half Kelly) — optimal sizing
  2. Hard caps — 2% per trade, 20% total exposure
  3. Confidence scaling — scales down for weaker signals
  4. Exposure check — verifies total open exposure before sizing

Redis keys managed here:
  pos:exposure:total           — current total open exposure in USD
  pos:exposure:{market_id}     — exposure per market
  pos:daily_pnl                — running P&L for today (TTL 86400s)
  pos:trade_count_today        — number of trades placed today (TTL 86400s)
  pos:daily_loss_alerted       — sentinel: daily loss alert already sent (TTL 86400s)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from unittest.mock import AsyncMock

    from src.config.settings import Settings
    from src.storage.redis_client import RedisClient

logger = logging.getLogger(__name__)


def _secs_until_midnight_utc() -> int:
    """Return seconds remaining until the next UTC midnight.

    Used to set TTLs on daily counters so they always reset at UTC midnight
    rather than rolling 24h from when the key was created.
    """
    now = datetime.now(timezone.utc)
    return 86400 - (now.hour * 3600 + now.minute * 60 + now.second)


@dataclass
class PositionSizeResult:
    """Result of a position sizing calculation.

    Attributes:
        size_usd: Final position size in USD.
        shares: Number of shares (size_usd / entry_price), floored to int.
        kelly_fraction: Raw Half Kelly fraction (0.0 to 1.0).
        hard_cap_fraction: The per-trade hard cap fraction (e.g. 0.02).
        applied_fraction: Fraction actually used (min of kelly and hard cap).
        confidence_multiplier: 0.0, 0.25, 0.5, or 1.0.
        cap_reason: Which limit was binding.
        reasoning: Human-readable explanation of the sizing decision.
        allowed: Whether the trade is allowed at all.
    """

    size_usd: float
    shares: int
    kelly_fraction: float
    hard_cap_fraction: float
    applied_fraction: float
    confidence_multiplier: float
    # "kelly" | "hard_cap" | "exposure_cap" | "daily_loss_limit" | "below_threshold"
    cap_reason: str
    reasoning: str
    allowed: bool


class PositionSizer:
    """Calculates position sizes using Kelly Criterion with multiple safety layers.

    Args:
        redis_client: Async Redis client for exposure and P&L tracking.
        telegram: Telegram alerter for daily loss limit notifications.
        settings: Application settings containing all PS_ parameters.
    """

    def __init__(
        self,
        redis_client: RedisClient,
        telegram: AsyncMock,
        settings: Settings,
    ) -> None:
        self._redis = redis_client
        self._telegram = telegram
        self._settings = settings

    # ------------------------------------------------------------------
    # Pure math helpers
    # ------------------------------------------------------------------

    def calculate_kelly(self, edge: float, entry_price: float, side: str) -> float:
        """Calculate the Half Kelly fraction for a binary Polymarket contract.

        For a YES contract:
            odds = (1 - entry_price) / entry_price
            kelly = edge / odds
            half_kelly = kelly / 2

        For a NO contract:
            odds = entry_price / (1 - entry_price)
            kelly = edge / odds
            half_kelly = kelly / 2

        Args:
            edge: Estimated edge as a decimal (e.g. 0.22 for 22%).
            entry_price: Entry price as a decimal (e.g. 0.45 for 45 cents).
            side: "YES" or "NO".

        Returns:
            Half Kelly fraction clamped to [0.0, 1.0]. Returns 0.0 for
            non-positive edge or degenerate prices.
        """
        if edge <= 0.0:
            return 0.0
        if entry_price <= 0.0 or entry_price >= 1.0:
            return 0.0

        if side.upper() == "YES":
            odds = (1.0 - entry_price) / entry_price
        else:
            odds = entry_price / (1.0 - entry_price)

        if odds <= 0.0:
            return 0.0

        full_kelly = edge / odds
        half_kelly = full_kelly / 2.0 if self._settings.ps_use_half_kelly else full_kelly
        return min(max(half_kelly, 0.0), 1.0)

    def get_confidence_multiplier(self, edge: float) -> float:
        """Return a size multiplier based on edge strength.

        Args:
            edge: Estimated edge as a decimal.

        Returns:
            0.0 if below threshold, 0.25 (low), 0.5 (medium), or 1.0 (high).
        """
        s = self._settings
        if edge >= s.ps_high_confidence_edge:
            return s.ps_high_confidence_mult
        if edge >= s.ps_medium_confidence_edge:
            return s.ps_medium_confidence_mult
        if edge >= s.ps_low_confidence_edge:
            return s.ps_low_confidence_mult
        return 0.0

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------

    async def calculate_position_size(
        self,
        edge: float,
        entry_price: float,
        side: str,
    ) -> PositionSizeResult:
        """Calculate the final position size after all safety layers.

        Steps:
          1. Confidence multiplier — return 0 immediately if below threshold.
          2. Daily loss limit — return 0 if already hit.
          3. Kelly Criterion (Half Kelly).
          4. Hard cap at ps_max_per_trade_pct (e.g. 2%).
          5. Convert to USD.
          6. Apply confidence multiplier.
          7. Exposure check — reduce or zero if would exceed 20%.

        Args:
            edge: Estimated edge as a decimal.
            entry_price: Entry price as a decimal.
            side: "YES" or "NO".

        Returns:
            PositionSizeResult with full reasoning trail.
        """
        s = self._settings
        capital = s.starting_capital

        # --- Layer 0: confidence gate (also covers below-threshold) ---
        confidence_mult = self.get_confidence_multiplier(edge)
        if confidence_mult == 0.0:
            return PositionSizeResult(
                size_usd=0.0,
                shares=0,
                kelly_fraction=0.0,
                hard_cap_fraction=s.ps_max_per_trade_pct,
                applied_fraction=0.0,
                confidence_multiplier=0.0,
                cap_reason="below_threshold",
                reasoning=(
                    f"Capital: ${capital:,.0f} | Edge: {edge * 100:.1f}% | "
                    f"Below minimum threshold {s.ps_min_edge_threshold * 100:.0f}% — no trade"
                ),
                allowed=False,
            )

        # --- Daily loss limit check ---
        daily_pnl = await self._get_daily_pnl()
        loss_limit = -(capital * s.ps_daily_loss_limit_pct)
        if daily_pnl <= loss_limit:
            pct_down = abs(daily_pnl) / capital * 100
            already_alerted = await self._redis.get("pos:daily_loss_alerted")
            if not already_alerted:
                await self._telegram.send(
                    f"DAILY LOSS LIMIT: Down {pct_down:.1f}% today. No new trades."
                )
                await self._redis.set(
                    "pos:daily_loss_alerted", "1", ttl_seconds=_secs_until_midnight_utc()
                )
            logger.warning("Daily loss limit hit: pnl=%.2f limit=%.2f", daily_pnl, loss_limit)
            return PositionSizeResult(
                size_usd=0.0,
                shares=0,
                kelly_fraction=0.0,
                hard_cap_fraction=s.ps_max_per_trade_pct,
                applied_fraction=0.0,
                confidence_multiplier=confidence_mult,
                cap_reason="daily_loss_limit",
                reasoning=(
                    f"Capital: ${capital:,.0f} | Daily P&L: ${daily_pnl:.2f} | "
                    f"Limit: ${loss_limit:.2f} — daily loss limit hit, no new trades"
                ),
                allowed=False,
            )

        # --- Layer 1: Kelly Criterion ---
        kelly_fraction = self.calculate_kelly(edge, entry_price, side)
        hard_cap = s.ps_max_per_trade_pct

        # --- Layer 2: Hard cap ---
        if kelly_fraction <= hard_cap:
            applied_fraction = kelly_fraction
            cap_reason = "kelly"
        else:
            applied_fraction = hard_cap
            cap_reason = "hard_cap"

        # Convert to USD
        size_usd = applied_fraction * capital

        # --- Layer 3: Confidence scaling ---
        size_usd = size_usd * confidence_mult

        # --- Layer 4: Exposure check ---
        current_exposure = await self._get_total_exposure()
        max_exposure = capital * s.ps_max_exposure_pct
        available = max_exposure - current_exposure

        if available <= 0.0:
            logger.info("Exposure cap: exposure=%.2f max=%.2f", current_exposure, max_exposure)
            return PositionSizeResult(
                size_usd=0.0,
                shares=0,
                kelly_fraction=kelly_fraction,
                hard_cap_fraction=hard_cap,
                applied_fraction=applied_fraction,
                confidence_multiplier=confidence_mult,
                cap_reason="exposure_cap",
                reasoning=(
                    f"Capital: ${capital:,.0f} | Edge: {edge * 100:.1f}% | "
                    f"Kelly: {kelly_fraction * 100:.1f}% | "
                    f"Applied: {applied_fraction * 100:.1f}% | "
                    f"Confidence: {confidence_mult:.2f}x | "
                    f"Exposure: ${current_exposure:.2f}/${max_exposure:.2f} — at cap, no new trades"
                ),
                allowed=False,
            )

        if size_usd > available:
            logger.info(
                "EXPOSURE_CAP: proposed %.2f reduced to %.2f, exposure at %.1f%%",
                size_usd,
                available,
                current_exposure / capital * 100,
            )
            size_usd = available
            cap_reason = "exposure_cap"

        # --- Final result ---
        shares = int(size_usd / entry_price) if entry_price > 0 else 0
        exposure_pct = current_exposure / capital * 100
        confidence_label = (
            "HIGH" if confidence_mult == 1.0 else "MEDIUM" if confidence_mult == 0.5 else "LOW"
        )

        reasoning = (
            f"Capital: ${capital:,.0f} | Edge: {edge * 100:.1f}% | "
            f"Kelly: {kelly_fraction * 100:.1f}% | Hard cap: {hard_cap * 100:.1f}% | "
            f"Applied: {applied_fraction * 100:.1f}% = ${applied_fraction * capital:.2f} | "
            f"Confidence: {confidence_label} ({confidence_mult:.2f}x) | "
            f"Final: ${size_usd:.2f} | "
            f"Exposure: ${current_exposure:.2f}/${max_exposure:.2f} ({exposure_pct:.1f}%) | "
            f"Reason: {cap_reason}"
        )

        return PositionSizeResult(
            size_usd=size_usd,
            shares=shares,
            kelly_fraction=kelly_fraction,
            hard_cap_fraction=hard_cap,
            applied_fraction=applied_fraction,
            confidence_multiplier=confidence_mult,
            cap_reason=cap_reason,
            reasoning=reasoning,
            allowed=True,
        )

    # ------------------------------------------------------------------
    # Exposure and P&L tracking
    # ------------------------------------------------------------------

    async def clear_state(self) -> None:
        """Delete all position sizer Redis keys for a clean session start.

        Called once at paper trading startup so every session begins with
        zero exposure, no daily P&L carry-over, and no stale alert sentinels.
        Per-market exposure keys (pos:exposure:{id}) are not enumerable here
        but become irrelevant once pos:exposure:total is reset to 0.

        Raises:
            RedisUnavailableError: If Redis cannot be reached.
        """
        await self._redis.delete(
            "pos:exposure:total",
            "pos:daily_pnl",
            "pos:trade_count_today",
            "pos:daily_loss_alerted",
        )
        logger.info("Position sizer state cleared for new session")

    async def record_open(self, market_id: str, size_usd: float) -> None:
        """Record a new open position in Redis.

        Updates total exposure, per-market exposure, and today's trade count.

        Args:
            market_id: Polymarket market identifier.
            size_usd: Position size in USD.
        """
        await self._redis.incrbyfloat("pos:exposure:total", size_usd)
        await self._redis.incrbyfloat(f"pos:exposure:{market_id}", size_usd)
        await self._redis.incr_with_ttl("pos:trade_count_today", _secs_until_midnight_utc())
        logger.debug("record_open: market=%s size=%.2f", market_id, size_usd)

    async def record_close(self, market_id: str, size_usd: float, pnl_usd: float) -> None:
        """Record a closed position in Redis.

        Decrements total exposure, clears per-market exposure, and updates
        today's running P&L. Sets a 24h TTL on pos:daily_pnl if it is new.

        Args:
            market_id: Polymarket market identifier.
            size_usd: Original position size in USD (used to decrement exposure).
            pnl_usd: Realised profit/loss in USD (negative for losses).
        """
        await self._redis.incrbyfloat("pos:exposure:total", -size_usd)
        await self._redis.delete(f"pos:exposure:{market_id}")

        # incrbyfloat creates the key if absent — set TTL when first created.
        # Always use seconds-until-midnight-UTC so the key resets at midnight
        # regardless of when the first trade of the day closes.
        pnl_existed = await self._redis.get("pos:daily_pnl") is not None
        await self._redis.incrbyfloat("pos:daily_pnl", pnl_usd)
        if not pnl_existed:
            await self._redis.expire("pos:daily_pnl", _secs_until_midnight_utc())

        logger.debug("record_close: market=%s size=%.2f pnl=%.2f", market_id, size_usd, pnl_usd)

    async def get_exposure(self) -> dict[str, Any]:
        """Return current exposure breakdown for dashboard/logging.

        Returns:
            Dict with keys: total_usd, max_usd, utilisation_pct, daily_pnl,
            daily_loss_limit_usd, daily_loss_hit.
        """
        s = self._settings
        capital = s.starting_capital
        total = await self._get_total_exposure()
        daily_pnl = await self._get_daily_pnl()
        max_exposure = capital * s.ps_max_exposure_pct
        loss_limit = -(capital * s.ps_daily_loss_limit_pct)

        return {
            "total_usd": total,
            "max_usd": max_exposure,
            "utilisation_pct": total / capital * 100 if capital > 0 else 0.0,
            "daily_pnl": daily_pnl,
            "daily_loss_limit_usd": loss_limit,
            "daily_loss_hit": daily_pnl <= loss_limit,
        }

    # ------------------------------------------------------------------
    # Private Redis helpers
    # ------------------------------------------------------------------

    async def _get_total_exposure(self) -> float:
        """Read pos:exposure:total from Redis, defaulting to 0.0."""
        raw = await self._redis.get("pos:exposure:total")
        if raw is None:
            return 0.0
        try:
            return float(raw)
        except (TypeError, ValueError):
            return 0.0

    async def _get_daily_pnl(self) -> float:
        """Read pos:daily_pnl from Redis, defaulting to 0.0."""
        raw = await self._redis.get("pos:daily_pnl")
        if raw is None:
            return 0.0
        try:
            return float(raw)
        except (TypeError, ValueError):
            return 0.0
