# Paper Trading Engine — Component Spec
### Step 4 | Wires signal engine → safety gate → simulated orders → logging

---

## Purpose

The Paper Trading Engine is the orchestration layer that connects everything we've built into a single running loop. It takes real market data, detects real edges, runs signals through all 6 safety systems, simulates order execution, tracks positions, resolves them when contracts expire, and logs everything with full context.

This is identical to the live trading engine except: orders are simulated (instant fill at current price) instead of submitted to Polymarket. Every other system — circuit breaker, position sizing, rate limiting, order state, logging, reconnection — runs for real.

---

## High-Level Flow

```
┌─────────────────────────────────────────────────────────┐
│                   PAPER TRADING LOOP                     │
│                                                          │
│  Binance WS ──► Signal Engine ──► Safety Gate ──► Sim   │
│  Polymarket  ─┘    (edge?)    │     (allowed?)    Order  │
│                               │                    │     │
│                               ▼                    ▼     │
│                          Log SKIP            Log TRADE   │
│                                                    │     │
│                                                    ▼     │
│                                           Track Position │
│                                                    │     │
│                                                    ▼     │
│                                          5m Expires →    │
│                                          Resolve + Log   │
│                                           OUTCOME        │
└─────────────────────────────────────────────────────────┘
```

---

## The Main Loop (every signal detection cycle)

```
EVERY TIME the signal engine detects a potential edge:

1. SIGNAL DETECTION
   → binance_price from WebSocket
   → polymarket_prob from polling
   → true_prob from Black-Scholes model
   → edge = true_prob - polymarket_prob (for YES side)
   → Record signal_detected_at with high-precision timestamp

2. SAFETY GATE (check in this order — fail fast)
   
   a. Circuit Breaker check
      → cb.check_can_trade()
      → IF blocked: log_skip("circuit_breaker_halted"), STOP
   
   b. Edge threshold check  
      → IF edge < min_edge (5%): log_skip("edge_below_threshold"), STOP
   
   c. Duplicate check
      → order_manager.check_duplicate(market_id, side)
      → IF duplicate: log_skip("duplicate_order"), STOP
   
   d. Position sizing
      → ps.calculate_position_size(edge, entry_price, side)
      → IF size = 0: log_skip(result.cap_reason), STOP
   
   e. Rate limiter
      → rl.acquire("polymarket", "orders")
      → IF blocked: log_skip("rate_limited"), STOP

3. SIMULATE ORDER
   → Generate order_id
   → Create order via order_manager (state: CREATED)
   → Transition to SUBMITTED (instant in paper mode)
   → Transition to PENDING (instant)
   → Transition to CONFIRMED (instant)
   → Transition to FILLED (instant — fill at current polymarket price)
   → Record execution_latency_ms (time from signal to simulated fill)
   → Update position sizer exposure: ps.record_open()
   → Record trade in circuit breaker: cb.record_trade()

4. LOG TRADE
   → trade_logger.log_trade() with full 40+ field schema
   → All safety snapshot fields populated from real system state

5. TRACK POSITION
   → Add to active_positions dict
   → Position knows: market_id, side, shares, entry_price, resolution_time

6. RESOLVE POSITION (when 5m contract expires)
   → Determine resolution: did BTC go up or down vs strike?
   → Calculate P&L:
     IF signal_was_correct: pnl = shares × (1.0 - entry_price) - fees
     IF signal_was_wrong:   pnl = -(shares × entry_price)
   → Update circuit breaker: cb.record_outcome(pnl, won)
   → Update position sizer: ps.record_close(market_id, size, pnl)
   → Log outcome: trade_logger.log_outcome()
   → Remove from active_positions
```

---

## Contract Resolution Logic

BTC Up/Down 5m contracts resolve based on whether BTC price is above or below the strike at resolution time.

```
At resolution_time (5 minute mark):
  resolution_price = current Binance BTC price
  strike_price = contract strike (embedded in contract metadata)
  
  IF contract is "BTC Up":
    resolved_YES if resolution_price >= strike_price
    resolved_NO  if resolution_price < strike_price
  
  IF contract is "BTC Down":
    resolved_YES if resolution_price < strike_price
    resolved_NO  if resolution_price >= strike_price

For the bot's trade:
  IF bot bought YES and resolved YES: WIN
  IF bot bought YES and resolved NO:  LOSS
  IF bot bought NO  and resolved YES: LOSS
  IF bot bought NO  and resolved NO:  WIN
  
  WIN  pnl = shares × (1.0 - entry_price) × (1 - taker_fee)
  LOSS pnl = -(shares × entry_price)
  
  taker_fee = 0.072 (7.2% Polymarket taker fee)
```

