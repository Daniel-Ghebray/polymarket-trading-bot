"""Clock synchronization — NTP sync and per-exchange offset calculation.

Ensures edge calculations use exchange timestamps, not local clock.
Re-syncs every 60 minutes. Alerts if drift exceeds 100ms.
"""

# TODO: Phase 4+ — implement clock sync (Concern 7)
# Spec: docs/specs/clock-sync.md (write before implementing)
