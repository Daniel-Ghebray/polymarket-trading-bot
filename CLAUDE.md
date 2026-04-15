# CLAUDE.md — Polymarket Latency Arbitrage Bot
### Context file for Claude Code. Read this FIRST in every session.

---

## WHAT THIS PROJECT IS

A **Polymarket latency arbitrage bot** that detects and trades price lag between Polymarket prediction markets and reference crypto exchanges (Binance, Coinbase). When Polymarket probabilities lag behind real-time crypto price movements, the bot trades the mispricing automatically.

**One-sentence summary:** Detect crypto price moves on Binance → calculate true probability → compare to Polymarket price → trade the difference before the market catches up.

**Current phase:** Paper trading — live on production server (`root@87.99.133.68`) since 2026-04-04. All 6 paper trading safety concerns are complete and wired into the trading loop.

---

## ARCHITECTURE — THREE LAYERS

### Layer 1: Core Trading Bot (CRITICAL PATH — NO AI)
Pure async Python. Sub-100ms signal-to-order execution. Zero LLM calls on this path.

```
Binance WebSocket → Price Update
  → Signal Engine (calculate true probability)
  → Edge Calculator (true_prob - polymarket_prob)
  → Safety Checks (all 12 concerns)
  → Order Submission (py-clob-client)
  → State Tracking (Redis)
  → Logging (Supabase)
```

**Hard rule:** LLMs are NEVER on the critical trading path. Ever.

### Layer 2: Learning & Analysis Agent (OFF CRITICAL PATH)
Runs nightly. Reads trade logs from Supabase. Analyzes performance. Recommends parameter adjustments for human review. Uses AI — acceptable because it runs async, never blocks trades.

### Layer 3: Market Research Agent (ASYNC ADVISORY)
Monitors news and market conditions. Identifies new market opportunities. Feeds recommendations for human review. Never triggers trades directly.

---

## TECH STACK

| Component | Technology | Why |
|---|---|---|
| Core bot language | Python 3.12+ with asyncio | Async, non-blocking, best trading bot ecosystem |
| HTTP client | aiohttp | Async HTTP, WebSocket support |
| Polymarket SDK | py-clob-client | Official Polymarket CLOB API |
| Blockchain | web3.py | Polygon interaction |
| Permanent storage | Supabase (PostgreSQL) | Trade logs, signal history, outcomes, learning data |
| Time-series | TimescaleDB extension | Hypertable compression for trade logs and price history |
| Real-time state | Upstash (Redis) | Rate limiting, circuit breakers, order state, position tracking |
| Alerts | Telegram Bot API | Real-time phone notifications for critical events |
| CI/CD | GitHub Actions | Automated checks on every PR |
| Containerization | Docker + Docker Compose | Local dev parity |
| Dashboard | Plain HTML + JS (no framework) | Live read-only dashboard reading directly from Supabase |

### Why these choices
- **us-east-1 for everything** — Binance, Coinbase, and Polygon RPC infra live there. Lowest latency to exchanges.
- **Supabase = filing cabinet** — permanent, slower, stores everything forever.
- **Redis = whiteboard** — fast, temporary, stores what is happening RIGHT NOW.
- **Telegram alongside future UI** — UI is for reviewing ("how is my bot doing?"). Telegram is for emergencies ("your bot needs you RIGHT NOW at 3am").

---

## INFRASTRUCTURE STATUS

### Complete ✅
- GitHub private repo: `polymarket-bot`
- Branch protection enabled
- Supabase PostgreSQL: `us-east-1`, healthy
- Upstash Redis: `us-east-1`, persistence + TLS + REST API enabled
- GitHub Secrets: all 8 configured (see Security section)
- Telegram bot token: configured

### Also running ✅
- CI/CD pipeline (GitHub Actions)
- Docker container `paper-trader` on `root@87.99.133.68`
- Paper trading engine (`src/core/paper_trading.py`)
- Live dashboard (`dashboard/index.html`) reading from Supabase
- All 6 paper trading safety concerns wired and active