---

## Position Tracker

```python
@dataclass
class PaperPosition:
    order_id: str
    market_id: str
    slug: str
    side: str                    # "YES" | "NO"
    shares: int
    entry_price: float
    size_usd: float
    opened_at: str               # ISO timestamp
    resolution_time: datetime    # When contract expires
    strike_price: float          # BTC price threshold
    signal_edge: float           # Edge at detection
    session_id: str
```

---

## Resolution Monitor

A background task that checks active positions every second:

```
EVERY 1 SECOND:
  FOR each position in active_positions:
    IF now() >= position.resolution_time:
      → Fetch current Binance price
      → Determine resolution (YES or NO)
      → Calculate P&L
      → Log outcome
      → Close position
      → Remove from active_positions
```

---

## Session Management

```
On startup:
  → Generate session_id: "paper_{uuid_short}"
  → Initialize all safety systems (CB, PS, RL, OM, TL, RC)
  → Register Binance + Polymarket feeds with reconnection manager
  → Start reconnection monitoring
  → Reconcile any stale orders from previous session
  → Telegram: "📊 Paper Trading started | session={session_id} | capital=${capital}"

On shutdown (graceful):
  → Stop reconnection monitoring  
  → Force-resolve any open positions at current price
  → Log session summary
  → Telegram: "📊 Paper Trading stopped | trades={n} | P&L=${pnl} | win_rate={pct}%"

On crash (ungraceful):
  → Docker restarts container
  → Startup reconciliation handles stale state
```

---

## Telegram Alerts During Paper Trading

| Event | Alert |
|---|---|
| Session start | "📊 Paper Trading started \| capital=$5,000" |
| Trade placed | "📈 PAPER BUY YES \| edge=22% \| size=$100 \| market=btc-updown-5m" |
| Trade resolved WIN | "✅ WIN +$54.90 \| edge was correct \| total P&L: +$123" |
| Trade resolved LOSS | "❌ LOSS -$45.10 \| total P&L: +$78" |
| Circuit breaker trip | "🚨 {BREAKER_TYPE}: {details}" |
| Daily summary | "📊 Daily: 24 trades \| 15W-9L \| +$87.30 \| win rate 62.5%" |
| Session stop | "📊 Paper Trading stopped \| P&L summary" |

---

## File Structure

```
src/core/paper_trading.py           ← Main engine
scripts/run_paper.py                ← Entry point script
tests/unit/test_paper_trading.py    ← Unit tests
docs/specs/paper-trading.md         ← This spec
```

---

## Class Design

```python
class PaperTradingEngine:
    def __init__(
        self,
        settings,
        redis_client,
        supabase_client,
        telegram,
        binance_feed,          # Existing BinanceWebSocket
        polymarket_feed,       # Existing PolymarketClient
        market_discovery,      # Existing MarketDiscovery
        signal_engine,         # Existing SignalEngine
        circuit_breaker,       # New — Concern 6
        position_sizer,        # New — Concern 5
        rate_limiter,          # New — Concern 2
        order_manager,         # New — Concern 8
        trade_logger,          # New — Concern 12
        reconnection_manager,  # New — Concern 4
    ):
        self._active_positions: dict[str, PaperPosition] = {}
        self._session_id: str = f"paper_{uuid4().hex[:12]}"
        ...

    async def start(self) -> None:
        """Main entry point. Starts all subsystems and the trading loop."""

    async def stop(self) -> None:
        """Graceful shutdown."""

    async def _trading_loop(self) -> None:
        """Main loop: detect signals, run safety gate, simulate trades."""

    async def _on_signal(self, signal: EdgeSignal) -> None:
        """Called when signal engine detects an edge. Runs safety gate."""

    async def _safety_gate(self, signal: EdgeSignal) -> tuple[bool, str]:
        """Run all safety checks in order. Returns (allowed, skip_reason)."""

    async def _simulate_order(self, signal: EdgeSignal, size_result) -> str:
        """Simulate order execution. Returns order_id."""

    async def _resolution_monitor(self) -> None:
        """Background task: check and resolve expired positions."""

    async def _resolve_position(self, position: PaperPosition) -> None:
        """Resolve a single position and log outcome."""

    async def _daily_summary(self) -> None:
        """Send daily summary via Telegram. Runs at midnight UTC."""

    async def get_status(self) -> dict:
        """Returns current engine status for dashboard."""
```

