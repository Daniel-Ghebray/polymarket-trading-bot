"""Circuit breaker — automatic kill switch for trading.

Four independent breakers:
- Velocity: too many trades too fast
- Loss: too much money lost
- Accuracy: signal quality degraded
- Latency: system too slow

Any single breaker halts all trading. State in Redis.
"""

# TODO: Phase 2 — implement circuit breaker (Concern 6, first priority)
# Spec: docs/specs/circuit-breaker.md (write before implementing)
