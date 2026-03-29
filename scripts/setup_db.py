"""Database setup — creates tables and enables TimescaleDB extension.

Run once on fresh database. Idempotent — safe to run multiple times.

Usage: python scripts/setup_db.py
"""

# TODO: Phase 2 — implement database migration
# Tables needed:
# - trades (hypertable — TimescaleDB)
# - signals (hypertable)
# - circuit_breaker_events
# - parameter_changes
# - analysis_results

if __name__ == "__main__":
    print("Database setup not yet implemented — Phase 2")