---

## Settings (added to src/config/settings.py)

```python
# Paper Trading
PT_ENABLED: bool = True
PT_TAKER_FEE: float = 0.072                   # 7.2% Polymarket taker fee
PT_SIGNAL_CHECK_INTERVAL_S: float = 0.1        # Check for signals every 100ms
PT_RESOLUTION_CHECK_INTERVAL_S: float = 1.0    # Check for expired positions every 1s
PT_TRADE_ALERT_ENABLED: bool = True            # Telegram per-trade alerts
PT_DAILY_SUMMARY_ENABLED: bool = True          # Daily summary at midnight UTC
PT_MAX_CONCURRENT_POSITIONS: int = 10          # Max open positions at once
```

---

## How It Relates to Edge Validator

The edge validator (currently running 24/7) **observes** edges but doesn't trade. The paper trading engine **acts** on edges.

They share:
- Binance WebSocket feed
- Polymarket client
- Market discovery
- Signal engine (probability + edge calculation)

The paper trading engine replaces the edge validator's observation loop with a trading loop. During paper trading, we can run both simultaneously — edge validator continues logging observations while paper trader acts on signals.

---

## Entry Point: scripts/run_paper.py

```python
"""Paper Trading Bot — Entry Point.

Usage:
    python scripts/run_paper.py
    
Environment:
    Requires .env with all API keys and settings.
    TRADING_MODE must be "paper".
"""
```

This script:
1. Loads settings from .env
2. Initializes all clients (Redis, Supabase, Telegram)
3. Initializes all safety systems
4. Creates PaperTradingEngine with all dependencies injected
5. Runs engine.start() with graceful shutdown on SIGINT/SIGTERM

---

## Docker Deployment

New Docker container alongside edge-validator:

```bash
docker run -d \
  --name paper-trader \
  --restart unless-stopped \
  --env-file /opt/polymarket-bot/.env \
  --log-driver json-file --log-opt max-size=50m \
  polymarket-bot python scripts/run_paper.py
```

Both containers can run simultaneously — they share the same Redis and Supabase but operate independently.

---

## Testing Requirements

1. **Safety gate tests:**
   - Signal with good edge passes all checks → trade placed
   - Signal with low edge → skipped with "edge_below_threshold"
   - Circuit breaker halted → skipped
   - Duplicate order → skipped
   - Position sizer returns 0 → skipped
   - Rate limited → skipped

2. **Simulated order tests:**
   - Order goes through full state machine: CREATED → FILLED
   - Position added to active_positions
   - Exposure updated in position sizer
   - Trade count updated in circuit breaker

3. **Resolution tests:**
   - BTC above strike → YES wins, NO loses
   - BTC below strike → NO wins, YES loses
   - P&L calculated correctly with taker fee
   - Outcome logged to trade_logger
   - Circuit breaker updated with outcome
   - Position sizer exposure reduced

4. **Integration tests:**
   - Full cycle: signal → safety → order → resolve → log
   - Multiple concurrent positions tracked correctly
   - Daily loss limit stops new trades mid-session
   - Circuit breaker halts after losing streak

---

## Success Metrics (first week of paper trading)

| Metric | Target | How to Measure |
|---|---|---|
| Trades per hour | 10-30 | trade_logs count |
| Win rate | > 55% | outcomes in trade_logs |
| Average edge at detection | > 15% | signal.edge_at_detection |
| Average edge decay | < 5% | signal.edge_decay |
| Circuit breaker trips | < 2 per day | circuit_breaker_events |
| Uptime | > 99% | connection_events |
| P&L (simulated) | Positive | SUM(pnl_usd) in trade_logs |

---

*This is where observation becomes action. Every system we've built exists to make this loop safe.*