---

## THE 12 CRITICAL BOT CONCERNS

Every single one must be addressed before live trading. Implementation status tracked here.

### Paper Trading Prerequisites (ALL COMPLETE ✅)
- [x] **6. Circuit Breaker** — Velocity, loss, accuracy, latency breakers. State in Redis. Any breaker can halt trading. Manual reset for loss/accuracy breakers.
- [x] **5. Position Sizing** — Hard max 2% per trade. Half-Kelly. Max 20% total exposure. Daily loss limit -3%. Exposure tracked in Redis.
- [x] **4. Reconnection Logic** — Heartbeat monitor, exponential backoff (1s→16s). Separate handlers per feed. State re-sync on reconnect.
- [x] **8. Order State Management** — Full state machine: CREATED→SUBMITTED→PENDING→CONFIRMED→FILLED/FAILED. Redis primary store. Duplicate prevention. Startup reconciliation.
- [x] **12. Rich Logging** — Full trade schema (see Logging section). Every signal, skip, trade, error logged with complete context. Weekly analysis queries.
- [x] **2. Rate Limiting** — Redis atomic counters with TTL. Per-exchange limits (Binance: 1200/min prices, 10/s orders; Polymarket: 10/s orders). Exponential backoff on 429s.

### Live Trading Prerequisites (ALL required before real money)
- [ ] **3. Slippage Checks** — Order book depth check before every order. Max slippage tolerance (default 0.5%). Rolling average tracking. Market blacklisting.
- [ ] **11. Signal Decay Validation** — Edge recalculated at submission time. Min viable edge at submission (default 5%). Max signal age (default 200ms). Decay logging.
- [ ] **9. Resolution Risk** — Time-to-resolution rules: <5min never trade, 5-15min 25% size, 15-60min 50% size. Force exit at 5min remaining. Stop-loss at 50% against.
- [ ] **1. Gas Fee Optimization** — Track per transaction. Include in edge calculation. Dynamic gas pricing via oracle. Daily spend monitoring. Never trade if gas > 10% of expected profit.

### Optimization Phase
- [ ] **7. Clock Synchronization** — NTP sync on startup. Per-exchange offset calculation. Exchange timestamps only (never local clock). Re-sync every 60min.
- [ ] **10. Blockchain TX Handling** — Nonce management in Redis. Dynamic gas pricing. Confirmation polling. Stuck TX handling. RPC failover (Alchemy→Infura→QuickNode).

---

## CODING STANDARDS

### Python Standards
- **Python 3.12+** — use modern syntax
- **Async everywhere** — all I/O operations use `async/await`. No blocking calls on the event loop.
- **Type hints required** — every function signature typed. Use `Pydantic` for data models.
- **Single responsibility** — one function does one thing. Max 50 lines per function.
- **No bare except** — always catch specific exceptions. Every exception logged with context.
- **Docstrings required** — every public function has a Google-style docstring.
- **No magic numbers** — all parameters externalized to config.

### Async Patterns
```python
# CORRECT — non-blocking
async def get_price(symbol: str) -> float:
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            data = await response.json()
            return data["price"]

# WRONG — blocks the event loop
def get_price(symbol: str) -> float:
    response = requests.get(url)  # NEVER do this
    return response.json()["price"]
```

### Redis Key Naming Convention
```
Format: {domain}:{entity}:{identifier}

Examples:
  rate:binance:orders          — rate limit counter for Binance orders
  rate:polymarket:orders       — rate limit counter for Polymarket orders
  circuit_breaker:status       — OPEN or CLOSED
  circuit_breaker:velocity     — trade velocity counter
  circuit_breaker:loss:hourly  — hourly P&L accumulator
  order:{order_id}:state       — order state machine value
  order:{order_id}:data        — full order JSON
  exposure:total               — total open position exposure in USD
  signal:{signal_hash}         — duplicate signal prevention cache
  clock_offset:{exchange}      — clock drift offset in ms
  wallet:nonce                 — current wallet nonce (atomic increment)
  heartbeat:{feed_name}        — last message timestamp per WebSocket feed
  gas:daily_spend              — cumulative daily gas spend in USD
```

