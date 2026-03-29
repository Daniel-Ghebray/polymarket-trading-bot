"""Start bot in paper trading mode.

Convenience wrapper that sets BOT_MODE=paper and runs the bot.

Usage: python scripts/run_paper.py
"""

import os
import asyncio

if __name__ == "__main__":
    os.environ["BOT_MODE"] = "paper"
    from src.main import main
    asyncio.run(main())
