# Architecture — Polymarket Latency Arbitrage Bot
### Complete System Design Document

---

## Table of Contents
1. System Overview
2. Three-Layer Architecture
3. Critical Path — Execution Pipeline
4. Component Architecture
5. Data Contracts Between Components
6. Database Schemas
7. Redis State Design
8. WebSocket Feed Architecture
9. Safety Gate Pipeline
10. Deployment Architecture
11. Monitoring & Alerting Architecture
12. Failure Modes & Recovery
13. Scaling Considerations
14. Technology Choices

---

## 1. System Overview

### The Opportunity
Polymarket prediction markets price crypto contracts (e.g., "BTC above $87K at 3pm") using order book trading. When BTC moves on Binance, there is a 50–500ms window before Polymarket contract probabilities adjust. This bot detects and trades that mispricing.

### The Pipeline — One Sentence
Binance price update → calculate true probability → compare to Polymarket price → if edge exists and all safety checks pass → submit order → track and log.

### End-to-End Latency Budget

```
┌──────────────────────────────────────────────────────────┐
│            TOTAL BUDGET: < 100ms signal-to-order         │
├──────────────────────────────────────────────────────────┤
│ Binance WS message received         │   0ms (baseline)   │
│ Parse + extract price                │   1ms              │
│ Calculate true probability           │   1ms              │
│ Fetch Polymarket current price       │   5-15ms           │
│ Calculate edge                       │   < 1ms            │
│ Safety gate (all checks)             │   5-10ms           │
│   ├─ Redis: circuit breaker check    │   < 1ms            │
│   ├─ Redis: rate limit check         │   < 1ms            │
│   ├─ Redis: duplicate check          │   < 1ms            │
│   ├─ Redis: exposure check           │   < 1ms            │
│   ├─ Slippage calculation            │   1-2ms            │
│   ├─ Signal decay recalculation      │   < 1ms            │
│   └─ Resolution risk check           │   < 1ms            │
│ Position sizing calculation          │   < 1ms            │
│ Order submission to Polymarket       │   30-50ms          │
│ Redis state updates                  │   1-2ms            │
│ Async log to Supabase (non-blocking) │   fire-and-forget  │
├──────────────────────────────────────────────────────────┤
│ TOTAL                                │   ~50-80ms         │
└──────────────────────────────────────────────────────────┘
```

**Key insight:** Order submission to Polymarket is the biggest chunk (~50%). We cannot reduce this — it's network latency to their API. Everything we control must be optimized to leave maximum room for this step.

---

## 2. Three-Layer Architecture

```mermaid
graph TB
    subgraph "Layer 1 — Critical Trading Path"
        direction TB
        A[Binance WebSocket Feed] --> B[Price Parser]
        B --> C[Signal Engine]
        PM_FEED[Polymarket Price Feed] --> C
        C --> D[Edge Calculator]
        D --> E{Edge > Threshold?}
        E -->|No| F[Log Skip]
        E -->|Yes| G[Safety Gate]
        G -->|Fail| H[Log Safety Rejection]
        G -->|Pass| I[Position Sizer]
        I --> J[Order Manager]
        J --> K[Polymarket CLOB API]
        K --> L[Order State Tracker]
        L --> M[Trade Logger]
    end

    subgraph "Layer 2 — Learning Agent"
        direction TB
        N[(Supabase: Trade Logs)] --> O[Performance Analyzer]
        O --> P[Parameter Optimizer]
        P --> Q[Recommendation Report]
        Q --> R[Human Review]
    end

    subgraph "Layer 3 — Research Agent"
        direction TB
        S[Market Metadata API] --> T[Opportunity Scanner]
        T --> U[Market Ranking]
        U --> R
    end

    M -->|Async write| N
    F -->|Async write| N
    H -->|Async write| N

    style A fill:#e1f5fe
    style K fill:#fff3e0
    style G fill:#fce4ec
```

### Layer 1: Core Trading Bot
- **Runtime:** Single Python asyncio event loop
- **Concurrency model:** Cooperative async — no threads, no multiprocessing on the hot path
- **LLM usage:** ZERO — pure deterministic math
- **Target latency:** < 100ms end-to-end
- **Failure mode:** If any component fails, the trade is skipped (never partially executed)

### Layer 2: Learning & Analysis Agent
- **Runtime:** Separate process, runs on schedule (nightly or on-demand)
- **LLM usage:** Yes — Claude or GPT-4 for pattern analysis
- **Input:** Supabase trade logs from last N days
- **Output:** JSON report with parameter adjustment recommendations
- **Interaction:** Human reviews recommendations before applying

### Layer 3: Market Research Agent
- **Runtime:** Separate process, runs periodically
- **LLM usage:** Yes — for news analysis and market assessment
- **Input:** Polymarket API market metadata, news feeds
- **Output:** Ranked list of markets worth monitoring
- **Interaction:** Human selects which markets to add to active monitoring

