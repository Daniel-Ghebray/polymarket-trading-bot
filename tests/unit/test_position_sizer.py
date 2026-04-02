"""Unit tests for PositionSizer.

Tests are organised by layer, matching the spec:
  1. Kelly calculation
  2. Hard cap
  3. Confidence scaling
  4. Exposure limit
  5. Daily loss limit
  6. record_open / record_close / get_exposure
  7. Reasoning string & cap_reason accuracy
"""

from __future__ import annotations

import pytest

from src.config.settings import Settings
from src.safety.position_sizer import PositionSizer, PositionSizeResult


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def ps_settings() -> Settings:
    """Settings sized for unit tests ($5,000 paper capital)."""
    return Settings(
        starting_capital=5000.0,
        ps_max_per_trade_pct=0.02,
        ps_max_exposure_pct=0.20,
        ps_daily_loss_limit_pct=0.03,
        ps_use_half_kelly=True,
        ps_high_confidence_edge=0.15,
        ps_medium_confidence_edge=0.10,
        ps_low_confidence_edge=0.05,
        ps_min_edge_threshold=0.05,
        ps_high_confidence_mult=1.0,
        ps_medium_confidence_mult=0.5,
        ps_low_confidence_mult=0.25,
    )


@pytest.fixture
async def sizer(
    fake_redis,  # from conftest
    mock_telegram,  # from conftest
    ps_settings: Settings,
) -> PositionSizer:
    """PositionSizer wired to in-memory Redis and mock Telegram."""
    return PositionSizer(
        redis_client=fake_redis,
        telegram=mock_telegram,
        settings=ps_settings,
    )


# ---------------------------------------------------------------------------
# 1. Kelly calculation tests
# ---------------------------------------------------------------------------


class TestKellyCalculation:
    def test_yes_side_canonical(self, sizer: PositionSizer) -> None:
        """Edge 22%, price 0.45, YES → correct Half Kelly fraction."""
        # odds = 0.55 / 0.45 = 1.2222..., kelly = 0.22 / 1.2222 ≈ 0.18
        # half = 0.09
        result = sizer.calculate_kelly(edge=0.22, entry_price=0.45, side="YES")
        assert abs(result - 0.09) < 0.001

    def test_half_kelly_is_exactly_half_of_full_kelly(
        self, sizer: PositionSizer, ps_settings: Settings
    ) -> None:
        """Half Kelly is always exactly half of full Kelly."""
        half = sizer.calculate_kelly(edge=0.22, entry_price=0.45, side="YES")

        # Temporarily disable half Kelly
        ps_settings.ps_use_half_kelly = False
        full = sizer.calculate_kelly(edge=0.22, entry_price=0.45, side="YES")
        ps_settings.ps_use_half_kelly = True

        assert abs(full - half * 2) < 1e-9

    def test_small_edge(self, sizer: PositionSizer) -> None:
        """Edge 5%, price 0.50 → small but positive Kelly fraction."""
        result = sizer.calculate_kelly(edge=0.05, entry_price=0.50, side="YES")
        assert result > 0.0
        assert result < 0.05

    def test_zero_edge_returns_zero(self, sizer: PositionSizer) -> None:
        result = sizer.calculate_kelly(edge=0.0, entry_price=0.50, side="YES")
        assert result == 0.0

    def test_negative_edge_returns_zero(self, sizer: PositionSizer) -> None:
        result = sizer.calculate_kelly(edge=-0.10, entry_price=0.50, side="YES")
        assert result == 0.0

    def test_no_side(self, sizer: PositionSizer) -> None:
        """NO side should use complementary odds."""
        yes = sizer.calculate_kelly(edge=0.22, entry_price=0.45, side="YES")
        # For NO at price 0.55: odds = 0.45/0.55 ≈ 0.818
        no = sizer.calculate_kelly(edge=0.22, entry_price=0.55, side="NO")
        # Both have the same underlying market — odds should differ
        assert yes != no
        assert no > 0.0

    def test_degenerate_price_zero(self, sizer: PositionSizer) -> None:
        result = sizer.calculate_kelly(edge=0.22, entry_price=0.0, side="YES")
        assert result == 0.0

    def test_degenerate_price_one(self, sizer: PositionSizer) -> None:
        result = sizer.calculate_kelly(edge=0.22, entry_price=1.0, side="YES")
        assert result == 0.0

    def test_result_clamped_to_one(self, sizer: PositionSizer) -> None:
        """Unrealistically large edge should still clamp at 1.0."""
        result = sizer.calculate_kelly(edge=100.0, entry_price=0.50, side="YES")
        assert result <= 1.0


