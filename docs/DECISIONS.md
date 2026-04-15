# Architecture Decision Records (ADRs)

Each decision is numbered, dated, and permanent. We never delete old decisions — we supersede them with new ones that reference the original.

---

## ADR-001: Database Region Selection
**Date:** 2026-03-25
**Status:** Accepted

**Context:** Need lowest possible latency between trading bot, databases, and exchanges.

**Decision:** All infrastructure in us-east-1 (North Virginia). Supabase PostgreSQL, Upstash Redis, and bot deployment all colocated.

**Reasoning:** Binance, Coinbase, and Polygon RPC infrastructure concentrated in us-east-1. Every millisecond of network round-trip matters for latency arbitrage. Same-region deployment eliminates cross-region latency between our state stores and the exchanges we trade against.

**Consequences:** Locked into us-east-1 for all infrastructure. Acceptable — no reason to distribute geographically for a single-bot system.

---

## ADR-002: Redis vs PostgreSQL Responsibility Split
**Date:** 2026-03-25
**Status:** Accepted

**Context:** Need both fast real-time state (sub-ms) and permanent analytical storage.

**Decision:**
- **Redis (Upstash):** Everything the bot checks on every trade attempt — rate limits, circuit breaker state, order state, position exposure, signal cache, heartbeats, nonce, clock offsets, gas tracking.
- **Supabase (PostgreSQL):** Everything we learn from — trade logs (full schema), signal history, outcomes, circuit breaker events, parameter changes, analysis results.

**Reasoning:** Redis gives sub-millisecond reads for safety checks that run on every single trade. PostgreSQL gives relational queries for learning and analysis. Trying to use one for both would compromise either speed or analytical power.

**Mental model:** Redis = whiteboard (fast, current state). Supabase = filing cabinet (permanent, complete history).

---

## ADR-003: No AI on Critical Trading Path
**Date:** 2026-03-25
**Status:** Accepted

**Context:** LLM inference adds 200ms–2s latency. Latency arbitrage edges decay in 50–500ms.

**Decision:** Layer 1 (trading bot) is pure Python math. Zero LLM calls. AI restricted to Layer 2 (nightly learning) and Layer 3 (async research).

**Reasoning:** An LLM call on the hot path would consume the entire edge before the order is submitted. The signal detection → edge calculation → order submission pipeline must complete in < 100ms. AI adds value in analysis and research, not in split-second execution.

**Consequences:** Signal engine, edge calculator, and all safety checks are deterministic code — not prompt-driven. This is a feature, not a limitation.

---

## ADR-004: Telegram for Alerts, UI for Dashboards
**Date:** 2026-03-25
**Status:** Accepted

**Context:** Need both real-time emergency notifications and analytical review capability.

**Decision:** Telegram for all critical alerts (circuit breaker fires, connection drops, deployment events). Next.js dashboard built later for performance review and analytics.

**Reasoning:** Different purposes. Telegram wakes you up at 3am when the circuit breaker fires. The dashboard lets you review last week's performance over coffee. Both are necessary. Telegram is non-negotiable before any live trading.

---

## ADR-005: Spec-First Development Workflow
**Date:** 2026-03-25
**Status:** Accepted

**Context:** Need to prevent design drift between chat discussions and actual code.

**Decision:** Every component gets a spec file in `docs/specs/` before any code is written. The sequence: design in chat → write spec → Claude Code implements against spec → tests validate against spec → PR review confirms alignment.

**Reasoning:** The spec is the source of truth. Code implements it. Tests validate it. Without a written spec, design decisions live only in chat history — which gets lost across sessions. The docs/ folder is our living memory.

---

## ADR-006: Mermaid for All Diagrams
**Date:** 2026-03-26
**Status:** Accepted

**Context:** Need architecture diagrams, flowcharts, state machines that are version-controlled and AI-readable.

**Decision:** All diagrams use Mermaid syntax embedded in markdown files. No external diagramming tools.

**Reasoning:** $0 cost. GitHub renders natively. Claude Code can read and update diagram source. Version-controlled alongside the docs. No stale exported images. If we need polished visuals later (pitch deck, investor presentation), we can export — but for building, Mermaid is the right tool.

