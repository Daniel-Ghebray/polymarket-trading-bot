"""Order manager — creates, submits, and tracks orders through their lifecycle.

Implements the full order state machine:
CREATED -> SUBMITTED -> PENDING -> CONFIRMED -> PARTIAL -> FILLED
                                                         -> CANCELLED
                                              -> REJECTED
                                              -> EXPIRED
                                              -> FAILED

State stored in Redis for fast access. All transitions logged to Supabase.
This is on the CRITICAL PATH — no LLM calls.
"""

# TODO: Phase 2 — implement order state management (Concern 8)
# Spec: docs/specs/order-manager.md (write before implementing)
