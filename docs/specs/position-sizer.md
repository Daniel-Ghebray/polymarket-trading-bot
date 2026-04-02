# Position Sizing & Risk Management — Component Spec
### Concern 5 | Priority: Paper Trading (must-have before any trading)

---

## Purpose

Controls how much capital to risk per trade. The single biggest determinant of long-term survival. The circuit breaker stops catastrophic runs — position sizing prevents any single trade from being catastrophic in the first place.

---

## Capital Configuration

| Parameter | Value | Source |
|---|---|---|
| Paper trading capital | $5,000 | `PAPER_TRADING_CAPITAL` in settings |
| Live trading capital | $300 | `LIVE_TRADING_CAPITAL` in settings |
| Active capital | Determined by `TRADING_MODE` (paper/live) | settings |

---

## Four Layers of Protection

### Layer 1 — Kelly Criterion (optimal sizing)

Calculates the mathematically optimal fraction of capital to bet.

```
Kelly % = edge / odds

For binary Polymarket contracts (YES/NO):
  odds = (1 - entry_price) / entry_price    (for YES side)
  
  Example:
    entry_price = 0.45 (buy YES at 45 cents)
    odds = 0.55 / 0.45 = 1.222
    edge = 0.22 (22%)
    kelly = 0.22 / 1.222 = 18.0%

Half Kelly (always used in practice):
    half_kelly = 18.0% / 2 = 9.0%
    
    On $5,000 capital → $450 position
```

**Why Half Kelly:** Full Kelly assumes perfect edge estimation. We don't have perfect estimation. Half Kelly sacrifices ~25% of theoretical growth for ~50% reduction in variance. Always safer.

---

### Layer 2 — Hard Caps (non-negotiable limits)

These override Kelly if Kelly suggests more.

| Limit | Value | Redis Key |
|---|---|---|
| Max per trade | 2% of capital | — (calculated) |
| Max total exposure | 20% of capital | `pos:exposure:total` |
| Daily loss limit | -3% of capital | `pos:daily_pnl` |

```
Example on $5,000 capital:
  Max per trade:     $100  (2% × $5,000)
  Max total exposure: $1,000 (20% × $5,000)
  Daily loss limit:  -$150  (3% × $5,000)
```

**The caps always win:**
```
Kelly says $450 (9%) → Hard cap says $100 (2%) → Trade size = $100
Kelly says $50  (1%) → Hard cap says $100 (2%) → Trade size = $50
```

---

### Layer 3 — Confidence Scaling

Position size scales down for weaker signals.

| Edge Strength | Confidence | Size Multiplier |
|---|---|---|
| edge >= 15% | High | 1.0× (full allowed size) |
| 10% <= edge < 15% | Medium | 0.5× |
| 5% <= edge < 10% | Low | 0.25× |
| edge < 5% | Below threshold | 0× (no trade) |

```
Example:
  Capital: $5,000
  Kelly suggests: $200
  Hard cap: $100
  Capped size: $100
  
  Edge = 8% → Low confidence → 0.25 × $100 = $25 position
  Edge = 12% → Medium confidence → 0.5 × $100 = $50 position
  Edge = 20% → High confidence → 1.0 × $100 = $100 position
```

---

### Layer 4 — Exposure Check

Before placing any trade, verify total open exposure won't exceed 20%.

```
current_exposure = GET pos:exposure:total from Redis
proposed_trade = calculated position size
new_exposure = current_exposure + proposed_trade

IF new_exposure > (capital × 0.20):
  → Reduce trade size to fit within limit
  → OR skip trade if minimum size can't fit
  → Log: "EXPOSURE_CAP: proposed {X} reduced to {Y}, exposure at {Z}%"
```

---

## Daily Loss Limit

Tracked separately from circuit breaker's loss breaker. This is the position sizer's own guard.

```
On every trade outcome:
  Update pos:daily_pnl (TTL 86400s — resets at midnight UTC)
  
  IF pos:daily_pnl < -(capital × 0.03):
    → Stop sizing any new trades (return size = 0)
    → Telegram: "⚠️ DAILY LOSS LIMIT: Down {pct}% today. No new trades."
    → Log reason
    → Resets automatically at next UTC midnight
```

Note: The circuit breaker's loss breaker (-5% daily) is a harder stop that requires manual reset. The position sizer's -3% limit is an earlier warning that auto-resets daily.

---

## Redis Keys

| Key | Type | TTL | Purpose |
|---|---|---|---|
| `pos:exposure:total` | FLOAT (string) | None | Current total open exposure in USD |
| `pos:exposure:{market_id}` | FLOAT (string) | None | Exposure per market |
| `pos:daily_pnl` | FLOAT (string) | 86400s | Running P&L for today |
| `pos:trade_count_today` | INT | 86400s | Number of trades placed today |

---

## File Structure

```
src/safety/position_sizer.py       ← Main implementation
tests/unit/test_position_sizer.py  ← Unit tests
docs/specs/position-sizer.md       ← This spec
```

---

## Class Design