---

## ADR-007: Component Spec Files Before Every Component
**Date:** 2026-03-26
**Status:** Accepted

**Context:** This is a trading bot handling real money. Design errors in any component can cause financial loss.

**Decision:** Every component gets a dedicated spec file in `docs/specs/{component-name}.md` before implementation begins. Specs define: purpose, inputs, outputs, edge cases, failure modes, Redis key usage, test scenarios.

**Reasoning:** The cost of writing a spec is 15 minutes. The cost of a design error in a safety-critical trading component is real money. Every component — even simple ones — benefits from forced clarity before coding.

---

## ADR-008: BTC Up/Down Contracts as Primary Strategy
**Date:** 2026-03-31
**Status:** Accepted
**Full spec:** `docs/ADR-008-btc-updown-strategy.md`

**Context:** Initial edge validator observation showed strong price lag between Binance BTC spot and Polymarket BTC prediction markets. Needed to pick a specific contract type to target.

**Decision:** Target BTC 5-minute and 15-minute "Up/Down" contracts on Polymarket. Use deterministic slug-based discovery (`src/exchanges/market_discovery.py`) that auto-rotates every 5/15 minutes as contracts expire.

**Reasoning:** Up/Down contracts have well-defined resolution logic (BTC closes above/below open price), high liquidity, and predictable creation schedules. The Binance BTC price feed is the reference signal. Slug-based discovery is deterministic and avoids API search queries on every rotation.

**Consequences:** Bot is tightly coupled to BTC Up/Down contract availability. If Polymarket changes contract naming conventions, discovery breaks. Auto-rotation cadence must match contract expiry schedules.

---

## ADR-009: Redis Usage Optimization (April 2026)
**Date:** 2026-04-15
**Status:** Accepted

**Context:** Upstash Redis free tier allows 500,000 requests/month. With the original implementation, the bot was making ~5–10 Redis calls per second, which exhausted the quota in approximately 11–17 days. After the first quota exhaustion (bot went unhealthy on 2026-04-15), three targeted optimizations were applied.

**Decision:** Three changes to reduce Redis call rate from ~5–10/s to ~1–2/s:

1. **`rc_heartbeat_check_interval_s`: 1.0s → 10.0s** — The reconnection monitor was polling all feed heartbeat keys in Redis every second. Since reconnection is not latency-sensitive (a 10s detection window is acceptable for a WebSocket drop), raising the interval to 10s cut this to 1/10th of its previous rate.

2. **5-second in-memory cache for `check_can_trade()`** — The circuit breaker's `check_can_trade()` was called on every signal check cycle (every 100ms = ~10 calls/s). The breaker state changes rarely (only on trips and manual resets). A simple `(result, expires_at)` tuple cached in memory, invalidated immediately on `_trip()` and `reset_breaker()`, reduces these Redis reads to at most 1 per 5 seconds under normal operation.

3. **Shadow counter in `RateLimiter.acquire()`** — The rate limiter was issuing a Redis GET on every call to check current count. When below 80% of the limit, the count is guaranteed safe — no GET is needed. A local shadow counter tracks the approximate count, skipping the GET until it approaches the limit. At 80%+, we fall back to a real Redis GET for accurate comparison. The INCR is always sent to Redis (to keep the actual counter accurate).

**Reasoning:** These three changes are independent and additive. Each targets a different component's Redis access pattern. None reduces safety: the CB cache is invalidated on state changes; the shadow counter always INCRs in Redis; the heartbeat interval is still well within acceptable detection latency for WebSocket drops. Combined, they reduce total Redis calls from ~700,000–1,300,000/month to ~100,000–200,000/month — safely within the 500,000 free tier.

**Consequences:** The CB cache introduces a maximum 5-second lag between a breaker trip and detection in `check_can_trade()`. This is acceptable because the trip itself is logged immediately to Supabase and Telegram, and the next signal check will see the cached value for at most 5 seconds. The shadow counter may drift slightly from Redis reality in multi-process deployments, but this bot is single-process.

---

*New decisions are appended below. Never delete or modify accepted decisions — supersede them with new ADRs that reference the original.*