---

## 3. Critical Path — Execution Pipeline

This is the exact sequence of operations from price update to order submission. Every step on this path must be non-blocking and sub-millisecond where possible.

```mermaid
sequenceDiagram
    participant BIN as Binance WS
    participant PP as Price Parser
    participant SE as Signal Engine
    participant PM as Polymarket Feed
    participant EC as Edge Calculator
    participant SG as Safety Gate
    participant RED as Redis
    participant PS as Position Sizer
    participant OM as Order Manager
    participant CLOB as Polymarket CLOB
    participant TL as Trade Logger
    participant DB as Supabase

    Note over BIN,DB: LATENCY BUDGET: < 100ms total

    BIN->>PP: Raw WS message (BTC: $89,240)
    Note right of PP: ~1ms
    PP->>SE: Parsed price + exchange timestamp
    
    SE->>SE: Calculate true probability
    Note right of SE: P(BTC > $87K at 3pm) = 0.67
    SE->>PM: Request current contract price
    PM-->>SE: Current prob = 0.45
    Note right of SE: ~5-15ms for Polymarket response
    
    SE->>EC: {true_prob: 0.67, market_prob: 0.45}
    EC->>EC: edge = 0.67 - 0.45 = 0.22
    Note right of EC: Record edge_at_detection + timestamp
    
    EC->>SG: Signal with edge = 0.22
    
    par Safety checks (parallel Redis calls)
        SG->>RED: GET circuit_breaker:status
        RED-->>SG: CLOSED
        SG->>RED: INCR rate:polymarket:orders
        RED-->>SG: 3 (under limit)
        SG->>RED: GET signal:{hash}
        RED-->>SG: null (not duplicate)
        SG->>RED: GET exposure:total
        RED-->>SG: $1,200 (under limit)
    end
    Note right of SG: ~5-10ms for all checks
    
    SG->>EC: Recalculate edge NOW (signal decay check)
    EC->>EC: edge_at_submission = 0.19 (still > 0.05)
    
    SG->>PS: Signal approved, calculate size
    PS->>PS: Kelly = 22%/2 = 11%, hard cap = 2%
    PS->>PS: Applied: 2% × $10,000 = $200
    
    PS->>OM: Order: BUY YES, $200, limit 0.46
    OM->>RED: SET order:{id}:state = CREATED
    OM->>CLOB: Submit order
    Note right of CLOB: ~30-50ms (network)
    CLOB-->>OM: Accepted, order_id = xyz789
    OM->>RED: SET order:{id}:state = SUBMITTED
    
    OM-->>TL: Full trade record (async, non-blocking)
    TL-->>DB: INSERT trade log (fire-and-forget)
```

### Critical Path Rules
1. **No blocking I/O** — every external call is `await`-ed
2. **No LLM calls** — pure math and Redis lookups
3. **No database writes on the critical path** — Supabase logging is fire-and-forget async
4. **Redis calls pipelined where possible** — batch multiple checks in one round-trip
5. **Fail-safe default** — if any safety check can't be reached, skip the trade (don't trade blind)

---

## 4. Component Architecture

### Component Dependency Map

```mermaid
graph TD
    MAIN[main.py<br/>Entry Point] --> CONFIG[config/settings.py<br/>Pydantic Settings]
    MAIN --> REDIS_C[storage/redis_client.py]
    MAIN --> SUPA_C[storage/supabase_client.py]
    MAIN --> TELE[alerts/telegram.py]
    MAIN --> BIN_FEED[exchanges/binance.py]
    MAIN --> PM_FEED[exchanges/polymarket.py]

    BIN_FEED --> SE[core/signal_engine.py]
    PM_FEED --> SE
    SE --> STRAT[core/strategy.py]

    STRAT --> CB[safety/circuit_breaker.py]
    STRAT --> RL[safety/rate_limiter.py]
    STRAT --> DUP[safety/duplicate_prevention.py]
    STRAT --> SLIP[safety/slippage_checker.py]
    STRAT --> SD[safety/signal_decay.py]
    STRAT --> RR[safety/resolution_risk.py]
    STRAT --> GAS[safety/gas_tracker.py]

    STRAT --> PM[core/position_manager.py]
    STRAT --> OM[core/order_manager.py]

    OM --> PM_FEED
    OM --> BLOCK[blockchain/transaction.py]
    BLOCK --> GAS_O[blockchain/gas_oracle.py]
    BLOCK --> RPC[blockchain/rpc_failover.py]

    OM --> TL[storage/trade_logger.py]

    CB --> REDIS_C
    RL --> REDIS_C
    DUP --> REDIS_C
    PM --> REDIS_C
    OM --> REDIS_C
    TL --> SUPA_C

    BIN_FEED --> RECON[safety/reconnection.py]
    PM_FEED --> RECON
    RECON --> REDIS_C

    SE --> CLOCK[utils/clock_sync.py]
    CLOCK --> REDIS_C

    CB --> TELE
    RECON --> TELE
    OM --> TELE

    style SE fill:#e8f5e9
    style STRAT fill:#e8f5e9
    style OM fill:#e8f5e9
    style CB fill:#fce4ec
    style RL fill:#fce4ec
    style REDIS_C fill:#e1f5fe
    style SUPA_C fill:#e1f5fe
```