# ---------------------------------------------------------------------------
# 2. Hard cap tests
# ---------------------------------------------------------------------------


class TestHardCap:
    @pytest.mark.asyncio
    async def test_kelly_above_cap_is_capped(self, sizer: PositionSizer) -> None:
        """Kelly 9% capped to 2% → applied = 2%, size = $100."""
        # edge=22%, price=0.45 → half kelly ≈ 9% → capped at 2%
        result = await sizer.calculate_position_size(
            edge=0.22, entry_price=0.45, side="YES"
        )
        assert result.allowed is True
        assert result.hard_cap_fraction == pytest.approx(0.02)
        assert result.applied_fraction == pytest.approx(0.02)
        assert result.size_usd == pytest.approx(100.0)  # 2% × $5,000
        assert result.cap_reason == "hard_cap"

    @pytest.mark.asyncio
    async def test_kelly_below_cap_not_capped(self, sizer: PositionSizer) -> None:
        """Kelly 1% not capped → applied = kelly fraction.

        At edge=5%, price=0.30 YES:
          odds = 0.70/0.30 = 2.333
          full kelly = 0.05/2.333 ≈ 0.0214
          half kelly ≈ 0.0107 < 2% hard cap
        """
        result = await sizer.calculate_position_size(
            edge=0.05, entry_price=0.30, side="YES"
        )
        assert result.allowed is True
        assert result.applied_fraction < 0.02
        assert result.cap_reason == "kelly"

    @pytest.mark.asyncio
    async def test_capital_times_cap_equals_max(self, sizer: PositionSizer) -> None:
        """$5,000 × 2% = $100 max per trade (before confidence scaling)."""
        result = await sizer.calculate_position_size(
            edge=0.22, entry_price=0.45, side="YES"
        )
        assert result.hard_cap_fraction * 5000.0 == pytest.approx(100.0)


# ---------------------------------------------------------------------------
# 3. Confidence scaling tests
# ---------------------------------------------------------------------------


class TestConfidenceScaling:
    def test_high_confidence(self, sizer: PositionSizer) -> None:
        assert sizer.get_confidence_multiplier(0.20) == 1.0

    def test_high_confidence_boundary(self, sizer: PositionSizer) -> None:
        assert sizer.get_confidence_multiplier(0.15) == 1.0

    def test_medium_confidence(self, sizer: PositionSizer) -> None:
        assert sizer.get_confidence_multiplier(0.12) == 0.5

    def test_medium_confidence_boundary(self, sizer: PositionSizer) -> None:
        assert sizer.get_confidence_multiplier(0.10) == 0.5

    def test_low_confidence(self, sizer: PositionSizer) -> None:
        assert sizer.get_confidence_multiplier(0.07) == 0.25

    def test_low_confidence_boundary(self, sizer: PositionSizer) -> None:
        assert sizer.get_confidence_multiplier(0.05) == 0.25

    def test_below_threshold_returns_zero(self, sizer: PositionSizer) -> None:
        assert sizer.get_confidence_multiplier(0.03) == 0.0
        assert sizer.get_confidence_multiplier(0.0) == 0.0
        assert sizer.get_confidence_multiplier(-0.1) == 0.0

    @pytest.mark.asyncio
    async def test_calculate_applies_medium_multiplier(
        self, sizer: PositionSizer
    ) -> None:
        """Edge 12% → 0.5× → size halved after hard cap."""
        result = await sizer.calculate_position_size(
            edge=0.12, entry_price=0.45, side="YES"
        )
        assert result.confidence_multiplier == 0.5
        # Hard cap = $100, × 0.5 = $50
        assert result.size_usd == pytest.approx(50.0)

    @pytest.mark.asyncio
    async def test_calculate_applies_low_multiplier(
        self, sizer: PositionSizer
    ) -> None:
        """Edge 7% → 0.25× → size quartered after hard cap."""
        result = await sizer.calculate_position_size(
            edge=0.07, entry_price=0.45, side="YES"
        )
        assert result.confidence_multiplier == 0.25
        assert result.size_usd == pytest.approx(25.0)

    @pytest.mark.asyncio
    async def test_below_threshold_not_allowed(self, sizer: PositionSizer) -> None:
        """Edge 3% → size = 0, allowed = False."""
        result = await sizer.calculate_position_size(
            edge=0.03, entry_price=0.50, side="YES"
        )
        assert result.size_usd == 0.0
        assert result.allowed is False
        assert result.cap_reason == "below_threshold"


