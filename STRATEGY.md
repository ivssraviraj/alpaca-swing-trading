# Price Action Swing Trading Engine

The engine looks for multi-session long trades in liquid US stocks. The live universe builder starts with the reviewed stock list and checks Alpaca asset metadata and liquidity. The optional `REGULAR_ETFS` allowlist admits reviewed standard ETFs in addition to the stock cap. Index and sector ETFs also provide market context. Shorts, margin borrowing, options, leveraged and inverse ETFs, and extended-hours entries are outside the strategy. The objective is net portfolio return with controlled drawdown and efficient use of capital. A scan can finish with zero trades.

## How a swing trade works

A swing trade aims to capture a price move across several trading sessions. This engine buys first and sells later. It uses completed daily candles to find important price levels, then waits for a configured candle to close and confirm one of the entry setups below. A setup is a pattern. A signal means the pattern produced a trade plan. An order still needs a current quote, available portfolio capacity and approval from the risk checks. A signal can expire without a fill.

1. **Find the setup.** For example, a stock might dip into support and close above the previous candle's high, showing that buyers stepped in.
2. **Plan the trade.** Use the confirmation close as the reference. Identify the price level where the trade idea breaks down, then calculate the protective stop, profit target and highest acceptable buy price.
3. **Check the trade and size it.** Confirm the current bid and ask are inside the entry range. Check earnings, spread, cash and existing positions. Use the highest acceptable buy price to size the order in whole shares.
4. **Manage the position.** A filled entry has a protective stop and a profit target. Time, upcoming earnings or an enabled technical breakdown rule can also trigger an exit.

| Term | What it means here |
|---|---|
| Session and candle | A session is an exchange trading day. A candle records the open, high, low and close over a period. A completed candle has finished, so its close is available for confirmation. |
| Support and resistance | Support is a price area where declines may stall. Resistance is an area where advances may stall. A zone has a lower and upper boundary. |
| Invalidation anchor | The setup-specific level that marks where the trade idea breaks down. The structural stop adds a buffer below that level. |
| ATR | Average true range. Here it measures typical daily price movement over 14 sessions, including gaps from the prior close. |
| SMA20 | The simple average of the last 20 completed daily closes. The pullback and continuation rules use it to identify a rising trend. |
| Relative strength | The stock's 20-session return minus SPY's return over the same dates. A stock up 8% against SPY up 4% has relative strength of four percentage points. |
| R | One unit of planned price risk. At the reference price, $50 entry and $48 stop give $2 of risk per share, so a $54 target is 2R before costs. |

## Workflow

| Responsibility | Implementation |
|---|---|
| Stock selection | `universe.py` builds the reviewed, tradable and liquid universe |
| Market structure | `structure.py` builds point-in-time daily ATR and price zones |
| Entry | `entries.py` evaluates each configured setup and constructs qualifying plans |
| Research | `ai.py` and `evidence.py` handle optional review, coverage and timestamped events |
| Portfolio risk | `risk.py` checks quotes, event exposure, correlation, sizing and limits |
| Exits | `exits.py` evaluates holding, earnings and optional breakdown exits |
| Execution | `execution.py` reconciles broker state and manages authorized paper brackets |

The price-action scanner ranks all executable plans by descending net reward-to-risk, then by symbol and setup name. Audit records retain each qualifying plan. A symbol occupies one shortlist slot. The final scan recomputes and compares the selected plan before risk checks and broker submission. The broker uses a fresh quote, checks the clock and reconciles positions and orders again. Durable intents and broker client IDs prevent duplicate or ambiguous submissions.

## Data and structure

The daily structural window excludes the current New York session. Default required warmup is 30 consecutive exchange sessions, with a $5 price floor and $1 million median dollar volume over the preceding 20 daily bars. Zones use up to 60 prior sessions and a 14-session mean true range. A swing pivot needs two bars on both sides, with the neighboring values different from the pivot. Swing prices within 0.30 ATR of a cluster's starting price share a cluster. Zones span 0.15 ATR either side of the cluster median and retain a touch count. Previous-session high and low, classic floor pivots and 20-session range boundaries add levels where an existing zone does not already cover their center.

The SPY, QQQ and IWM 50-session trends determine market regime. All three below their averages classify the regime as hostile and halve the per-trade risk budget. All three above classify it as supportive. Other cases are neutral. Completed weekly closes relative to an eight-week average provide context in the regime audit. Regime does not veto valid setups.

