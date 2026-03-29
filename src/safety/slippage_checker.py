"""Slippage checker — validates order book depth before trading.

Checks available liquidity at target price, calculates blended price,
enforces max slippage tolerance, tracks rolling average per market.
"""

# TODO: Phase 4 — implement slippage checks (Concern 3)
# Spec: docs/specs/slippage-checker.md (write before implementing)
