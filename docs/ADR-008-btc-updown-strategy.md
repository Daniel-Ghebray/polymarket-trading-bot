# Architecture Decision Record — ADR-008: BTC Up/Down Contract Strategy
### Date: 2026-03-31
### Status: Accepted

---

## Context

Our original strategy assumed Polymarket had long-duration BTC price contracts like "Will BTC be above $87,000 at 3pm?" that resolved against Binance prices. After investigating the Polymarket API, we discovered the actual tradeable short-term contracts are structured differently.

## Discovery — How Polymarket Short-Term Crypto Markets Work

### Contract Type: BTC Up/Down
Polymarket offers short-duration contracts that ask: "Will BTC go Up or Down during this time window?"

Available timeframes:
- **5-minute** contracts (most liquid, $6K-$33K per market)
- **15-minute** contracts (good liquidity, $5K-$35K per market)
- **4-hour** contracts (low liquidity, $340-$2K — skip for now)
- **1-hour** contracts do NOT exist on Polymarket

### How They Work
1. A 5-minute window starts (e.g., 2:00:00 PM - 2:05:00 PM)
2. BTC price at start is recorded (e.g., $84,000)
3. Traders buy "Up" or "Down" shares
4. At 2:05:00 PM, the contract resolves: did BTC go up or down from $84,000?
5. Winners get $1 per share, losers get $0

### Resolution Source: Chainlink (NOT Binance)
The contracts resolve against **Chainlink BTC/USD price oracle** (data.chain.link/streams/btc-usd), not Binance or Coinbase directly. Chainlink aggregates prices from multiple exchanges and publishes on-chain every few seconds.

**Impact on our strategy:** Our bot does NOT need to connect to Chainlink. We use Binance as our speed advantage (it updates fastest), predict what Chainlink will show a few seconds later (since Chainlink follows exchange prices), and trade on Polymarket before it catches up.

The speed chain: **Binance (instant) → Chainlink (1-3 sec delay) → Polymarket (50-500ms after Chainlink)**

### API Discovery — Deterministic Slug System
These contracts are NOT found through standard Gamma API tag/category searches. They use a deterministic slug format:

```
btc-updown-{timeframe}-{unix_timestamp_of_period_start}
```

Where timestamp = floor(now / period_seconds) * period_seconds

Examples:
- 5m contract starting at 2:00:00 PM: `btc-updown-5m-1774998000`
- 15m contract starting at 2:00:00 PM: `btc-updown-15m-1774998000`

Query: `GET https://gamma-api.polymarket.com/markets?slug=btc-updown-{tf}-{ts}`

Polymarket pre-creates 4 future periods simultaneously, all with live order books.

### Contract Structure
Each market has two tokens:
- **token_up** — pays $1 if BTC went up during the window
- **token_down** — pays $1 if BTC went down during the window
- Together they always sum to $1 (complementary binary outcome)

### Market Properties
- **Fees:** crypto_fees_v2, taker-only at 7.2% rate with 20% maker rebate
- **Restricted:** true (requires Polymarket geo/KYC verification)
- **Minimum order size:** varies by market
- **Most liquid period:** the currently active one (5-10x more liquidity than future periods)

---

## Decision

### Strategy Update
Our latency arbitrage strategy remains fundamentally the same but targets Up/Down contracts instead of price-threshold contracts:

**Original plan:** Detect BTC price move → calculate probability of "above $87K" → trade mispricing
**Updated plan:** Detect BTC price move → calculate probability of "Up" for current 5m/15m window → trade mispricing

### What Changes
1. **Signal engine** needs to calculate probability of "Up" vs "Down" for a time window, not probability of exceeding a fixed strike price
2. **Market discovery** uses deterministic slug computation instead of tag-based search
3. **Contract rotation** — bot must auto-discover and switch to new contracts every 5/15 minutes as periods expire
4. **Resolution awareness** — contracts resolve against Chainlink, so our probability model should account for the slight delay between Binance and Chainlink

### What Stays the Same
1. Binance WebSocket for fastest price detection
2. All 12 safety concerns
3. Redis for real-time state
4. Supabase for logging
5. Three-layer architecture (no AI on critical path)
6. Position sizing, circuit breakers, all safety systems

---

## Updated Signal Engine Logic

### Old Logic (price threshold contracts)
```
true_prob = P(BTC > strike_price at resolution_time)
edge = true_prob - polymarket_price
```

### New Logic (Up/Down contracts)
```
# BTC price at start of window (e.g., $84,000)
# Current BTC price on Binance (e.g., $84,500)
# Time remaining in window (e.g., 2.5 minutes)

price_change = (current_price - start_price) / start_price  # +0.6%

# If BTC is currently UP from window start:
#   - More time remaining = more uncertainty = lower probability
#   - Less time remaining = more likely to stay up = higher probability
#   - Larger move = harder to reverse = higher probability

true_prob_up = calculate_up_probability(price_change, time_remaining, volatility)
market_prob_up = polymarket_up_price

edge = true_prob_up - market_prob_up
```

### Key Insight
The further BTC has moved from the start price AND the less time remaining, the more confident we can be about the outcome. A $500 move with 30 seconds left is almost certain to hold. A $500 move with 4 minutes left could reverse.

---

## Consequences

### Positive
- 5-minute contracts mean faster feedback loop — we see results in minutes, not hours
- Higher frequency of tradeable edges (new contract every 5 minutes)
- Deterministic slug system makes discovery reliable and predictable
- 5m and 15m contracts have good liquidity ($5K-$35K)

### Negative
- Must handle contract rotation (auto-switch every 5/15 minutes)
- 7.2% taker fee is significant — edge must be larger than this to be profitable
- Restricted markets require KYC verification on Polymarket
- Chainlink delay adds uncertainty to our probability model
- 4-hour contracts have too little liquidity to be useful

### Risks
- Polymarket may change the slug format without notice
- Fee structure may change
- Liquidity in 5m/15m contracts may vary by time of day
- Other bots using the same strategy compress edges

---

*This ADR supersedes the original assumption about contract types in PHASE_0_DESIGN.md. The core strategy (latency arbitrage via speed advantage) is unchanged; only the contract type and discovery mechanism are updated.*
