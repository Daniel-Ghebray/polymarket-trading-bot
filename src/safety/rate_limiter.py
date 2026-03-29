"""Rate limiter — prevents API bans via Redis counters.

Per-exchange, per-endpoint rate limiting with sliding window.
Exponential backoff on 429 responses.
"""

# TODO: Phase 2 — implement rate limiting (Concern 2)
# Spec: docs/specs/rate-limiter.md (write before implementing)