### Logging Schema
Every trade uses this exact JSON structure — no fields omitted:
```json
{
  "timestamp": "ISO-8601 with milliseconds",
  "event_type": "order_placed | order_filled | order_failed | signal_skipped | circuit_breaker_triggered | reconnection | rate_limit_hit",
  "session_id": "unique per bot startup",
  "market": { "id", "type", "resolution_time", "time_to_resolution_minutes" },
  "signal": { "detected_at", "signal_age_ms", "binance_price", "polymarket_prob", "true_prob", "edge_at_detection", "edge_at_submission", "edge_decay" },
  "order": { "side", "shares", "entry_price", "expected_price", "slippage", "position_size_usd", "kelly_fraction", "applied_fraction", "cap_reason" },
  "execution": { "execution_latency_ms", "gas_fee_usd", "gas_price_gwei", "tx_hash", "order_id", "rpc_used", "clock_offset_ms" },
  "safety": { "circuit_breaker_status", "rate_limit_headroom", "duplicate_check", "slippage_check", "resolution_risk_check" },
  "outcome": { "resolved_at", "resolution", "exit_price", "pnl_usd", "signal_was_correct" }
}
```

### Error Handling Pattern
```python
# CORRECT
try:
    result = await submit_order(order)
except InsufficientFundsError as e:
    logger.error("Order rejected: insufficient funds", extra={"order_id": order.id, "balance": e.balance})
    await alert_telegram(f"ORDER REJECTED: Insufficient funds for {order.id}")
    raise
except PolymarketAPIError as e:
    logger.error("Polymarket API error", extra={"order_id": order.id, "status": e.status, "body": e.body})
    if e.is_retryable:
        await retry_with_backoff(submit_order, order)
    else:
        await transition_order_state(order.id, OrderState.REJECTED)
        raise

# WRONG
try:
    result = await submit_order(order)
except Exception:  # NEVER — too broad, silent failure
    pass           # NEVER — swallows the error
```

---

## REPOSITORY STRUCTURE