# ---------------------------------------------------------------------------
# 4. Exposure limit tests
# ---------------------------------------------------------------------------


class TestExposureLimit:
    @pytest.mark.asyncio
    async def test_full_size_allowed_when_no_exposure(
        self, sizer: PositionSizer
    ) -> None:
        """No open positions → full size allowed."""
        result = await sizer.calculate_position_size(
            edge=0.22, entry_price=0.45, side="YES"
        )
        assert result.allowed is True
        assert result.size_usd > 0.0

    @pytest.mark.asyncio
    async def test_reduced_when_near_exposure_cap(
        self, sizer: PositionSizer, fake_redis
    ) -> None:
        """Exposure $900, max $1000, proposed $100 → fits exactly."""
        await fake_redis.set("pos:exposure:total", "900.0")
        result = await sizer.calculate_position_size(
            edge=0.22, entry_price=0.45, side="YES"
        )
        # $100 proposed, $100 available → fits
        assert result.allowed is True
        assert result.size_usd == pytest.approx(100.0)

    @pytest.mark.asyncio
    async def test_reduced_to_available_when_partially_full(
        self, sizer: PositionSizer, fake_redis
    ) -> None:
        """Exposure $950, max $1000, proposed $100 → reduced to $50."""
        await fake_redis.set("pos:exposure:total", "950.0")
        result = await sizer.calculate_position_size(
            edge=0.22, entry_price=0.45, side="YES"
        )
        assert result.size_usd == pytest.approx(50.0)
        assert result.cap_reason == "exposure_cap"

    @pytest.mark.asyncio
    async def test_blocked_when_at_exposure_cap(
        self, sizer: PositionSizer, fake_redis
    ) -> None:
        """Exposure $1,000 → size = 0, reason = exposure_cap."""
        await fake_redis.set("pos:exposure:total", "1000.0")
        result = await sizer.calculate_position_size(
            edge=0.22, entry_price=0.45, side="YES"
        )
        assert result.size_usd == 0.0
        assert result.allowed is False
        assert result.cap_reason == "exposure_cap"

    @pytest.mark.asyncio
    async def test_blocked_when_over_exposure_cap(
        self, sizer: PositionSizer, fake_redis
    ) -> None:
        """Exposure $1,100 (over cap) → size = 0."""
        await fake_redis.set("pos:exposure:total", "1100.0")
        result = await sizer.calculate_position_size(
            edge=0.22, entry_price=0.45, side="YES"
        )
        assert result.size_usd == 0.0
        assert result.allowed is False


# ---------------------------------------------------------------------------
# 5. Daily loss limit tests
# ---------------------------------------------------------------------------


class TestDailyLossLimit:
    @pytest.mark.asyncio
    async def test_trading_allowed_when_pnl_ok(
        self, sizer: PositionSizer, fake_redis
    ) -> None:
        """Daily P&L at -2% → trading allowed."""
        await fake_redis.set("pos:daily_pnl", "-100.0")  # -2% of $5,000
        result = await sizer.calculate_position_size(
            edge=0.22, entry_price=0.45, side="YES"
        )
        assert result.allowed is True

    @pytest.mark.asyncio
    async def test_blocked_when_loss_limit_hit(
        self, sizer: PositionSizer, fake_redis
    ) -> None:
        """Daily P&L at exactly -3% → blocked."""
        await fake_redis.set("pos:daily_pnl", "-150.0")  # -3% of $5,000
        result = await sizer.calculate_position_size(
            edge=0.22, entry_price=0.45, side="YES"
        )
        assert result.size_usd == 0.0
        assert result.allowed is False
        assert result.cap_reason == "daily_loss_limit"

    @pytest.mark.asyncio
    async def test_blocked_when_loss_limit_exceeded(
        self, sizer: PositionSizer, fake_redis
    ) -> None:
        """Daily P&L at -3.1% → blocked."""
        await fake_redis.set("pos:daily_pnl", "-155.0")  # -3.1% of $5,000
        result = await sizer.calculate_position_size(
            edge=0.22, entry_price=0.45, side="YES"
        )
        assert result.size_usd == 0.0
        assert result.allowed is False

    @pytest.mark.asyncio
    async def test_telegram_alerted_on_daily_loss(
        self, sizer: PositionSizer, fake_redis, mock_telegram
    ) -> None:
        """Telegram is notified when daily loss limit is hit."""
        await fake_redis.set("pos:daily_pnl", "-200.0")
        await sizer.calculate_position_size(edge=0.22, entry_price=0.45, side="YES")
        mock_telegram.send.assert_called_once()
        call_args = mock_telegram.send.call_args[0][0]
        assert "DAILY LOSS LIMIT" in call_args

    @pytest.mark.asyncio
    async def test_no_pnl_key_means_allowed(self, sizer: PositionSizer) -> None:
        """No daily P&L key in Redis → treat as 0, trading allowed."""
        result = await sizer.calculate_position_size(
            edge=0.22, entry_price=0.45, side="YES"
        )
        assert result.allowed is True