### Component Responsibilities

| Component | Responsibility | Reads From | Writes To |
|---|---|---|---|
| **main.py** | Startup, connection init, event loop | Config | — |
| **settings.py** | Load + validate all env vars | Environment | — |
| **binance.py** | Real-time BTC price via WebSocket | Binance API | Signal Engine |
| **polymarket.py** | Current contract prices + order submission | Polymarket API | Signal Engine, Order Manager |
| **signal_engine.py** | Price → probability → edge detection | Exchange feeds | Strategy |
| **strategy.py** | Orchestrates safety checks + trade decision | Signal Engine | Order Manager |
| **circuit_breaker.py** | 4 independent kill switches | Redis | Redis, Telegram |
| **rate_limiter.py** | Per-exchange request throttling | Redis | Redis |
| **duplicate_prevention.py** | Signal dedup via hash cache | Redis | Redis |
| **slippage_checker.py** | Order book depth + blended price calc | Polymarket API | Strategy |
| **signal_decay.py** | Edge recalculation at submission time | Signal Engine | Strategy |
| **resolution_risk.py** | Time-to-expiry position sizing rules | Polymarket API | Strategy |
| **gas_tracker.py** | TX cost tracking + budget enforcement | Blockchain | Redis, Strategy |
| **position_manager.py** | Kelly sizing + exposure limits | Redis | Strategy |
| **order_manager.py** | Order lifecycle: create → submit → track | Redis, Polymarket | Redis, Supabase |
| **trade_logger.py** | Structured JSON logging (full schema) | Order Manager | Supabase |
| **reconnection.py** | Heartbeat + exponential backoff reconnect | Redis | Redis, Telegram |
| **redis_client.py** | Async Redis wrapper (typed methods) | Upstash Redis | — |
| **supabase_client.py** | Async Supabase wrapper (typed methods) | Supabase | — |
| **telegram.py** | Non-blocking alert delivery | — | Telegram API |
| **transaction.py** | Blockchain TX submit + confirm + nonce | Redis, Polygon RPC | Redis |
| **gas_oracle.py** | Dynamic gas price from network | Polygon RPC | Transaction |
| **rpc_failover.py** | Auto-switch RPC on failure | Multiple RPCs | Telegram |
| **clock_sync.py** | NTP + per-exchange offset tracking | NTP, Exchange APIs | Redis |

---

## 5. Data Contracts Between Components

These are the exact data structures passed between components. Defined as Pydantic models.

### PriceUpdate (Binance → Signal Engine)
```python
class PriceUpdate(BaseModel):
    symbol: str                    # "BTCUSDT"
    price: Decimal                 # 89240.00
    exchange_timestamp_ms: int     # Exchange server time (not local clock)
    received_at_ms: int            # Local receipt time (for latency measurement)
    exchange: str                  # "binance"
```

### Signal (Signal Engine → Strategy)
```python
class Signal(BaseModel):
    signal_id: str                 # Unique hash for dedup
    detected_at_ms: int            # Microsecond precision
    market_id: str                 # "btc-above-87k-3pm"
    market_type: str               # "crypto_price"
    resolution_time: datetime      # When market resolves
    binance_price: Decimal         # 89240.00
    polymarket_prob: Decimal        # 0.45 (current market price)
    true_prob: Decimal              # 0.67 (our calculated probability)
    edge: Decimal                   # 0.22
    side: str                      # "YES" or "NO"
    confidence: float              # 0.0 to 1.0
```

### SafetyCheckResult (Safety Gate → Strategy)
```python
class SafetyCheckResult(BaseModel):
    passed: bool
    circuit_breaker_status: str     # "CLOSED" or "OPEN"
    rate_limit_headroom: int        # Remaining requests in window
    duplicate_check: str            # "PASSED" or "BLOCKED"
    exposure_check: str             # "PASSED" or "OVER_LIMIT"
    slippage_check: str             # "PASSED" or "EXCEEDED"
    resolution_risk_check: str      # "PASSED" or "TOO_CLOSE"
    signal_decay_check: str         # "PASSED" or "DECAYED"
    edge_at_submission: Decimal     # Recalculated edge
    rejection_reason: str | None    # Why it failed (if it failed)
```