```
/
├── CLAUDE.md                          ← THIS FILE — read first every session
├── .github/
│   ├── workflows/
│   │   ├── ci.yml                     ← Lint, type check, test on every PR
│   │   └── deploy.yml                 ← Deploy pipeline (staging → prod)
│   ├── PULL_REQUEST_TEMPLATE.md
│   └── ISSUE_TEMPLATE/
│       └── bug_report.md
├── dashboard/
│   └── index.html                     ← Live read-only dashboard (plain HTML + JS, no framework)
├── docs/
│   ├── ARCHITECTURE.md                ← System design, data flow, component diagram
│   ├── DECISIONS.md                   ← Architecture decision records (ADRs)
│   ├── BOT_SAFETY.md                  ← 12 concerns implementation details
│   ├── PROGRESS.md                    ← What is done, what is next
│   ├── PHASE_0_DESIGN.md              ← 10 intake questions answered
│   ├── PAPER_TRADING_ANALYSIS.md      ← First analysis report from live paper trading data
│   ├── ADR-008-btc-updown-strategy.md ← Strategy: target BTC Up/Down contracts
│   └── specs/                         ← Per-component design specs (written BEFORE code)
│       ├── circuit-breaker.md
│       ├── edge-validator.md
│       ├── order-state.md
│       ├── paper-trading.md
│       ├── position-sizer.md
│       ├── rate-limiter.md
│       ├── reconnection.md
│       └── rich-logging.md
├── src/
│   ├── __init__.py
│   ├── main.py                        ← Bot entry point (stub — paper trading via scripts/run_paper.py)
│   ├── config/
│   │   ├── __init__.py
│   │   └── settings.py                ← Pydantic settings from env vars
│   ├── core/
│   │   ├── __init__.py
│   │   ├── edge_validator.py          ← Observes Binance vs Polymarket price lag in real time
│   │   ├── paper_trading.py           ← Paper trading engine — wires all 6 safety systems
│   │   ├── signal_engine.py           ← Price → probability → edge calculation
│   │   ├── order_manager.py           ← Order creation, submission, state machine
│   │   ├── position_manager.py        ← Position sizing, exposure tracking
│   │   └── strategy.py                ← Trading strategy logic
│   ├── exchanges/
│   │   ├── __init__.py
│   │   ├── binance.py                 ← Binance WebSocket price feed
│   │   ├── market_discovery.py        ← Deterministic slug-based BTC Up/Down market discovery
│   │   ├── coinbase.py                ← Coinbase price feed (backup)
│   │   └── polymarket.py              ← Polymarket CLOB client wrapper
│   ├── safety/
│   │   ├── __init__.py
│   │   ├── circuit_breaker.py         ← All 4 breaker types (velocity/loss/accuracy/latency)
│   │   ├── rate_limiter.py            ← Per-exchange Redis rate limiting
│   │   ├── order_state.py             ← Full state machine CREATED→FILLED/FAILED
│   │   ├── position_sizer.py          ← Half-Kelly, 2% cap, 20% max exposure
│   │   ├── reconnection.py            ← Heartbeat monitor, exponential backoff, per-feed isolation
│   │   ├── slippage_checker.py        ← Order book depth + slippage calc (stub)
│   │   ├── signal_decay.py            ← Edge recalculation at submission (stub)
│   │   ├── resolution_risk.py         ← Time-to-resolution rules (stub)
│   │   └── gas_tracker.py             ← Gas fee tracking + budget enforcement (stub)
│   ├── blockchain/
│   │   ├── __init__.py
│   │   ├── transaction.py             ← TX submission, confirmation, nonce
│   │   ├── gas_oracle.py              ← Dynamic gas pricing
│   │   └── rpc_failover.py            ← Alchemy → Infura → QuickNode
│   ├── storage/
│   │   ├── __init__.py
│   │   ├── redis_client.py            ← Upstash Redis async wrapper
│   │   ├── supabase_client.py         ← Supabase async wrapper
│   │   └── trade_logger.py            ← Structured trade logging to Supabase (40+ field schema)
│   ├── alerts/
│   │   ├── __init__.py
│   │   └── telegram.py                ← Telegram notification system
│   └── utils/
│       ├── __init__.py
│       ├── clock_sync.py              ← NTP sync + exchange offset
│       └── metrics.py                 ← Prometheus metrics collectors
├── tests/
│   ├── __init__.py
│   ├── conftest.py                    ← Shared fixtures (fakeredis, mock exchanges)
│   ├── unit/
│   │   ├── __init__.py
│   │   ├── test_circuit_breaker.py
│   │   ├── test_rate_limiter.py
│   │   ├── test_position_sizer.py
│   │   ├── test_order_state.py
│   │   ├── test_reconnection.py
│   │   └── test_trade_logger.py
│   ├── integration/
│   │   ├── __init__.py
│   │   ├── test_redis_connection.py
│   │   ├── test_supabase_connection.py
│   │   └── test_telegram_alerts.py
│   └── simulation/
│       ├── __init__.py
│       └── test_failure_scenarios.py  ← All 12 concern failure simulations
├── scripts/
│   ├── setup_db.py                    ← Database migration / table creation
│   ├── run_paper.py                   ← Start bot in paper trading mode (main entrypoint)
│   ├── run_edge_validator.py          ← Run edge validator in observe-only mode
│   ├── run_analysis.py                ← Query Supabase for paper trading performance report
│   ├── deep_analysis.py               ← Extended analysis with signal quality breakdown
│   ├── reset_breaker.py               ← CLI tool to manually reset loss/accuracy circuit breakers
│   └── health_check.py                ← Verify all connections healthy
├── .env.example                       ← Template with all required env vars
├── .gitignore
├── docker-compose.yml                 ← Local dev: Redis + PostgreSQL + bot
├── Dockerfile
├── pyproject.toml                     ← Dependencies, linting config, project metadata
├── requirements.txt                   ← Pinned production dependencies
├── requirements-dev.txt               ← Dev/test dependencies
└── README.md
```

