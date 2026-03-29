"""Transaction submission, confirmation polling, and nonce management.

Nonce tracked atomically in Redis. Confirmation polling with timeout.
Stuck transaction detection and speed-up via gas price bump.
"""

# TODO: Phase 4+ — implement blockchain TX handling (Concern 10)
# Spec: docs/specs/blockchain-tx.md (write before implementing)