```python
class PositionSizer:
    def __init__(self, redis_client, telegram, settings):
        ...

    def calculate_kelly(self, edge: float, entry_price: float, side: str) -> float:
        """Pure math — returns Kelly fraction (0.0 to 1.0).
        Uses Half Kelly always."""

    def get_confidence_multiplier(self, edge: float) -> float:
        """Returns 0.0, 0.25, 0.5, or 1.0 based on edge strength."""

    async def calculate_position_size(
        self, 
        edge: float, 
        entry_price: float, 
        side: str
    ) -> PositionSizeResult:
        """Main entry point. Returns size in USD + full reasoning.
        
        Steps:
        1. Calculate Kelly fraction
        2. Apply hard cap (min of Kelly, 2%)
        3. Convert to USD
        4. Apply confidence multiplier
        5. Check exposure limit — reduce if needed
        6. Check daily loss limit — return 0 if hit
        7. Return result with full reasoning trail
        """

    async def record_open(self, market_id: str, size_usd: float) -> None:
        """Called when a position is opened. Updates exposure in Redis."""

    async def record_close(self, market_id: str, size_usd: float, pnl_usd: float) -> None:
        """Called when a position is closed. Updates exposure and daily P&L."""

    async def get_exposure(self) -> dict:
        """Returns current exposure breakdown for dashboard/logging."""


@dataclass
class PositionSizeResult:
    size_usd: float              # Final position size in USD
    shares: int                  # Number of shares (size_usd / entry_price)
    kelly_fraction: float        # Raw Half Kelly fraction
    hard_cap_fraction: float     # The 2% cap
    applied_fraction: float      # What was actually used
    confidence_multiplier: float # 0.25, 0.5, or 1.0
    cap_reason: str              # "kelly" | "hard_cap" | "exposure_cap" | "daily_loss_limit"
    reasoning: str               # Human-readable explanation
    allowed: bool                # Whether trade is allowed at all
```

---

## Settings (added to src/config/settings.py)

```python
# Position Sizing
PS_MAX_PER_TRADE_PCT: float = 0.02           # 2% of capital
PS_MAX_EXPOSURE_PCT: float = 0.20            # 20% of capital
PS_DAILY_LOSS_LIMIT_PCT: float = 0.03        # 3% of capital
PS_USE_HALF_KELLY: bool = True               # Always True in production

# Confidence tiers
PS_HIGH_CONFIDENCE_EDGE: float = 0.15        # 15%+ edge
PS_MEDIUM_CONFIDENCE_EDGE: float = 0.10      # 10-15% edge  
PS_LOW_CONFIDENCE_EDGE: float = 0.05         # 5-10% edge
PS_MIN_EDGE_THRESHOLD: float = 0.05          # Below 5% — no trade

# Confidence multipliers
PS_HIGH_CONFIDENCE_MULT: float = 1.0
PS_MEDIUM_CONFIDENCE_MULT: float = 0.5
PS_LOW_CONFIDENCE_MULT: float = 0.25
```

---

## Reasoning Log Format

Every trade logs the full sizing decision:

```
"Capital: $5,000 | Edge: 22% | Kelly: 18.0% | Half Kelly: 9.0% | 
 Hard cap: 2.0% | Applied: 2.0% = $100.00 | Confidence: HIGH (1.0×) | 
 Final: $100.00 | Exposure: $350/$1,000 (35%) | Reason: hard_cap_applied"
```

This goes into the trade log (Concern 12) as structured fields AND as a human-readable string.

---

## Testing Requirements

1. **Kelly calculation tests:**
   - Edge 22%, price 0.45, YES side → correct Kelly fraction
   - Edge 5%, price 0.50 → small Kelly
   - Edge 0% → returns 0
   - Negative edge → returns 0
   - Half Kelly is always exactly half of full Kelly

2. **Hard cap tests:**
   - Kelly 9% capped to 2% → applied = 2%
   - Kelly 1% not capped → applied = 1%
   - $5,000 capital × 2% = $100 max

3. **Confidence scaling tests:**
   - Edge 20% → multiplier 1.0
   - Edge 12% → multiplier 0.5
   - Edge 7% → multiplier 0.25
   - Edge 3% → size = 0, allowed = False

4. **Exposure limit tests:**
   - Exposure at $900, max $1,000, proposed $200 → reduced to $100
   - Exposure at $1,000 → size = 0, reason = exposure_cap
   - Exposure at $0 → full size allowed

5. **Daily loss limit tests:**
   - Daily P&L at -2% → trading allowed
   - Daily P&L at -3.1% → size = 0, allowed = False

6. **Integration with circuit breaker:**
   - Position sizer returns size = 0 when daily loss hit
   - Circuit breaker trips independently at -5%

7. **Reasoning string tests:**
   - Every result has non-empty reasoning
   - Cap reason correctly identifies which limit was binding

---

## Integration Points

- **Signal Engine** → passes edge + entry_price to `calculate_position_size()`
- **Order Manager** → uses `size_usd` and `shares` from result
- **Trade Logger** → logs full `PositionSizeResult` fields
- **Circuit Breaker** → position sizer's daily loss (-3%) is softer than CB's (-5%)
- **Dashboard** → calls `get_exposure()` for live display

---

## Key Principle

> Position sizing is not about maximizing gains. It's about surviving long enough for your edge to compound. A bot that sizes correctly with a small edge will outperform a bot that sizes aggressively with a large edge — because the aggressive bot eventually blows up.

---

*The circuit breaker stops catastrophic runs. Position sizing prevents any single trade from being catastrophic.*