### OrderRequest (Strategy → Order Manager)
```python
class OrderRequest(BaseModel):
    signal: Signal
    safety_result: SafetyCheckResult
    side: str                      # "YES" or "NO"
    shares: int
    limit_price: Decimal
    position_size_usd: Decimal
    kelly_fraction: float
    applied_fraction: float
    cap_reason: str                # "hard_max" | "kelly" | "confidence_scaled"
```

### OrderState (Order Manager ↔ Redis)
```python
class OrderState(str, Enum):
    CREATED = "CREATED"
    SUBMITTED = "SUBMITTED"
    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    PARTIAL = "PARTIAL"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    FAILED = "FAILED"
```

### TradeRecord (Order Manager → Trade Logger → Supabase)
```python
class TradeRecord(BaseModel):
    """The complete 40+ field trade log. See CLAUDE.md for full JSON schema."""
    timestamp: datetime
    event_type: str
    session_id: str
    market: MarketInfo
    signal: SignalInfo
    order: OrderInfo
    execution: ExecutionInfo
    safety: SafetyInfo
    outcome: OutcomeInfo | None     # Filled when market resolves
```

### AlertMessage (Any Component → Telegram)
```python
class AlertMessage(BaseModel):
    severity: str                  # "INFO" | "WARNING" | "CRITICAL"
    source: str                    # "circuit_breaker" | "reconnection" | "order_manager"
    title: str                     # "VELOCITY BREAKER TRIGGERED"
    body: str                      # Details
    timestamp: datetime
```

---

## 6. Database Schemas (Supabase / PostgreSQL)

### trades table (TimescaleDB hypertable)
```sql
CREATE TABLE trades (
    id              BIGSERIAL,
    timestamp       TIMESTAMPTZ     NOT NULL,
    event_type      TEXT            NOT NULL,
    session_id      TEXT            NOT NULL,

    -- Market
    market_id       TEXT            NOT NULL,
    market_type     TEXT            NOT NULL,
    resolution_time TIMESTAMPTZ,
    time_to_resolution_minutes NUMERIC(10,2),

    -- Signal
    signal_detected_at  TIMESTAMPTZ NOT NULL,
    signal_age_ms       INTEGER     NOT NULL,
    binance_price       NUMERIC(20,8) NOT NULL,
    polymarket_prob     NUMERIC(10,8) NOT NULL,
    true_prob           NUMERIC(10,8) NOT NULL,
    edge_at_detection   NUMERIC(10,8) NOT NULL,
    edge_at_submission  NUMERIC(10,8),
    edge_decay          NUMERIC(10,8),

    -- Order
    side                TEXT,
    shares              INTEGER,
    entry_price         NUMERIC(10,8),
    expected_price      NUMERIC(10,8),
    slippage            NUMERIC(10,8),
    position_size_usd   NUMERIC(20,8),
    kelly_fraction      NUMERIC(10,8),
    applied_fraction    NUMERIC(10,8),
    cap_reason          TEXT,

    -- Execution
    execution_latency_ms INTEGER,
    gas_fee_usd         NUMERIC(20,8),
    gas_price_gwei      NUMERIC(20,8),
    tx_hash             TEXT,
    order_id            TEXT        UNIQUE,
    rpc_used            TEXT,
    clock_offset_ms     INTEGER,

    -- Safety snapshot
    circuit_breaker_status TEXT,
    rate_limit_headroom    INTEGER,
    duplicate_check        TEXT,
    slippage_check         TEXT,
    resolution_risk_check  TEXT,

    -- Outcome (updated when market resolves)
    resolved_at         TIMESTAMPTZ,
    resolution          TEXT,
    exit_price          NUMERIC(10,8),
    pnl_usd             NUMERIC(20,8),
    signal_was_correct   BOOLEAN,

    PRIMARY KEY (id, timestamp)
);

-- Convert to TimescaleDB hypertable for time-series performance
SELECT create_hypertable('trades', 'timestamp');

-- Indexes for common queries
CREATE INDEX idx_trades_market ON trades (market_id, timestamp DESC);
CREATE INDEX idx_trades_session ON trades (session_id);
CREATE INDEX idx_trades_order ON trades (order_id);
CREATE INDEX idx_trades_event ON trades (event_type, timestamp DESC);
CREATE INDEX idx_trades_outcome ON trades (signal_was_correct, timestamp DESC)
    WHERE signal_was_correct IS NOT NULL;
```

### signals_skipped table
```sql
CREATE TABLE signals_skipped (
    id              BIGSERIAL,
    timestamp       TIMESTAMPTZ     NOT NULL,
    session_id      TEXT            NOT NULL,
    market_id       TEXT            NOT NULL,
    binance_price   NUMERIC(20,8)  NOT NULL,
    polymarket_prob NUMERIC(10,8)  NOT NULL,
    true_prob       NUMERIC(10,8)  NOT NULL,
    edge            NUMERIC(10,8)  NOT NULL,
    skip_reason     TEXT            NOT NULL,
    -- e.g., "edge_below_threshold", "circuit_breaker_open",
    --       "rate_limit_exceeded", "signal_decayed", "duplicate",
    --       "resolution_too_close", "slippage_exceeded", "exposure_limit"
    details         JSONB,

    PRIMARY KEY (id, timestamp)
);

SELECT create_hypertable('signals_skipped', 'timestamp');
CREATE INDEX idx_skipped_reason ON signals_skipped (skip_reason, timestamp DESC);
```

