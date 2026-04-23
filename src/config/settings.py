"""Pydantic settings loaded from environment variables.

All trading parameters are externalized here. Never hardcode values in
application code — reference settings instead.

See .env.example for the full list of environment variables.
"""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Bot configuration loaded from environment variables."""

    # === Mode ===
    bot_mode: str = "paper"  # "paper" or "live"

    # === Database ===
    database_url: str = Field(default="", alias="DATABASE_URL")
    redis_url: str = Field(default="", alias="REDIS_URL")
    upstash_redis_rest_url: str = Field(default="", alias="UPSTASH_REDIS_REST_URL")
    upstash_redis_rest_token: str = Field(default="", alias="UPSTASH_REDIS_REST_TOKEN")

    # === Telegram ===
    telegram_bot_token: str = Field(default="", alias="TELEGRAM_BOT_TOKEN")
    telegram_chat_id: str = Field(default="", alias="TELEGRAM_CHAT_ID")

    # === Exchanges ===
    binance_api_key: str = Field(default="", alias="BINANCE_API_KEY")
    binance_api_secret: str = Field(default="", alias="BINANCE_API_SECRET")

    # === Polymarket ===
    polymarket_api_key: str = Field(default="", alias="POLYMARKET_API_KEY")
    polymarket_wallet_private_key: str = Field(default="", alias="POLYMARKET_WALLET_PRIVATE_KEY")

    # === Blockchain RPC ===
    alchemy_rpc_url: str = Field(default="", alias="ALCHEMY_RPC_URL")
    infura_rpc_url: str = Field(default="", alias="INFURA_RPC_URL")
    quicknode_rpc_url: str = Field(default="", alias="QUICKNODE_RPC_URL")

    # === Capital (mode-dependent) ===
    starting_capital: float = 5000.0  # Paper: $5,000 / Live: $300
    min_position_usd: float = 2.00  # Skip trades below $2 (gas cost protection)

    # === Edge Detection ===
    min_edge_threshold: float = 0.10  # 10% minimum edge to trade (raised from 5% per Rec 2)
    max_signal_age_ms: int = 200  # Discard signals older than 200ms
    max_slippage_pct: float = 0.005  # 0.5% max acceptable slippage

    # === Position Sizing (legacy — superseded by PS_ settings below) ===
    max_position_pct: float = 0.02  # 2% of capital per trade
    max_total_exposure_pct: float = 0.20  # 20% total capital in open positions
    daily_loss_limit_pct: float = 0.03  # -3% daily loss → stop trading

    # === Rate Limiting (RateLimiter component) ===
    rl_binance_market_data_limit: int = 1200  # per minute
    rl_binance_market_data_window: int = 60  # seconds
    rl_binance_orders_limit: int = 10  # per second
    rl_binance_orders_window: int = 1  # seconds

    rl_polymarket_orders_limit: int = 10  # per second
    rl_polymarket_orders_window: int = 1  # seconds
    rl_polymarket_market_data_limit: int = 20  # per second
    rl_polymarket_market_data_window: int = 1  # seconds

    rl_max_wait_seconds: float = 2.0  # max wait before rejecting
    rl_max_429_retries: int = 5  # max exponential backoff retries
    rl_hourly_hit_alert_threshold: int = 10  # alert after this many hits/hour

    # === Position Sizer (PositionSizer component) ===
    ps_max_per_trade_pct: float = 0.02  # 2% of capital per trade
    ps_max_exposure_pct: float = 0.20  # 20% of capital max total exposure
    ps_daily_loss_limit_pct: float = 0.03  # 3% daily loss → stop trading
    ps_use_half_kelly: bool = True  # Always True in production

    # Confidence tiers (edge thresholds)
    ps_high_confidence_edge: float = 0.15  # 15%+ edge → full size
    ps_medium_confidence_edge: float = 0.10  # 10-15% edge → half size
    ps_low_confidence_edge: float = 0.05  # 5-10% edge → quarter size
    ps_min_edge_threshold: float = 0.10  # Below 10% → no trade (raised from 5% per Rec 2)

    # Confidence multipliers
    ps_high_confidence_mult: float = 1.0
    ps_medium_confidence_mult: float = 0.5
    ps_low_confidence_mult: float = 0.25

    # === Circuit Breaker Thresholds ===
    cb_velocity_per_minute: int = 10
    cb_velocity_per_hour: int = 50
    cb_velocity_reset_seconds: int = 900  # 15 min auto-reset
    cb_loss_hourly_pct: float = 0.10  # Paper: 10% ($500/hr on $5k) — loosened for paper testing
    cb_loss_daily_pct: float = 0.15  # Paper: 15% ($750/day on $5k)
    cb_loss_total_pct: float = 0.50  # Paper: 50% ($2500 drawdown on $5k) — tighten for live
    cb_accuracy_min_profit_factor: float = 0.5  # Trip if gross_win / gross_loss < this
    cb_accuracy_window: int = 50
    cb_latency_ms: float = 500.0
    cb_latency_consecutive: int = 3
    cb_latency_reset_seconds: int = 300  # 5 min auto-reset

    # === Network ===
    heartbeat_timeout_s: int = 30
    reconnect_max_attempts: int = 10
    order_confirmation_timeout_s: int = 30
    order_poll_interval_s: int = 2

    # === Gas ===
    gas_profit_max_pct: float = 0.10
    gas_price_multiplier: float = 1.2
    gas_price_urgent_multiplier: float = 1.5
    gas_limit_multiplier: float = 1.3

    # === Resolution Risk ===
    resolution_never_trade_minutes: int = 5
    resolution_quarter_size_minutes: int = 15
    resolution_half_size_minutes: int = 60
    resolution_force_exit_minutes: int = 5
    resolution_stop_loss_pct: float = 0.50

    # === Logging ===
    log_level: str = "INFO"
    log_format: str = "json"

    # === Rich Logging (Concern 12) ===
    log_enabled: bool = True  # Master switch — set False to disable all DB logging
    log_skip_signals: bool = True  # Log skipped signals (can be noisy at high volume)
    log_batch_size: int = 1  # Flush every N logs (1 = immediate)
    trading_mode: str = "paper"  # "paper" | "live" — stamped on every log row

    # === Clock Sync ===
    clock_sync_interval_minutes: int = 60
    clock_drift_alert_ms: int = 100

    # === Edge Validator ===
    edge_validator_mode: bool = True  # True = observe only, False = disabled
    observation_log_threshold: float = 0.01  # Log edges above 1% for full data
    edge_min_threshold: float = 0.03  # Highlight detected edges above 3%
    polymarket_poll_interval_ms: int = 500  # Poll Polymarket every 500ms
    target_symbols: list[str] = ["BTCUSDT"]  # Binance symbols to monitor
    btc_volatility: float = 0.02  # Short-term BTC volatility estimate
    daily_summary_hour_utc: int = 0  # When to send daily summary (UTC hour)
    edge_validator_log_to_file: bool = True  # Backup logging to local file
    polymarket_stale_price_alert_s: float = 5.0  # Alert if cache older than 5s
    polymarket_stale_price_max_s: float = 10.0  # Drop price if older than 10s
    binance_ws_url: str = "wss://stream.binance.us:9443/ws"  # Binance WS base (US endpoint)
    polymarket_clob_url: str = "https://clob.polymarket.com"  # Polymarket CLOB
    target_markets: list[str] = []  # Polymarket market IDs to monitor

    # === Market Discovery (used when TARGET_MARKETS is not set) ===
    gamma_api_url: str = "https://gamma-api.polymarket.com"  # Gamma API base
    discovery_max_resolution_hours: float = 4.0  # Only discover markets resolving within 4h
    discovery_min_liquidity_usd: float = 100.0  # Skip markets with < $100 liquidity

    # === Reconnection Logic (Concern 4) ===
    rc_heartbeat_check_interval_s: float = 10.0  # Check all feeds every 10s
    rc_default_heartbeat_timeout_s: float = 5.0  # Default per-feed timeout
    rc_max_reconnect_attempts: int = 10  # Give up after this many attempts
    rc_max_backoff_s: float = 60.0  # Cap exponential backoff at 60s
    rc_uptime_alert_threshold: float = 0.99  # Alert if feed uptime < 99% today
    rc_data_freshness_tolerance_s: float = 2.0  # Max acceptable age of first post-reconnect msg
    rc_min_alert_downtime_s: float = 60.0  # Suppress Telegram for short reconnects

    # === Paper Trading (Concern PT) ===
    pt_enabled: bool = True  # Master switch for paper trading
    pt_taker_fee: float = 0.072  # Polymarket taker fee (7.2%)
    pt_signal_check_interval_s: float = 0.1  # Signal detection cycle interval
    pt_resolution_check_interval_s: float = 1.0  # Expired position check interval
    pt_trade_alert_enabled: bool = True  # Telegram per-trade alerts
    pt_daily_summary_enabled: bool = True  # Daily summary at midnight UTC
    pt_max_concurrent_positions: int = 10  # Max open positions at once
    pt_blackout_hours_utc: list[int] = [7, 8, 9, 10]  # Skip signals during these UTC hours (Rec 1)

    # === Order State Management (Concern 8) ===
    os_confirmation_poll_interval_s: float = 2.0  # Poll every 2s for confirmation
    os_confirmation_timeout_s: float = 30.0  # Expire PENDING after 30s
    os_min_fill_ratio: float = 0.8  # Cancel remainder if < 80% filled
    os_max_retries: int = 2  # Max retries per order
    os_order_ttl_s: int = 86400  # 24h TTL for order data in Redis
    os_duplicate_ttl_s: int = 300  # 5min TTL for duplicate prevention key
    os_order_timeout_seconds: int = 300  # Expire stale SUBMITTED/PENDING on startup
    os_signal_dedup_ttl_seconds: int = 60  # How long a signal hash is kept for dedup
    os_max_open_orders: int = 10  # Max simultaneous open orders

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "populate_by_name": True,
    }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Load and return settings. Cached after first call.

    Returns:
        Settings: The application configuration singleton.
    """
    return Settings()