Alpaca supplies split-adjusted completed daily bars from SIP by default and intraday bars and quotes from IEX by default. Daily and five-minute frames are cached separately by feed. Fifteen-minute and hourly confirmations aggregate those same five-minute inputs, anchored at the regular-session open. The exchange calendar handles DST and early closes. Every five-minute constituent must be present and the candle must be complete plus a 30-second publication grace. The final shorter hourly bucket can complete at the official close. Missing or stale current confirmation or a gap between the last two required candles defers that setup. Starts before 9:45 a.m. ET and the last 25 minutes of a session are outside the entry window. The default intraday signal TTL is 15 minutes from candle close. The scheduled matrix models nominal scans at each 15-minute boundary plus three minutes. [Alpaca historical bars](https://docs.alpaca.markets/us/reference/stockbars)

## Entry rules

Each rule is independent. By default each uses the daily structure and two completed five-minute candles from the current session. The configured confirmation timeframe can be `5Min`, `15Min`, `1Hour`, `1Hour+15Min`, or `1Day`. The combined `1Hour+15Min` mode uses a 15-minute signal and requires the latest completed hourly bar to close at or above its open. The daily-only variant uses the prior session's completed daily bar and levels built before that bar. With the default signal lifetime, it is eligible from 9:45 to just before 10:00 a.m. ET on the next session. Gap and go requires intraday data. Volume is measured for liquidity and the signal-to-previous-bar volume ratio is available in the candidate audit. The entry rules below use price confirmation.

| Entry strategy | What confirms the entry | Invalidation anchor |
|---|---|---|
| Support bounce / range mean reversion (`support_bounce`) | Price dips into support or up to 0.25 ATR below it. The bullish candle closes above the top of the zone and above the previous candle's high. When several zones qualify, the scanner prefers more recorded touches, then the higher zone. An optional filter requires positive relative strength versus SPY. | Lower of the zone floor and the signal candle's low |
| Resistance breakout (`breakout`) | The preceding candle closes at or below the highest price of the previous 20 sessions. The signal candle closes above that level. | Broken 20-session high |
| Breakout and retest (`breakout_retest`) | An earlier confirmation candle closed above the 20-session high. The preceding candle then tested within 0.25 ATR of that level and closed at or above it. The bullish signal candle closes above the preceding candle's high. | Lower of the preceding candle's low and broken resistance |
| Pullback recovery (`pullback`) | The last structural daily close is above the SMA20, and the SMA20 is higher than it was five sessions ago. The preceding candle touches or dips below the SMA20. The bullish signal candle closes back above it. | Lower low of the preceding and signal candles |
| Trend continuation (`trend_continuation`) | The same rising daily structure as pullback recovery applies. The preceding candle closes at or below the previous five sessions' high, and the signal candle closes above it. | Lowest low of the previous three structural sessions |
| Relative-strength breakout (`relative_strength_breakout`) | The 20-session resistance breakout qualifies and the stock's 20-session return exceeds SPY's by more than three percentage points. | Broken 20-session high |
| Gap and go (`gap_and_go`) | The session opens at least 2% above the prior close. The first three completed five-minute candles establish the opening range. A later bullish candle closes above the range high after a preceding close at or below it. | Lower of the preceding candle's low and the opening-range high |

A bullish confirmation closes above both its open and the preceding close. The entry reference is the confirmation close. The lower entry bound is 0.2% below reference, rounded to cents. The maximum is the lower of the 0.5% no-chase cap and the economically permissible price, rounded down to cents. The economic cap preserves at least 1.5R after modeled round-trip slippage, spread and fees. A cap below reference rejects the plan. A fresh bid and ask must both be inside the entry zone.

## Portfolio risk

Mandatory gates cover price confirmation, available and current required data, valid entry prices and liquidity, an invalidation and positive protective stop, net reward relative to risk, earnings-calendar coverage and blackout, known critical restrictions, spread and quote freshness, portfolio limits, duplicates and broker safety. Trend, relative strength, volume, moving averages, market regime and optional research are used where specified in the rules. The portfolio starts with a virtual $25,000 allocation. Default limits are 0.75% planned risk per trade, 3% aggregate risk, 12% per position, $3,000 hard order notional, 60% aggregate exposure and four positions including pending entries. Sector cap is two. The correlation gate allows fewer than two existing positions correlated at 0.85 or above, based on paired daily returns with at least 30 observations. Unknown sectors share a bucket. Whole-share sizing uses the limit ceiling, available cash, the smallest applicable budget and a 0.5% risk buffer. Overnight gaps can exceed that buffer.

## Exit strategies

The initial exit policy sets the protective stop and profit target when the scanner builds a plan. The stop is the price that triggers a protective sell. The target is the price for taking profit. The broker hosts both as part of the paper bracket, with good-till-canceled (GTC) protection.

| Initial exit policy | Stop and target |
|---|---|
| `STRUCTURE` | Stop below invalidation by 0.15 daily ATR. Target is the lower of configurable 2R and the nearest overhead resistance zone floor when one exists. |
| `VOLATILITY` | Structural rule with at least one daily ATR between reference and stop. Target uses the structural policy. |
| `FIXED` | Stop 1.5 daily ATR below reference. Target uses configurable 2R without a resistance cap. |

All three policies widen the stop to at least 1.5% below the reference price and reject plans with a stop more than 7% below it by default. Sizing also checks the distance from the order's limit price to the stop. The stop and target stay fixed after entry. A stop trigger can fill below its price when the market gaps down. The simulator uses the adverse opening price for a gap through the stop and assumes the stop was hit first if both prices are touched in the same candle and the order is unknown.

| Managed exit | When it triggers |
|---|---|
| Time | The position reaches its holding limit, 15 exchange sessions by default. |
| Earnings | A known upcoming earnings event is within one exchange session. Enabled by default. |
| Technical breakdown | Two consecutive completed daily candles each close below their own day's SMA20. Disabled by default. |

The engine checks managed exits in the order shown. Broker recovery checks order ownership and terminal status before replacing protection or closing. Cancellation and replacement are separate broker operations, so a failure between them can leave the position temporarily exposed.

### Worked example

A stock breaks above a 20-session high of $49 and confirms at $50. With daily ATR of $2, the default structural stop is $48.70 ($49 minus 0.15 × $2). The 2R target is $52.60 if there is no closer overhead resistance. The entry range starts at $49.90 and the no-chase rule caps it at $50.25. Under the default modeled costs and 1.5R minimum, the economic cap lowers the highest buy price to $50.13. If overhead resistance instead reduces the target to $51.50, the plan fails the minimum net reward-to-risk even at the $50 reference, so the scanner skips it.

## Other strategies in the legacy scanner

The optional `LEGACY` engine preserves older five-minute entry rules. It uses intraday price levels, volume comparisons and, for some setups, exponential moving averages (EMAs), which give more weight to recent closes. In the table, the short and long EMAs cover 20 and 50 five-minute candles, respectively. Volume is compared with the average of the preceding 20 candles. Breakout and pullback also require the daily five-session average to be above the SMA20. If both original patterns qualify, breakout takes precedence. Its initial stop uses 1.5 daily ATR subject to the configured distance limits, and its target uses the configured reward-to-risk multiple. The default `PRICE_ACTION` engine uses the seven entry rules listed above.

| Legacy strategy | What it looks for |
|---|---|
| Breakout | A close above the previous 20 five-minute highs, volume at least 1.25 times average and a daily close above the SMA20. |
| Pullback | A reclaim of the short intraday EMA with the short EMA above the long EMA, a close above the preceding close, volume at least 0.85 times average and a daily close above the SMA20. |
| Breakout and retest | An earlier break above intraday resistance, a test near that level and a close above the preceding candle's high with confirming volume. |
| Trend continuation | A close above the previous three intraday highs while the daily trend and intraday EMAs support the move and volume expands. |
| Relative-strength breakout | The legacy breakout pattern with 20-session outperformance versus SPY of more than three percentage points. |
| Gap and go | An opening gap of at least 2% higher and a close above the first three five-minute highs with higher volume. |
| Post-earnings momentum | A verified earnings release within the last five exchange sessions and the legacy breakout pattern. |
| Post-earnings drift | A verified recent earnings release, the legacy continuation pattern and positive relative strength versus SPY. |
| Earnings reversal | A verified recent earnings release, an opening gap down of at least 3% and signs of recovery including higher recent lows, a close above recent highs and the short EMA, and higher volume. |

## AI, news and events

| Research mode | Decision policy |
|---|---|
| `TECHNICAL_ONLY` (default) | Skip candidate news and AI calls. Deterministic entry and risk checks apply. |
| `TECHNICAL_WITH_AI_RISK_FILTER` | News coverage is audited as available, empty or unknown when applicable. Optional news or AI failure falls back to technical and mandatory risk checks. An evidence-bound critical AI flag with exact supplied citations vetoes the setup. Ordinary negative or uncertain reviews without a critical flag, neutral news and missing positive news do not veto it. |
| `MANDATORY_AI_APPROVAL` | Preserve the evidence-bound affirmative approval baseline. Missing news or AI, expired or mismatched approval, and unresolved critical risks block entry. Designated legacy ETF exceptions can be reviewed without news. |

Critical event restrictions are independent of AI. `CRITICAL_EVENTS_PATH` can point to a JSON array of operator-verified `critical_adverse` event objects with a symbol or `MARKET`, source, HTTPS URL, ID, `event_at` and `known_at`. Known effective restrictions block until removed. Broker submission rechecks them. An unreadable or invalid configured registry blocks entries. The registry is a verified input, with no automated classification of arbitrary headlines as verified critical events. AI confidence does not affect position size. Entries require an upcoming earnings calendar in broker mode and observe the default two-session blackout. A known high-impact macro event blocks entry within 30 minutes when macro data is configured.

## Research and validation

See [CONFIGURATION.md](CONFIGURATION.md) for defaults and [BACKTEST_REPORT.md](BACKTEST_REPORT.md) for baseline, timeframe and portfolio results. The simulator uses completed candles, shared signal and portfolio risk rules, chronological next-bar fills, cash and exposure, quote and slippage approximations, and SPY buy-and-hold when data permits. The matrix can reset portfolios at development, validation and holdout boundaries while retaining indicator warmup. It reports setup, timeframe, regime, rejections, cost-adjusted results and risk metrics when sample size permits. The historical universe uses chosen names rather than point-in-time listing membership. Broker queue behavior, halts, partial fills and transitions require separate paper validation. Research archives must contain historical calendar and critical-event coverage and any contemporaneous AI decisions used in a comparison.

Unit and mocked-broker tests verify mechanics. The new timeframe variants, structure exits and filter sensitivities are experimental. No profitability or paper rollout decision follows from the current sample.