### circuit_breaker_events table
```sql
CREATE TABLE circuit_breaker_events (
    id              BIGSERIAL PRIMARY KEY,
    timestamp       TIMESTAMPTZ     NOT NULL,
    breaker_type    TEXT            NOT NULL,
    -- "velocity", "loss", "accuracy", "latency"
    trigger_value   NUMERIC(20,8)  NOT NULL,
    threshold       NUMERIC(20,8)  NOT NULL,
    action          TEXT            NOT NULL,
    -- "opened", "closed", "manual_reset"
    state_snapshot  JSONB           NOT NULL,
    session_id      TEXT            NOT NULL
);

CREATE INDEX idx_cb_events ON circuit_breaker_events (breaker_type, timestamp DESC);
```

### parameter_changes table
```sql
CREATE TABLE parameter_changes (
    id              BIGSERIAL PRIMARY KEY,
    timestamp       TIMESTAMPTZ     NOT NULL,
    parameter_name  TEXT            NOT NULL,
    old_value       TEXT            NOT NULL,
    new_value       TEXT            NOT NULL,
    reason          TEXT            NOT NULL,
    changed_by      TEXT            NOT NULL,
    -- "human", "learning_agent_recommendation"
    source_data     JSONB
    -- Reference to the analysis that prompted the change
);
```

### analysis_results table
```sql
CREATE TABLE analysis_results (
    id              BIGSERIAL PRIMARY KEY,
    timestamp       TIMESTAMPTZ     NOT NULL,
    analysis_type   TEXT            NOT NULL,
    -- "nightly_performance", "weekly_review", "parameter_optimization"
    period_start    TIMESTAMPTZ     NOT NULL,
    period_end      TIMESTAMPTZ     NOT NULL,
    metrics         JSONB           NOT NULL,
    recommendations JSONB,
    applied         BOOLEAN         DEFAULT FALSE
);
```

---

## 7. Redis State Design

### Key Map — Everything Redis Stores

```mermaid
graph LR
    subgraph "Circuit Breaker State"
        CB1["circuit_breaker:status<br/>= CLOSED | OPEN"]
        CB2["circuit_breaker:velocity:minute<br/>TTL: 60s"]
        CB3["circuit_breaker:velocity:hour<br/>TTL: 3600s"]
        CB4["circuit_breaker:loss:hourly<br/>TTL: 3600s"]
        CB5["circuit_breaker:loss:daily<br/>TTL: 86400s"]
        CB6["circuit_breaker:accuracy:results<br/>List of last 20 win/loss"]
        CB7["circuit_breaker:latency:consecutive<br/>Counter, reset on good latency"]
        CB8["circuit_breaker:opened_at<br/>Timestamp of last open"]
        CB9["circuit_breaker:opened_by<br/>Which breaker triggered"]
    end

    subgraph "Rate Limiting"
        RL1["rate:binance:prices<br/>Counter, TTL: 60s"]
        RL2["rate:binance:orders<br/>Counter, TTL: 1s"]
        RL3["rate:polymarket:orders<br/>Counter, TTL: 1s"]
    end

    subgraph "Order State"
        OS1["order:{id}:state<br/>= CREATED | SUBMITTED | ..."]
        OS2["order:{id}:data<br/>Full order JSON"]
        OS3["order:active_ids<br/>Set of non-terminal order IDs"]
    end

    subgraph "Position & Exposure"
        PE1["exposure:total<br/>Current USD in open positions"]
        PE2["exposure:by_market:{id}<br/>Exposure per market"]
        PE3["pnl:daily<br/>Running daily P&L, TTL: 86400s"]
        PE4["capital:current<br/>Current available capital"]
    end

    subgraph "Signal Cache"
        SC1["signal:{hash}<br/>TTL: 5s — dedup window"]
    end

    subgraph "Heartbeat & Connection"
        HB1["heartbeat:binance<br/>Last message epoch ms"]
        HB2["heartbeat:polymarket<br/>Last message epoch ms"]
    end

    subgraph "Blockchain"
        BC1["wallet:nonce<br/>Atomic counter"]
        BC2["tx:{hash}:status<br/>pending | confirmed | failed"]
        BC3["gas:daily_spend<br/>TTL: 86400s"]
    end

    subgraph "Clock"
        CL1["clock_offset:binance<br/>Offset in ms"]
        CL2["clock_offset:polymarket<br/>Offset in ms"]
        CL3["clock:last_sync<br/>Timestamp"]
    end
```