---

## SECURITY RULES — NEVER VIOLATE

1. **All secrets via `os.environ["KEY_NAME"]`** — never hardcoded, never in defaults
2. **Private key never logged** — not in debug logs, error messages, stack traces, or serialized objects
3. **`.env` never committed** — only `.env.example` with placeholder values
4. **No API keys in code files** — zero exceptions
5. **Wallet operations isolated** — sandboxed process, minimal permissions
6. **All inputs validated** — every external API response validated with Pydantic before use
7. **Dependencies version-pinned** — exact versions in requirements.txt
8. **No secrets in CLI arguments** — they appear in process listings

### GitHub Secrets Configured
```
DATABASE_URL                  ← Supabase PostgreSQL connection string
REDIS_URL                     ← Upstash Redis connection string
UPSTASH_REDIS_REST_URL        ← Upstash REST API URL
UPSTASH_REDIS_REST_TOKEN      ← Upstash REST API token
TELEGRAM_BOT_TOKEN            ← Telegram bot for alerts
BINANCE_API_KEY               ← placeholder (read-only key when ready)
POLYMARKET_API_KEY             ← placeholder (trading key when ready)
POLYMARKET_WALLET_PRIVATE_KEY  ← placeholder (wallet key when ready)
```

---

## CONFIGURATION — EXTERNALIZED PARAMETERS

All trading parameters are externalized. Never hardcoded. Defaults defined in `src/config/settings.py` via Pydantic `BaseSettings`.

```python
# Key settings groups and their defaults (see src/config/settings.py for full list):

# === Capital ===
starting_capital = 5000.0          # Paper: $5,000 / Live: $300
bot_mode = "paper"                  # "paper" or "live"
min_position_usd = 2.00             # Skip trades below $2 (gas protection)

# === Edge Detection ===
min_edge_threshold = 0.05           # 5% minimum edge to trade
max_signal_age_ms = 200             # Discard signals older than 200ms
max_slippage_pct = 0.005            # 0.5% max acceptable slippage

# === Position Sizer (PS_ prefix) ===
ps_max_per_trade_pct = 0.02         # 2% of capital per trade
ps_max_exposure_pct = 0.20          # 20% of capital max total exposure
ps_daily_loss_limit_pct = 0.03      # 3% daily loss → stop trading
ps_use_half_kelly = True
ps_high_confidence_edge = 0.15      # 15%+ edge → full size
ps_medium_confidence_edge = 0.10    # 10–15% edge → half size
ps_low_confidence_edge = 0.05       # 5–10% edge → quarter size

# === Circuit Breaker (CB_ prefix) ===
cb_velocity_per_minute = 10
cb_velocity_per_hour = 50
cb_loss_hourly_pct = 0.10           # Paper: loosened to 10% (live will be 2%)
cb_loss_daily_pct = 0.15            # Paper: loosened to 15% (live will be 5%)
cb_loss_total_pct = 0.25            # Paper: loosened to 25%
cb_accuracy_threshold = 0.30        # Win rate < 30% in last 20 trades
cb_latency_ms = 500.0               # Latency trigger (3 consecutive)

# === Rate Limiting (RL_ prefix) ===
rl_binance_market_data_limit = 1200  # per minute
rl_binance_orders_limit = 10         # per second
rl_polymarket_orders_limit = 10      # per second
rl_polymarket_market_data_limit = 20 # per second
rl_max_wait_seconds = 2.0
rl_max_429_retries = 5
rl_hourly_hit_alert_threshold = 10

# === Reconnection (RC_ prefix) ===
rc_heartbeat_check_interval_s = 10.0  # Check all feeds every 10s (optimized from 1s)
rc_default_heartbeat_timeout_s = 5.0  # Per-feed silence timeout
rc_max_reconnect_attempts = 10
rc_max_backoff_s = 60.0

# === Paper Trading (PT_ prefix) ===
pt_enabled = True
pt_taker_fee = 0.072                  # Polymarket taker fee (7.2%)
pt_signal_check_interval_s = 0.1
pt_max_concurrent_positions = 10

# === Order State (OS_ prefix) ===
os_confirmation_timeout_s = 30.0
os_max_retries = 2
os_order_ttl_s = 86400               # 24h TTL for order data in Redis
os_signal_dedup_ttl_seconds = 60
```

