"""Database setup — creates tables and enables TimescaleDB extension.

Run once on a fresh database. Idempotent — safe to run multiple times.
Each CREATE TABLE uses IF NOT EXISTS and each index uses IF NOT EXISTS.

Tables created:
    edge_observations        — hypertable for edge validator observations
    analysis_results         — daily summary storage
    circuit_breaker_events   — circuit breaker trip/reset audit log
    order_state_transitions  — order state machine audit log
    trade_logs               — rich trade/skip/outcome event log (Concern 12)
    connection_events        — WebSocket/feed disconnect and reconnect audit log (Concern 4)

Usage:
    python scripts/setup_db.py
"""

import asyncio
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")

# Allow imports from project root
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.storage.supabase_client import SupabaseClient, SupabaseUnavailableError

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# DDL statements
# ---------------------------------------------------------------------------

_CREATE_EDGE_OBSERVATIONS = """
CREATE TABLE IF NOT EXISTS edge_observations (
    id                           BIGSERIAL,
    timestamp                    TIMESTAMPTZ       NOT NULL,
    observation_id               TEXT              NOT NULL UNIQUE,
    session_id                   TEXT              NOT NULL,

    -- Market
    market_id                    TEXT              NOT NULL,
    market_question              TEXT,
    resolution_time              TIMESTAMPTZ,
    time_to_resolution_minutes   NUMERIC(10,2),

    -- Binance data
    binance_price                NUMERIC(20,8)     NOT NULL,
    binance_timestamp_ms         BIGINT            NOT NULL,
    binance_received_ms          BIGINT            NOT NULL,

    -- Polymarket data
    poly_best_bid                NUMERIC(10,8),
    poly_best_ask                NUMERIC(10,8),
    poly_mid_price               NUMERIC(10,8)     NOT NULL,
    poly_fetched_at_ms           BIGINT            NOT NULL,

    -- Edge calculation
    true_prob                    NUMERIC(10,8)     NOT NULL,
    market_prob                  NUMERIC(10,8)     NOT NULL,
    edge_size                    NUMERIC(10,8)     NOT NULL,
    edge_direction               TEXT              NOT NULL,
    above_min_threshold          BOOLEAN           NOT NULL,

    -- Latency
    binance_receive_latency_ms   INTEGER,
    polymarket_fetch_latency_ms  INTEGER,
    total_observation_latency_ms INTEGER,

    PRIMARY KEY (id, timestamp)
);
"""

_CREATE_ANALYSIS_RESULTS = """
CREATE TABLE IF NOT EXISTS analysis_results (
    id                   BIGSERIAL PRIMARY KEY,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    period_start         TIMESTAMPTZ NOT NULL,
    period_end           TIMESTAMPTZ NOT NULL,
    session_id           TEXT,
    report_type          TEXT        NOT NULL,
    total_observations   INTEGER     NOT NULL DEFAULT 0,
    edges_above_1pct     INTEGER     NOT NULL DEFAULT 0,
    edges_above_3pct     INTEGER     NOT NULL DEFAULT 0,
    edges_above_5pct     INTEGER     NOT NULL DEFAULT 0,
    edges_above_10pct    INTEGER     NOT NULL DEFAULT 0,
    mean_edge_size       NUMERIC(10,8),
    median_edge_size     NUMERIC(10,8),
    max_edge_size        NUMERIC(10,8),
    p50_poly_latency_ms  INTEGER,
    p95_poly_latency_ms  INTEGER,
    runtime_minutes      NUMERIC(10,2),
    summary_text         TEXT
);
"""

