"""Duplicate order prevention via Redis signal cache.

Hashes incoming signals, checks Redis cache before allowing order creation.
Prevents identical orders from being submitted within a time window.
"""

# TODO: Phase 2 — implement as part of order state management (Concern 8)
# Spec: docs/specs/order-manager.md
