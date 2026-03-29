"""Position manager — sizing, exposure tracking, and risk limits.

Implements Half-Kelly sizing, hard max per trade (2%), max total exposure (20%),
daily loss limit (-3%), signal-confidence-based scaling.
All exposure tracked in Redis in real time.
This is on the CRITICAL PATH — no LLM calls.
"""

# TODO: Phase 2 — implement position sizing (Concern 5)
# Spec: docs/specs/position-manager.md (write before implementing)
