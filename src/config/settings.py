"""Pydantic settings loaded from environment variables.

All trading parameters are externalized here. Never hardcode values in
application code — reference settings instead.

See .env.example for the full list of environment variables.
"""

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Bot configuration loaded from environment variables."""

    # === Mode ===
    bot_mode: str = "paper"  # "paper" or "live"

    # === Database ===
    database_url: str
    redis_url: str
    upstash_redis_rest_url: str = ""
    upstash_redis_rest_token: str = ""

    # === Telegram ===
    telegram_bot_token: str
    telegram_chat_id: str = ""

    # === Exchanges ===
    binance_api_key: str = ""
    binance_api_secret: str = ""

    # === Polymarket ===
    polymarket_api_key: str = ""
    polymarket_wallet_private_key: str = ""

    # === Blockchain RPC ===
    alchemy_rpc_url: str = ""
    infura_rpc_url: str = ""
    quicknode_rpc_url: str = ""

    # === Trading Parameters ===
    starting_capital: float = 10000.0
    min_edge_threshold: float = 0.05
    max_signal_age_ms: int = 200
    max_position_pct: float = 0.02
    max_total_exposure_pct: float = 0.20
    daily_loss_limit_pct: float = 0.03
    max_slippage_pct: float = 0.005

    # === Circuit Breaker Thresholds ===
    cb_velocity_per_minute: int = 10
    cb_velocity_per_hour: int = 50
    cb_loss_hourly_pct: float = 0.02
    cb_loss_daily_pct: float = 0.05
    cb_loss_total_pct: float = 0.10
    cb_accuracy_threshold: float = 0.30
    cb_accuracy_window: int = 20
    cb_latency_ms: int = 500
    cb_latency_consecutive: int = 3

    # === Network ===
    heartbeat_timeout_s: int = 5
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

    # === Clock Sync ===
    clock_sync_interval_minutes: int = 60
    clock_drift_alert_ms: int = 100

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}


def get_settings() -> Settings:
    """Load and return settings. Cached after first call."""
    return Settings()
