# CLAUDE.md — Polymarket Latency Arbitrage Bot
### Context file for Claude Code. Read this FIRST in every session.

---

## WHAT THIS PROJECT IS

A **Polymarket latency arbitrage bot** that detects and trades price lag between Polymarket prediction markets and reference crypto exchanges (Binance, Coinbase). When Polymarket probabilities lag behind real-time crypto price movements, the bot trades the mispricing automatically.

**One-sentence summary:** Detect crypto price moves on Binance → calculate true probability → compare to Polymarket price → trade the difference before the market catches up.

**Current phase:** Repository scaffold and foundation build. Infrastructure is complete. No trading code exists yet.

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
| Dashboard (later) | Next.js + React | Built after bot is live and profitable |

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

### Not yet built
- Repository file structure (scaffolding next)
- CI/CD pipeline
- Docker configuration
- Any application code

---

## THE 12 CRITICAL BOT CONCERNS

Every single one must be addressed before live trading. Implementation status tracked here.

### Paper Trading Prerequisites (ALL required before paper trading)
- [ ] **6. Circuit Breaker** — Velocity, loss, accuracy, latency breakers. State in Redis. Any breaker can halt trading. Manual reset for loss/accuracy breakers.
- [ ] **5. Position Sizing** — Hard max 2% per trade. Half-Kelly. Max 20% total exposure. Daily loss limit -3%. Exposure tracked in Redis.
- [ ] **4. Reconnection Logic** — Heartbeat monitor (5s timeout). Exponential backoff (1s→16s). Separate handlers per feed. State re-sync on reconnect.
- [ ] **8. Order State Management** — Full state machine: CREATED→SUBMITTED→PENDING→CONFIRMED→FILLED/FAILED. Redis primary store. Duplicate prevention. Startup reconciliation.
- [ ] **12. Rich Logging** — Full trade schema (see Logging section). Every signal, skip, trade, error logged with complete context. Weekly analysis queries.
- [ ] **2. Rate Limiting** — Redis atomic counters with TTL. Per-exchange limits (Binance: 1200/min prices, 10/s orders; Polymarket: 10/s orders). Exponential backoff on 429s.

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
├── docs/
│   ├── ARCHITECTURE.md                ← System design, data flow, component diagram
│   ├── DECISIONS.md                   ← Architecture decision records (ADRs)
│   ├── BOT_SAFETY.md                  ← 12 concerns implementation details
│   ├── PROGRESS.md                    ← What is done, what is next
│   └── specs/                         ← Per-component design specs (written BEFORE code)
│       └── README.md                  ← Spec template and index
├── src/
│   ├── __init__.py
│   ├── main.py                        ← Bot entry point
│   ├── config/
│   │   ├── __init__.py
│   │   └── settings.py                ← Pydantic settings from env vars
│   ├── core/
│   │   ├── __init__.py
│   │   ├── signal_engine.py           ← Price → probability → edge calculation
│   │   ├── order_manager.py           ← Order creation, submission, state machine
│   │   ├── position_manager.py        ← Position sizing, exposure tracking
│   │   └── strategy.py                ← Trading strategy logic
│   ├── exchanges/
│   │   ├── __init__.py
│   │   ├── binance.py                 ← Binance WebSocket price feed
│   │   ├── coinbase.py                ← Coinbase price feed (backup)
│   │   └── polymarket.py              ← Polymarket CLOB client wrapper
│   ├── safety/
│   │   ├── __init__.py
│   │   ├── circuit_breaker.py         ← All 4 breaker types
│   │   ├── rate_limiter.py            ← Per-exchange Redis rate limiting
│   │   ├── slippage_checker.py        ← Order book depth + slippage calc
│   │   ├── signal_decay.py            ← Edge recalculation at submission
│   │   ├── resolution_risk.py         ← Time-to-resolution rules
│   │   ├── gas_tracker.py             ← Gas fee tracking + budget enforcement
│   │   ├── reconnection.py            ← WebSocket reconnection with backoff
│   │   └── duplicate_prevention.py    ← Redis signal cache dedup
│   ├── blockchain/
│   │   ├── __init__.py
│   │   ├── transaction.py             ← TX submission, confirmation, nonce
│   │   ├── gas_oracle.py              ← Dynamic gas pricing
│   │   └── rpc_failover.py            ← Alchemy → Infura → QuickNode
│   ├── storage/
│   │   ├── __init__.py
│   │   ├── redis_client.py            ← Upstash Redis async wrapper
│   │   ├── supabase_client.py         ← Supabase async wrapper
│   │   └── trade_logger.py            ← Structured trade logging to Supabase
│   ├── alerts/
│   │   ├── __init__.py
│   │   └── telegram.py                ← Telegram notification system
│   └── utils/
│       ├── __init__.py
│       ├── clock_sync.py              ← NTP sync + exchange offset
│       └── metrics.py                 ← Prometheus metrics collectors
├── tests/
│   ├── __init__.py
│   ├── conftest.py                    ← Shared fixtures (mock Redis, mock exchanges)
│   ├── unit/
│   │   ├── __init__.py
│   │   ├── test_signal_engine.py
│   │   ├── test_circuit_breaker.py
│   │   ├── test_rate_limiter.py
│   │   ├── test_position_manager.py
│   │   ├── test_order_manager.py
│   │   └── test_slippage_checker.py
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
│   ├── run_paper.py                   ← Start bot in paper trading mode
│   └── health_check.py               ← Verify all connections healthy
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
# Key parameters and their defaults:
# === Capital (mode-dependent) ===
STARTING_CAPITAL = 5000            # Paper trading: $5,000 (for meaningful statistics)
# STARTING_CAPITAL = 300           # Live trading: $300 (when ready)
BOT_MODE = "paper"                 # "paper" or "live"

