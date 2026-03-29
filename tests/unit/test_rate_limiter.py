"""Tests for the rate limiter.

Validates: counter increments, window expiry, backoff timing,
per-exchange isolation, circuit breaker integration on repeated 429s.
"""

# TODO: Phase 2 — implement rate limiter tests (Concern 2)
