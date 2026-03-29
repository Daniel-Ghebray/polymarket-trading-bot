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

*New decisions are appended below. Never delete or modify accepted decisions — supersede them with new ADRs that reference the original.*