_CREATE_CIRCUIT_BREAKER_EVENTS = """
CREATE TABLE IF NOT EXISTS circuit_breaker_events (
    id           UUID        NOT NULL DEFAULT gen_random_uuid() PRIMARY KEY,
    timestamp    TIMESTAMPTZ NOT NULL DEFAULT now(),
    session_id   TEXT        NOT NULL,
    breaker_type TEXT        NOT NULL
        CHECK (breaker_type IN ('velocity', 'loss', 'accuracy', 'latency')),
    event_type   TEXT        NOT NULL CHECK (event_type IN ('tripped', 'reset', 'auto_reset')),
    reason       TEXT        NOT NULL,
    context      JSONB       NOT NULL DEFAULT '{}',
    reset_by     TEXT                 CHECK (reset_by IN ('cli', 'telegram', 'auto')),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

_CREATE_ORDER_STATE_TRANSITIONS = """
CREATE TABLE IF NOT EXISTS order_state_transitions (
    id           UUID        NOT NULL DEFAULT gen_random_uuid() PRIMARY KEY,
    order_id     TEXT        NOT NULL,
    signal_hash  TEXT,
    market_id    TEXT,
    side         TEXT                 CHECK (side IN ('YES', 'NO')),
    from_state   TEXT,
    to_state     TEXT        NOT NULL,
    reason       TEXT,
    context      JSONB                DEFAULT '{}',
    size_usd     NUMERIC,
    entry_price  NUMERIC,
    session_id   TEXT,
    timestamp    TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

_CREATE_TRADE_LOGS = """
CREATE TABLE IF NOT EXISTS trade_logs (
    id                           UUID        DEFAULT gen_random_uuid() PRIMARY KEY,
    timestamp                    TIMESTAMPTZ NOT NULL DEFAULT now(),
    event_type                   TEXT        NOT NULL,
    session_id                   TEXT        NOT NULL,
    trading_mode                 TEXT        NOT NULL DEFAULT 'paper',
    order_id                     TEXT,

    -- Market
    market_id                    TEXT,
    market_type                  TEXT,
    resolution_time              TIMESTAMPTZ,
    time_to_resolution_minutes   FLOAT,

    -- Signal
    signal_detected_at           TIMESTAMPTZ,
    signal_age_ms                FLOAT,
    binance_price                FLOAT,
    polymarket_prob              FLOAT,
    true_prob                    FLOAT,
    edge_at_detection            FLOAT,
    edge_at_submission           FLOAT,
    edge_decay                   FLOAT,

    -- Order (null for skips)
    side                         TEXT,
    shares                       INT,
    entry_price                  FLOAT,
    expected_price               FLOAT,
    slippage                     FLOAT,
    position_size_usd            FLOAT,
    kelly_fraction               FLOAT,
    applied_fraction             FLOAT,
    confidence_multiplier        FLOAT,
    cap_reason                   TEXT,

    -- Execution (null for skips and paper trades)
    execution_latency_ms         FLOAT,
    gas_fee_usd                  FLOAT,
    gas_price_gwei               FLOAT,
    tx_hash                      TEXT,
    rpc_used                     TEXT,
    clock_offset_ms              FLOAT,

    -- Safety snapshot
    circuit_breaker_status       TEXT,
    rate_limit_headroom_binance  INT,
    rate_limit_headroom_polymarket INT,
    duplicate_check              TEXT,
    slippage_check               TEXT,
    resolution_risk_check        TEXT,

    -- Skip fields (null for trades)
    skip_reason                  TEXT,
    skip_details                 TEXT,
    daily_pnl_pct                FLOAT,
    total_exposure_pct           FLOAT,
    active_orders_count          INT,

    -- Outcome fields (null until resolved)
    resolved_at                  TIMESTAMPTZ,
    resolution                   TEXT,
    exit_price                   FLOAT,
    pnl_usd                      FLOAT,
    signal_was_correct           BOOLEAN,
    hold_time_minutes            FLOAT,
    actual_vs_expected_edge      TEXT,

    -- Full JSON for anything not in columns
    raw_data                     JSONB NOT NULL DEFAULT '{}',

    created_at                   TIMESTAMPTZ DEFAULT now()
);
"""

_CREATE_CONNECTION_EVENTS = """
CREATE TABLE IF NOT EXISTS connection_events (
    id               UUID        DEFAULT gen_random_uuid() PRIMARY KEY,
    timestamp        TIMESTAMPTZ NOT NULL DEFAULT now(),
    session_id       TEXT        NOT NULL,
    feed_name        TEXT        NOT NULL,
    event_type       TEXT        NOT NULL,
    attempt_number   INT,
    downtime_seconds FLOAT,
    error            TEXT,
    context          JSONB       NOT NULL DEFAULT '{}',
    created_at       TIMESTAMPTZ DEFAULT now()
);
"""

# Indexes — all IF NOT EXISTS (PostgreSQL 9.5+)
_INDEXES = [
    (
        "CREATE INDEX IF NOT EXISTS idx_edge_obs_market "
        "ON edge_observations (market_id, timestamp DESC);"
    ),
    (
        "CREATE INDEX IF NOT EXISTS idx_edge_obs_size "
        "ON edge_observations (edge_size DESC, timestamp DESC);"
    ),
    "CREATE INDEX IF NOT EXISTS idx_edge_obs_session ON edge_observations (session_id);",
    (
        "CREATE INDEX IF NOT EXISTS idx_edge_obs_threshold "
        "ON edge_observations (above_min_threshold, timestamp DESC) "
        "WHERE above_min_threshold = true;"
    ),
    (
        "CREATE INDEX IF NOT EXISTS idx_cb_events_session "
        "ON circuit_breaker_events (session_id, timestamp DESC);"
    ),
    (
        "CREATE INDEX IF NOT EXISTS idx_cb_events_breaker "
        "ON circuit_breaker_events (breaker_type, timestamp DESC);"
    ),
    (
        "CREATE INDEX IF NOT EXISTS idx_cb_events_tripped "
        "ON circuit_breaker_events (event_type, timestamp DESC) "
        "WHERE event_type = 'tripped';"
    ),
    "CREATE INDEX IF NOT EXISTS idx_ost_order_id ON order_state_transitions (order_id);",
    "CREATE INDEX IF NOT EXISTS idx_ost_to_state ON order_state_transitions (to_state);",
    "CREATE INDEX IF NOT EXISTS idx_ost_market_id ON order_state_transitions (market_id);",
    # trade_logs
    "CREATE INDEX IF NOT EXISTS idx_tl_timestamp ON trade_logs (timestamp DESC);",
    "CREATE INDEX IF NOT EXISTS idx_tl_event_type ON trade_logs (event_type);",
    "CREATE INDEX IF NOT EXISTS idx_tl_session_id ON trade_logs (session_id);",
    "CREATE INDEX IF NOT EXISTS idx_tl_order_id ON trade_logs (order_id);",
    "CREATE INDEX IF NOT EXISTS idx_tl_market_id ON trade_logs (market_id);",
    (
        "CREATE INDEX IF NOT EXISTS idx_tl_skip_reason "
        "ON trade_logs (skip_reason) WHERE event_type = 'skip';"
    ),
    (
        "CREATE INDEX IF NOT EXISTS idx_tl_pnl "
        "ON trade_logs (pnl_usd) WHERE event_type = 'outcome';"
    ),
    # connection_events
    "CREATE INDEX IF NOT EXISTS idx_ce_feed ON connection_events (feed_name);",
    "CREATE INDEX IF NOT EXISTS idx_ce_timestamp ON connection_events (timestamp DESC);",
    "CREATE INDEX IF NOT EXISTS idx_ce_session_id ON connection_events (session_id);",
]

# TimescaleDB hypertable — only succeeds if extension is installed
_HYPERTABLE = """
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM timescaledb_information.hypertables
        WHERE hypertable_name = 'edge_observations'
    ) THEN
        PERFORM create_hypertable('edge_observations', 'timestamp');
        RAISE NOTICE 'Created hypertable for edge_observations';
    ELSE
        RAISE NOTICE 'edge_observations is already a hypertable — skipping';
    END IF;
EXCEPTION WHEN others THEN
    RAISE NOTICE 'TimescaleDB not available — running as plain table: %', SQLERRM;
END;
$$;
"""


async def run_setup(db_url: str) -> None:
    """Create all tables, indexes, and hypertables.

    Args:
        db_url: PostgreSQL DSN to connect to.

    Raises:
        SupabaseUnavailableError: If the database is unreachable.
    """
    client = SupabaseClient(dsn=db_url)
    await client.connect()

    try:
        logger.info("Creating edge_observations table...")
        await client.execute(_CREATE_EDGE_OBSERVATIONS)

        logger.info("Creating analysis_results table...")
        await client.execute(_CREATE_ANALYSIS_RESULTS)

        logger.info("Creating circuit_breaker_events table...")
        await client.execute(_CREATE_CIRCUIT_BREAKER_EVENTS)

        logger.info("Creating order_state_transitions table...")
        await client.execute(_CREATE_ORDER_STATE_TRANSITIONS)

        logger.info("Creating trade_logs table...")
        await client.execute(_CREATE_TRADE_LOGS)

        logger.info("Creating connection_events table...")
        await client.execute(_CREATE_CONNECTION_EVENTS)

        logger.info("Creating indexes...")
        for ddl in _INDEXES:
            await client.execute(ddl)

        logger.info("Configuring TimescaleDB hypertable (if available)...")
        await client.execute(_HYPERTABLE)

        logger.info("Database setup complete.")
    finally:
        await client.close()


def main() -> None:
    """Entry point — reads DATABASE_URL from environment and runs setup.

    Exits with code 0 on success, 1 on failure.
    """
    db_url = os.environ.get("DATABASE_URL", "")
    if not db_url:
        logger.error("DATABASE_URL environment variable is not set.")
        sys.exit(1)

    try:
        asyncio.run(run_setup(db_url))
    except SupabaseUnavailableError as exc:
        logger.error("Database setup failed: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