### Redis Memory Estimation
| Category | Keys | ~Size per key | Total |
|---|---|---|---|
| Circuit breaker | 9 | 100 bytes | ~1 KB |
| Rate limiters | 3 | 50 bytes | ~150 bytes |
| Active orders | ~10 concurrent | 2 KB | ~20 KB |
| Exposure tracking | ~5 markets | 100 bytes | ~500 bytes |
| Signal cache | ~100 (5s TTL) | 100 bytes | ~10 KB |
| Heartbeats | 2 | 50 bytes | ~100 bytes |
| Blockchain state | ~5 | 200 bytes | ~1 KB |
| Clock offsets | 3 | 50 bytes | ~150 bytes |
| **Total** | | | **~33 KB** |

Well within Upstash free tier (256MB). Redis memory is not a concern.

---

## 8. WebSocket Feed Architecture

```mermaid
graph TD
    subgraph "Feed Manager"
        FM[Feed Manager<br/>Orchestrates all connections]
    end

    subgraph "Binance Feed"
        BIN_WS[WebSocket Connection<br/>wss://stream.binance.com]
        BIN_HB[Heartbeat Monitor<br/>5s timeout]
        BIN_RECON[Reconnection Handler<br/>Exponential backoff]
        BIN_PARSE[Message Parser<br/>Extract price + timestamp]
    end

    subgraph "Polymarket Feed"
        PM_WS[WebSocket / REST Polling<br/>Polymarket API]
        PM_HB[Heartbeat Monitor<br/>5s timeout]
        PM_RECON[Reconnection Handler<br/>Exponential backoff]
        PM_PARSE[Message Parser<br/>Extract prob + order book]
    end

    FM --> BIN_WS
    FM --> PM_WS
    BIN_WS --> BIN_PARSE --> SE[Signal Engine]
    BIN_WS --> BIN_HB
    BIN_HB -->|Timeout| BIN_RECON
    BIN_RECON -->|Reconnected| BIN_WS

    PM_WS --> PM_PARSE --> SE
    PM_WS --> PM_HB
    PM_HB -->|Timeout| PM_RECON
    PM_RECON -->|Reconnected| PM_WS

    BIN_HB -->|Write| REDIS[(Redis heartbeat keys)]
    PM_HB -->|Write| REDIS
    BIN_RECON -->|Alert| TELE[Telegram]
    PM_RECON -->|Alert| TELE
```

### Feed Isolation Rules
- Binance disconnect does NOT affect Polymarket feed (and vice versa)
- Each feed has its own heartbeat monitor, reconnection handler, and error counter
- Feed Manager tracks which feeds are alive — trading only allowed when ALL required feeds are connected
- On reconnect: verify prices are fresh before allowing trades to resume

### Reconnection Sequence
```
Disconnect detected (heartbeat timeout)
  → Mark feed as disconnected
  → Pause trading if this feed is required
  → Telegram alert: "FEED DISCONNECTED: {feed_name}"
  → Attempt 1: wait 1s, reconnect
  → Attempt 2: wait 2s, reconnect
  → Attempt 3: wait 4s, reconnect
  → ...
  → Attempt 10: wait 512s (~8.5 min)
  → If still failed: Telegram CRITICAL alert, stop bot
  → On success:
    → Verify first message is fresh (< 5s old)
    → Re-sync position state from Polymarket API
    → Resume trading
    → Telegram: "FEED RECONNECTED: {feed_name}, downtime: Xs"
```

---

## 9. Safety Gate Pipeline

The safety gate is NOT a single check — it's an ordered pipeline of independent checks. Each check can block the trade independently.

