# Component Specs

Every component gets a spec file here before any code is written.

## Spec Template

When creating a new spec, use this structure:

```markdown
# Component Name

## Purpose
One sentence: what this component does and why it exists.

## Inputs
- What data does it receive?
- What format? (types, schemas)
- Where does the data come from?

## Outputs
- What does it produce?
- What format?
- Where does the output go?

## Behavior
Step-by-step description of what the component does.
Include the happy path and all alternative paths.

## Redis Keys Used
List every Redis key this component reads or writes.

## Error Handling
- What can go wrong?
- How does each failure mode get handled?
- What gets logged?
- What alerts fire?

## Edge Cases
List every edge case and how it's handled.

## Configuration Parameters
Which externalized parameters affect this component's behavior?

## Dependencies
What other components does this one depend on?

## Test Scenarios
List specific test cases that must pass:
1. Happy path test
2. Each failure mode test
3. Each edge case test
4. Performance/load test if applicable

## Mermaid Diagram (if helpful)
Flowchart or sequence diagram showing the component's logic.
```

## Spec Index

| Component | Spec File | Status |
|---|---|---|
| Circuit Breaker | `circuit-breaker.md` | ⬜ Not written |
| Position Manager | `position-manager.md` | ⬜ Not written |
| Reconnection | `reconnection.md` | ⬜ Not written |
| Order Manager | `order-manager.md` | ⬜ Not written |
| Trade Logger | `trade-logger.md` | ⬜ Not written |
| Rate Limiter | `rate-limiter.md` | ⬜ Not written |
| Slippage Checker | `slippage-checker.md` | ⬜ Not written |
| Signal Decay | `signal-decay.md` | ⬜ Not written |
| Resolution Risk | `resolution-risk.md` | ⬜ Not written |
| Gas Tracker | `gas-tracker.md` | ⬜ Not written |
| Clock Sync | `clock-sync.md` | ⬜ Not written |
| Blockchain TX | `blockchain-tx.md` | ⬜ Not written |
| Signal Engine | `signal-engine.md` | ⬜ Not written |
| Binance Feed | `binance-feed.md` | ⬜ Not written |
| Polymarket Client | `polymarket-client.md` | ⬜ Not written |
| Redis Client | `redis-client.md` | ⬜ Not written |
| Supabase Client | `supabase-client.md` | ⬜ Not written |
| Telegram Alerts | `telegram-alerts.md` | ⬜ Not written |
| Settings/Config | `settings.md` | ⬜ Not written |

---

*Specs are written in build order. Update this index as specs are created.*
