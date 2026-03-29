"""Reconnection logic — keeps WebSocket feeds alive.

Heartbeat monitoring, exponential backoff reconnection,
per-feed independent handlers, state re-sync on reconnect.
"""

# TODO: Phase 2 — implement reconnection logic (Concern 4)
# Spec: docs/specs/reconnection.md (write before implementing)