# ---------------------------------------------------------------------------
# 6. record_open / record_close / get_exposure
# ---------------------------------------------------------------------------


class TestExposureTracking:
    @pytest.mark.asyncio
    async def test_record_open_increases_exposure(
        self, sizer: PositionSizer, fake_redis
    ) -> None:
        await sizer.record_open("market-abc", 100.0)
        total = await fake_redis.get("pos:exposure:total")
        market = await fake_redis.get("pos:exposure:market-abc")
        assert float(total) == pytest.approx(100.0)
        assert float(market) == pytest.approx(100.0)

    @pytest.mark.asyncio
    async def test_record_open_accumulates(
        self, sizer: PositionSizer, fake_redis
    ) -> None:
        await sizer.record_open("market-abc", 100.0)
        await sizer.record_open("market-xyz", 50.0)
        total = float(await fake_redis.get("pos:exposure:total"))
        assert total == pytest.approx(150.0)

    @pytest.mark.asyncio
    async def test_record_open_increments_trade_count(
        self, sizer: PositionSizer, fake_redis
    ) -> None:
        await sizer.record_open("market-abc", 100.0)
        await sizer.record_open("market-def", 50.0)
        count = await fake_redis.get("pos:trade_count_today")
        assert int(count) == 2

    @pytest.mark.asyncio
    async def test_record_close_decreases_exposure(
        self, sizer: PositionSizer, fake_redis
    ) -> None:
        await fake_redis.set("pos:exposure:total", "200.0")
        await fake_redis.set("pos:exposure:market-abc", "100.0")
        await sizer.record_close("market-abc", size_usd=100.0, pnl_usd=5.0)
        total = float(await fake_redis.get("pos:exposure:total"))
        market = await fake_redis.get("pos:exposure:market-abc")
        assert total == pytest.approx(100.0)
        assert market is None

    @pytest.mark.asyncio
    async def test_record_close_updates_daily_pnl(
        self, sizer: PositionSizer, fake_redis
    ) -> None:
        await sizer.record_close("market-abc", size_usd=100.0, pnl_usd=-20.0)
        pnl = float(await fake_redis.get("pos:daily_pnl"))
        assert pnl == pytest.approx(-20.0)

    @pytest.mark.asyncio
    async def test_record_close_accumulates_pnl(
        self, sizer: PositionSizer, fake_redis
    ) -> None:
        await sizer.record_close("market-abc", size_usd=100.0, pnl_usd=10.0)
        await sizer.record_close("market-xyz", size_usd=50.0, pnl_usd=-5.0)
        pnl = float(await fake_redis.get("pos:daily_pnl"))
        assert pnl == pytest.approx(5.0)

    @pytest.mark.asyncio
    async def test_get_exposure_structure(self, sizer: PositionSizer) -> None:
        exposure = await sizer.get_exposure()
        assert set(exposure.keys()) == {
            "total_usd",
            "max_usd",
            "utilisation_pct",
            "daily_pnl",
            "daily_loss_limit_usd",
            "daily_loss_hit",
        }

    @pytest.mark.asyncio
    async def test_get_exposure_values(self, sizer: PositionSizer, fake_redis) -> None:
        await fake_redis.set("pos:exposure:total", "500.0")
        await fake_redis.set("pos:daily_pnl", "-100.0")
        exposure = await sizer.get_exposure()
        assert exposure["total_usd"] == pytest.approx(500.0)
        assert exposure["max_usd"] == pytest.approx(1000.0)  # 20% × $5,000
        assert exposure["utilisation_pct"] == pytest.approx(10.0)  # 500/5000 × 100
        assert exposure["daily_pnl"] == pytest.approx(-100.0)
        assert exposure["daily_loss_limit_usd"] == pytest.approx(-150.0)
        assert exposure["daily_loss_hit"] is False

    @pytest.mark.asyncio
    async def test_get_exposure_loss_hit_flag(
        self, sizer: PositionSizer, fake_redis
    ) -> None:
        await fake_redis.set("pos:daily_pnl", "-150.0")
        exposure = await sizer.get_exposure()
        assert exposure["daily_loss_hit"] is True