# === Edge Detection ===
MIN_EDGE_THRESHOLD = 0.05          # 5% minimum edge to trade
MAX_SIGNAL_AGE_MS = 200            # Discard signals older than 200ms
MAX_SLIPPAGE_PCT = 0.005           # 0.5% max acceptable slippage

# === Position Sizing ===
MAX_POSITION_PCT = 0.02            # 2% of capital per trade ($100 paper / $6 live)
MAX_TOTAL_EXPOSURE_PCT = 0.20      # 20% total capital in open positions
DAILY_LOSS_LIMIT_PCT = 0.03        # -3% daily loss → stop trading
MIN_POSITION_USD = 2.00            # Skip trades below $2 (gas cost protection)

# === Circuit Breakers ===
CIRCUIT_BREAKER_VELOCITY = 10      # Max trades per minute
CIRCUIT_BREAKER_LOSS_HOURLY = 0.02 # -2% hourly loss trigger
CIRCUIT_BREAKER_LOSS_DAILY = 0.05  # -5% daily loss trigger
CIRCUIT_BREAKER_ACCURACY = 0.30    # Win rate below 30% in last 20 trades
CIRCUIT_BREAKER_LATENCY_MS = 500   # Latency trigger (3 consecutive)

# === Network ===
HEARTBEAT_TIMEOUT_S = 5            # WebSocket heartbeat timeout
RECONNECT_MAX_ATTEMPTS = 10        # Max reconnection attempts
GAS_PROFIT_MAX_PCT = 0.10          # Gas must be < 10% of expected profit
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

The build sequence from current state:

1. ✅ CLAUDE.md (this file)
2. Scaffold full repo structure (all folders and placeholder files)
3. Generate docs/ content (ARCHITECTURE.md, DECISIONS.md, BOT_SAFETY.md, PROGRESS.md)
4. docker-compose.yml + .env.example + Dockerfile
5. pyproject.toml + requirements.txt + requirements-dev.txt
6. GitHub Actions CI pipeline (.github/workflows/ci.yml)
7. Phase 0 formal design (10 intake questions documented)
8. Phase 2 foundation build — starting with the 6 paper trading safety concerns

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