---

## GIT WORKFLOW

- **main** — production, always deployable, protected (requires PR + CI pass)
- **develop** — integration branch
- **feature/{name}** — new features
- **fix/{name}** — bug fixes
- **experiment/{name}** — strategy experiments

### Commit rules
- Atomic commits — one logical change per commit
- Descriptive messages: `feat: add circuit breaker velocity check` not `update code`
- Never commit directly to main
- Always commit and push before switching between Claude Code environments

### PR checklist (enforced by CI)
1. Secret scanning (no leaked credentials)
2. Linting (ruff)
3. Type checking (mypy)
4. Unit tests pass
5. Integration tests pass
6. Docker build succeeds

---

## DEVELOPMENT WORKFLOW

### Spec-first development
1. Design in chat → agree on approach
2. Write component spec in `docs/specs/{component-name}.md` — inputs, outputs, edge cases, test scenarios
3. Write spec in `docs/` (ARCHITECTURE.md, DECISIONS.md, etc.)
4. Claude Code implements against the spec
5. Tests validate against the spec
6. PR review confirms alignment

### Diagrams — Mermaid only
All architecture diagrams, flowcharts, state machines, and data flow diagrams use **Mermaid syntax** embedded directly in markdown files. Reasons:
- $0 cost — no external tools
- GitHub renders them natively
- Claude Code can read and update them
- Version-controlled alongside the docs they describe
- No stale image files

```mermaid
%% Example — this is how diagrams look in our docs
graph LR
    A[Binance WS] --> B[Signal Engine]
    B --> C{Edge > threshold?}
    C -->|Yes| D[Safety Checks]
    C -->|No| E[Skip + Log]
    D --> F[Order Submission]
```

### Session management (context rot defense)
- **One session = one feature or component** — then commit and start fresh
- **Always re-read CLAUDE.md** at session start
- **Check docs/ mid-session** if unsure about a design decision
- **Code review before every commit** — catches drift

---

## WHAT TO BUILD NEXT

### Phase 3 — Live Trading Prerequisites
All four must be complete before real money is at risk. Build order (each: spec → implement → test):

1. **Slippage Checks** (`src/safety/slippage_checker.py` stub exists) — order book depth before every order, max 0.5% slippage, market blacklisting
2. **Signal Decay Validation** (`src/safety/signal_decay.py` stub exists) — recalculate edge at submission, max signal age 200ms, decay logging
3. **Resolution Risk** (`src/safety/resolution_risk.py` stub exists) — <5min never trade, 5-15min 25% size, force exit at 5min remaining
4. **Gas Fee Optimization** (`src/safety/gas_tracker.py` stub exists) — per-TX tracking, include in edge calc, never trade if gas > 10% of profit

### Phase 4 — Core Trading Bot (Live)
- Wire live order submission via py-clob-client
- Blockchain TX handling (Concern 10)
- Clock synchronization (Concern 7)
- Go/no-go decision based on paper trading performance

---

## RULES CLAUDE CODE MUST NEVER BREAK

1. Never put an LLM call on the critical trading path
2. Never hardcode a secret — always `os.environ["KEY"]`
3. Never use synchronous I/O in async code
4. Never swallow exceptions silently (`except: pass`)
5. Never skip type hints on function signatures
6. Never commit to main directly
7. Never deploy without all paper trading safety concerns passing
8. Never use local clock for edge calculations — exchange timestamps only
9. Never exceed 50 lines per function without justification
10. Never trade without circuit breaker in CLOSED state
11. Never reuse a blockchain nonce
12. Never log the wallet private key under any circumstance
