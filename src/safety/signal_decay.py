"""Signal decay validator — prevents trading on stale signals.

Recalculates edge at submission time (not detection time).
Enforces max signal age and minimum viable edge at submission.
"""

# TODO: Phase 4 — implement signal decay validation (Concern 11)
# Spec: docs/specs/signal-decay.md (write before implementing)