```mermaid
graph TD
    SIGNAL[Incoming Signal<br/>edge = 0.22] --> C1

    C1[1. Circuit Breaker<br/>Is trading allowed?]
    C1 -->|OPEN| REJECT1[REJECT: Circuit breaker open]
    C1 -->|CLOSED| C2

    C2[2. Duplicate Check<br/>Already seen this signal?]
    C2 -->|Duplicate| REJECT2[REJECT: Duplicate signal]
    C2 -->|New| C3

    C3[3. Rate Limit Check<br/>Within API limits?]
    C3 -->|Exceeded| REJECT3[REJECT: Rate limit]
    C3 -->|OK| C4

    C4[4. Exposure Check<br/>Under position limits?]
    C4 -->|Over limit| REJECT4[REJECT: Exposure limit]
    C4 -->|Under limit| C5

    C5[5. Signal Decay<br/>Edge still valid?]
    C5 -->|Decayed| REJECT5[REJECT: Edge decayed to 0.02]
    C5 -->|Valid| C6

    C6[6. Resolution Risk<br/>Enough time left?]
    C6 -->|Too close| REJECT6[REJECT: 3 min to resolution]
    C6 -->|OK| C7

    C7[7. Slippage Check<br/>Liquidity sufficient?]
    C7 -->|Excessive| REJECT7[REJECT: Slippage 1.2%]
    C7 -->|Acceptable| C8

    C8[8. Gas Check<br/>Gas < 10% of profit?]
    C8 -->|Too expensive| REJECT8[REJECT: Gas = 15% of profit]
    C8 -->|OK| APPROVE[APPROVED<br/>Proceed to order]

    REJECT1 --> LOG[Log rejection + reason]
    REJECT2 --> LOG
    REJECT3 --> LOG
    REJECT4 --> LOG
    REJECT5 --> LOG
    REJECT6 --> LOG
    REJECT7 --> LOG
    REJECT8 --> LOG
    APPROVE --> ORDER[Position Sizing → Order Manager]

    style APPROVE fill:#c8e6c9
    style REJECT1 fill:#ffcdd2
    style REJECT2 fill:#ffcdd2
    style REJECT3 fill:#ffcdd2
    style REJECT4 fill:#ffcdd2
    style REJECT5 fill:#ffcdd2
    style REJECT6 fill:#ffcdd2
    style REJECT7 fill:#ffcdd2
    style REJECT8 fill:#ffcdd2
```

### Check Ordering Rationale
Cheapest checks first (Redis lookups), most expensive last (order book analysis, gas estimation). This minimizes wasted compute on signals that would fail early checks anyway.

| Check | Cost | Redis Calls | Notes |
|---|---|---|---|
| Circuit breaker | ~0.1ms | 1 GET | Cheapest — fail fast |
| Duplicate | ~0.1ms | 1 GET | Cheap hash lookup |
| Rate limit | ~0.1ms | 1 GET + 1 INCR | Counter check |
| Exposure | ~0.1ms | 1 GET | Simple comparison |
| Signal decay | ~1ms | Recalculation | Needs fresh market price |
| Resolution risk | ~1ms | 1 GET + time calc | Check expiry timers |
| Slippage | ~2ms | Order book depth | Most expensive check |
| Gas | ~1ms | Gas oracle query | Only for live trading |

---

## 10. Deployment Architecture

### Phase 1 — Development (Current)
```
Developer Machine (Windows + VS Code)
  └── Docker Compose
        ├── Local PostgreSQL (TimescaleDB)
        ├── Local Redis
        └── Bot container (paper mode)

Remote Services:
  ├── Supabase (for integration tests)
  ├── Upstash Redis (for integration tests)
  └── Telegram (for alert testing)
```

### Phase 2 — Paper Trading
```
Cloud VM (us-east-1)
  └── Docker Compose
        └── Bot container (paper mode)
            ├── → Supabase PostgreSQL (managed)
            ├── → Upstash Redis (managed)
            ├── → Binance WebSocket (read-only)
            ├── → Polymarket API (read-only, no orders)
            └── → Telegram alerts
```

### Phase 3 — Live Trading
```
Cloud VM (us-east-1, dedicated)
  └── Docker
        └── Bot container (live mode)
            ├── → Supabase PostgreSQL (managed)
            ├── → Upstash Redis (managed)
            ├── → Binance WebSocket
            ├── → Polymarket CLOB API (orders enabled)
            ├── → Polygon RPC (Alchemy primary)
            ├── → Polygon RPC (Infura backup)
            ├── → Polygon RPC (QuickNode emergency)
            └── → Telegram alerts

Monitoring:
  ├── Grafana dashboard (P&L, latency, win rate)
  ├── Prometheus metrics
  └── Uptime monitoring
```

---

## 11. Monitoring & Alerting Architecture

```mermaid
graph LR
    BOT[Trading Bot] -->|Structured JSON logs| SUPA[(Supabase)]
    BOT -->|Prometheus metrics| PROM[(Prometheus)]
    PROM --> GRAFANA[Grafana Dashboard]
    BOT -->|Critical alerts| TELE[Telegram]

    subgraph "Grafana Panels"
        G1[Live P&L curve]
        G2[Win rate (rolling 20)]
        G3[Latency p50/p95/p99]
        G4[Trades per hour]
        G5[Edge decay average]
        G6[Slippage average]
        G7[Gas fee cumulative]
        G8[Circuit breaker events]
        G9[Position exposure]
        G10[Feed uptime %]
    end

    subgraph "Telegram Alerts"
        T1[Circuit breaker triggered]
        T2[Feed disconnected/reconnected]
        T3[Daily P&L summary]
        T4[Rate limit warnings]
        T5[Deployment success/failure]
        T6[Clock drift warning]
        T7[RPC failover activated]
        T8[Daily gas spend alert]
    end
```

### Alert Severity Levels
| Severity | Telegram Behavior | Example |
|---|---|---|
| **CRITICAL** | Immediate push notification | Circuit breaker fired, all feeds down |
| **WARNING** | Grouped, sent every 5 minutes | Rate limit hit, clock drift, high slippage |
| **INFO** | Batched, sent hourly or on-demand | Trade executed, daily summary, deployment |

