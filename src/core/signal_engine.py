"""Signal engine — converts price updates into trading signals.

Receives real-time crypto prices from Binance WebSocket.
Calculates true probability for Polymarket contracts.
Computes edge (true_prob - polymarket_prob).
Emits signals when edge exceeds MIN_EDGE_THRESHOLD.

This is on the CRITICAL PATH — no LLM calls, pure math.
"""

# TODO: Phase 3 — implement signal engine
# Spec: docs/specs/signal-engine.md (write before implementing)
