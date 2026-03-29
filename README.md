# Polymarket Latency Arbitrage Bot

A trading bot that exploits price lag between Polymarket prediction markets and reference crypto exchanges (Binance, Coinbase).

## How It Works

1. Monitors real-time crypto prices via Binance WebSocket
2. Calculates true probability for Polymarket contracts
3. Detects when Polymarket probabilities lag behind reality
4. Validates the opportunity through 12 safety checks
5. Trades the mispricing before the window closes
6. Logs everything and learns from every trade

## Architecture

Three-layer design — see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for full details with diagrams.

- **Layer 1:** Core trading bot — pure async Python, no AI, sub-100ms execution
- **Layer 2:** Learning agent — nightly analysis, parameter recommendations
- **Layer 3:** Research agent — async market opportunity scanning

## Quick Start

```bash
# Clone and setup
git clone https://github.com/YOUR_USER/polymarket-bot.git
cd polymarket-bot
cp .env.example .env
# Fill in .env with your actual values

# Run with Docker (recommended)
docker compose up -d

# Or run locally
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
python -m src.main
```

## Development

```bash
# Install dev dependencies
pip install -r requirements-dev.txt

# Run tests
pytest tests/unit/ -v
pytest tests/integration/ -v -m integration

# Lint and type check
ruff check src/ tests/
mypy src/
```

## Project Structure

See [CLAUDE.md](CLAUDE.md) for the complete repository structure and coding standards.

## Documentation

- [ARCHITECTURE.md](docs/ARCHITECTURE.md) — System design and diagrams
- [DECISIONS.md](docs/DECISIONS.md) — Architecture decision records
- [BOT_SAFETY.md](docs/BOT_SAFETY.md) — 12 critical safety concerns
- [PROGRESS.md](docs/PROGRESS.md) — Build progress and milestones
- [docs/specs/](docs/specs/) — Per-component design specifications

## Safety

This bot implements 12 critical safety concerns before any live trading. See [BOT_SAFETY.md](docs/BOT_SAFETY.md) for details. No real money is risked until all safety mechanisms are built, tested, and simulated.

## License

Private — not for redistribution.