---

## 12. Failure Modes & Recovery

| Failure | Detection | Automated Response | Human Action |
|---|---|---|---|
| Binance WS drops | Heartbeat timeout (5s) | Reconnect with backoff, pause trading | Review if persistent |
| Polymarket API down | HTTP errors / timeout | Pause trading, alert | Wait for recovery |
| Redis unreachable | Connection error | **STOP ALL TRADING** — cannot check safety | Investigate immediately |
| Supabase unreachable | Connection error | Continue trading (logging degrades gracefully) | Fix before logs are lost |
| Telegram unreachable | Send failure | Log locally, retry | Non-critical |
| Polygon RPC down | TX errors | Failover to backup RPC | Monitor |
| Bot process crash | Docker health check | Auto-restart, alert | Review crash logs |
| Stuck blockchain TX | 60s no confirmation | Speed up with higher gas | Review if recurring |
| Memory leak | Docker memory limits | Container killed + restarted | Profile and fix |
| Clock drift > 100ms | Periodic sync check | Pause trading, re-sync | Investigate |

### The "Redis is Down" Rule
If Redis is unreachable, the bot CANNOT trade. Period. Every safety check depends on Redis. Trading without safety checks is equivalent to trading blind. The bot must halt immediately and send alerts through every available channel (Telegram, log to stdout, attempt Supabase write).

---

## 13. Scaling Considerations

### Current Design — Single Bot
The current architecture is a single-process, single-market bot. This is intentional — we validate the strategy on one market before scaling.

### Future Scaling Path

```mermaid
graph TD
    subgraph "Phase 1: Single Market"
        BOT1[One Bot<br/>One Market<br/>One Event Loop]
    end

    subgraph "Phase 2: Multiple Markets"
        FM[Feed Manager] --> BOT2A[Market Handler: BTC > 87K]
        FM --> BOT2B[Market Handler: BTC > 90K]
        FM --> BOT2C[Market Handler: ETH > 3K]
        BOT2A --> SHARED[Shared Safety Layer<br/>Shared Redis<br/>Shared Position Manager]
        BOT2B --> SHARED
        BOT2C --> SHARED
    end

    subgraph "Phase 3: Multi-Process"
        LB[Load Balancer] --> P1[Process 1: BTC Markets]
        LB --> P2[Process 2: ETH Markets]
        LB --> P3[Process 3: Alt Markets]
        P1 --> REDIS[(Shared Redis)]
        P2 --> REDIS
        P3 --> REDIS
    end
```

### What Breaks First at Scale
| Component | Breaks at | Solution |
|---|---|---|
| Single event loop | ~50 concurrent markets | Multi-process with shared Redis |
| Upstash free tier | High request volume | Upgrade tier or self-host Redis |
| Supabase free tier | Storage limits | Upgrade or add TimescaleDB compression |
| Polymarket rate limits | 10 orders/sec across all markets | Queue + priority system |
| Capital allocation | Too many opportunities | Portfolio optimization layer |

---

## 14. Technology Choices — Summary

| Component | Technology | Why This | Why Not Alternatives |
|---|---|---|---|
| Language | Python 3.12+ asyncio | Best trading bot ecosystem, async native | Go (less ecosystem), Rust (too early to optimize) |
| HTTP/WS | aiohttp | Async HTTP + WebSocket unified | httpx (no built-in WS), websockets (separate lib) |
| Polymarket | py-clob-client | Official SDK, maintained | Raw HTTP (reinventing the wheel) |
| Blockchain | web3.py | Most mature Python Ethereum lib | ethers.js (wrong language) |
| Permanent DB | Supabase PostgreSQL | Managed, free tier, us-east-1 | Self-hosted (ops overhead) |
| Time-series | TimescaleDB | PostgreSQL extension, no extra infra | InfluxDB (separate system) |
| Real-time state | Upstash Redis | Managed, serverless, us-east-1 | Self-hosted Redis (ops overhead) |
| Alerts | Telegram | Free, instant push, reliable | Slack (slower), email (too slow), PagerDuty (overkill) |
| CI/CD | GitHub Actions | Native to our repo host | Jenkins (self-hosted overhead) |
| Containers | Docker | Standard, reproducible | None (works on my machine problems) |
| Config | Pydantic Settings | Type-safe, validates on startup | Raw os.environ (no validation) |
| Logging | structlog | Structured JSON, async-friendly | stdlib logging (less structured) |
| Diagrams | Mermaid | $0, GitHub renders, AI-readable | Excalidraw (opaque to AI) |

---

*This document is the single source of truth for system architecture. Updated whenever architecture changes. All changes documented in DECISIONS.md. Last updated: 2026-03-27.*