# ---------------------------------------------------------------------------
# 7. Reasoning string and cap_reason accuracy
# ---------------------------------------------------------------------------


class TestReasoningAndCapReason:
    @pytest.mark.asyncio
    async def test_reasoning_is_non_empty(self, sizer: PositionSizer) -> None:
        result = await sizer.calculate_position_size(
            edge=0.22, entry_price=0.45, side="YES"
        )
        assert result.reasoning
        assert len(result.reasoning) > 20

    @pytest.mark.asyncio
    async def test_reasoning_contains_key_fields(self, sizer: PositionSizer) -> None:
        result = await sizer.calculate_position_size(
            edge=0.22, entry_price=0.45, side="YES"
        )
        assert "Capital" in result.reasoning
        assert "Edge" in result.reasoning
        assert "Kelly" in result.reasoning
        assert "Final" in result.reasoning

    @pytest.mark.asyncio
    async def test_cap_reason_hard_cap(self, sizer: PositionSizer) -> None:
        """Large edge → Kelly exceeds hard cap → cap_reason = hard_cap."""
        result = await sizer.calculate_position_size(
            edge=0.22, entry_price=0.45, side="YES"
        )
        assert result.cap_reason == "hard_cap"

    @pytest.mark.asyncio
    async def test_cap_reason_kelly(self, sizer: PositionSizer) -> None:
        """Small edge at favourable odds → Kelly below hard cap → cap_reason = kelly."""
        # edge=5%, price=0.30 YES → half kelly ≈ 1.07% < 2% hard cap
        result = await sizer.calculate_position_size(
            edge=0.05, entry_price=0.30, side="YES"
        )
        assert result.cap_reason == "kelly"

    @pytest.mark.asyncio
    async def test_cap_reason_exposure(
        self, sizer: PositionSizer, fake_redis
    ) -> None:
        await fake_redis.set("pos:exposure:total", "1000.0")
        result = await sizer.calculate_position_size(
            edge=0.22, entry_price=0.45, side="YES"
        )
        assert result.cap_reason == "exposure_cap"

    @pytest.mark.asyncio
    async def test_cap_reason_daily_loss(
        self, sizer: PositionSizer, fake_redis
    ) -> None:
        await fake_redis.set("pos:daily_pnl", "-200.0")
        result = await sizer.calculate_position_size(
            edge=0.22, entry_price=0.45, side="YES"
        )
        assert result.cap_reason == "daily_loss_limit"

    @pytest.mark.asyncio
    async def test_cap_reason_below_threshold(self, sizer: PositionSizer) -> None:
        result = await sizer.calculate_position_size(
            edge=0.03, entry_price=0.50, side="YES"
        )
        assert result.cap_reason == "below_threshold"

    @pytest.mark.asyncio
    async def test_shares_calculated_correctly(self, sizer: PositionSizer) -> None:
        """shares = floor(size_usd / entry_price)."""
        result = await sizer.calculate_position_size(
            edge=0.22, entry_price=0.45, side="YES"
        )
        # size_usd = $100, entry = 0.45 → shares = floor(100/0.45) = 222
        expected_shares = int(result.size_usd / 0.45)
        assert result.shares == expected_shares

    @pytest.mark.asyncio
    async def test_result_is_position_size_result(self, sizer: PositionSizer) -> None:
        result = await sizer.calculate_position_size(
            edge=0.22, entry_price=0.45, side="YES"
        )
        assert isinstance(result, PositionSizeResult)
