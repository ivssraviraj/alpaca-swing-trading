# Price Action Swing Trading Engine

The engine looks for multi-session long trades in liquid US stocks. The live universe builder starts with the reviewed stock list and checks Alpaca asset metadata and liquidity. The optional `REGULAR_ETFS` allowlist admits reviewed standard ETFs in addition to the stock cap. Index and sector ETFs also provide market context. Shorts, margin borrowing, options, leveraged and inverse ETFs, and extended-hours entries are outside the strategy. The objective is net portfolio return with controlled drawdown and efficient use of capital. A scan can finish with zero trades.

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

The three earnings-driven rules (post-earnings momentum, post-earnings drift and earnings reversal) remain in the preserved legacy scanner for event research. The Price Action Engine has no earnings setup or earnings score bonus. The earnings calendar remains an entry and exit risk control. An independent production Earnings Engine is future work.

## Data and structure

The daily structural window excludes the current New York session. Default required warmup is 30 consecutive exchange sessions, with a $5 price floor and $1 million median dollar volume over the preceding 20 daily bars. Zones use up to 60 prior sessions and a 14-session mean true range. A swing pivot needs two bars on both sides, with the neighboring values different from the pivot. Swing prices within 0.30 ATR of a cluster's starting price share a cluster. Zones span 0.15 ATR either side of the cluster median and retain a touch count. Previous-session high and low, classic floor pivots and 20-session range boundaries add levels where an existing zone does not already cover their center.

The SPY, QQQ and IWM 50-session trends determine market regime. All three below their averages classify the regime as hostile and halve the per-trade risk budget. All three above classify it as supportive. Other cases are neutral. Completed weekly closes relative to an eight-week average provide context in the regime audit. Regime does not veto valid setups.

Alpaca supplies one configured split-adjusted feed, IEX by default. Daily and five-minute frames are cached separately by feed. Fifteen-minute and hourly confirmations aggregate those same five-minute inputs, anchored at the regular-session open. The exchange calendar handles DST and early closes. Every five-minute constituent must be present and the candle must be complete plus a 30-second publication grace. The final shorter hourly bucket can complete at the official close. Missing or stale current confirmation or a gap between the last two required candles defers that setup. Starts before 9:45 a.m. ET and the last 25 minutes of a session are outside the entry window. The default intraday signal TTL is 15 minutes from candle close. The scheduled matrix models nominal scans at each 15-minute boundary plus three minutes. [Alpaca historical bars](https://docs.alpaca.markets/us/reference/stockbars)

## Entry rules

Each rule is independent. By default each uses the daily structure and two completed five-minute candles from the current session. The configured confirmation timeframe can be `5Min`, `15Min`, `1Hour`, `1Hour+15Min`, or `1Day`. Hourly context requires the latest completed hourly bar to close at or above its open. The daily-only variant uses the prior session's completed daily bar and levels built before that bar. It is eligible for the first 15 minutes of the next entry window. Gap and go requires intraday data. Volume is measured for liquidity and the signal-to-previous-bar volume ratio is available in the candidate audit. The entry rules below use price confirmation.

| Setup | Confirmation | Invalidation anchor |
|---|---|---|
| Support bounce / range mean reversion | Signal low tests a support zone, with up to 0.25 ATR allowed below it. Close reclaims the zone and clears the preceding high on a bullish candle. Prefer the zone with more recorded touches, then the higher zone. | Lower of the tested zone floor and signal low |
| Resistance breakout | Prior close is at or below the 20-session high and the signal closes above it. | Broken 20-session high |
| Breakout and retest | A recent earlier confirmation close broke the 20-session high. Prior low returned within 0.25 ATR of that level and the prior close held it. A bullish signal closes above the prior high. | Lower of prior low and broken resistance |
| Pullback recovery | Last structural daily close is above the 20-session average, which is above the average ending five sessions earlier. Prior low touched or broke the current average and the bullish signal reclaims it. | Lower of the last two candle lows |
| Trend continuation | Same rising daily structure as pullback. Prior close is at or below the five-session high and the signal closes above it. | Lowest low of the last three structural sessions |
| Relative-strength breakout | Resistance breakout and 20-session return exceeds SPY by more than three percentage points on aligned dates. | Broken 20-session high |
| Gap and go | Session opens at least 2% over prior close. After the first three complete five-minute bars, a bullish candle crosses above the opening-range high from a preceding close at or below it. | Lower of prior low and opening-range high |

A bullish confirmation closes above both its open and the preceding close. The entry reference is the confirmation close. The lower entry bound is 0.2% below reference, rounded to cents. The maximum is the lower of the 0.5% no-chase cap and the economically permissible price, rounded down to cents. The economic cap preserves at least 1.5R after modeled round-trip slippage, spread and fees. A cap below reference rejects the plan. A fresh bid and ask must both be inside the entry zone.

## Risk and exits

Mandatory gates cover price confirmation, available and current required data, valid entry prices and liquidity, an invalidation and positive protective stop, net reward relative to risk, earnings-calendar coverage and blackout, known critical restrictions, spread and quote freshness, portfolio limits, duplicates and broker safety. Trend, relative strength, volume, moving averages, market regime and optional research are used where specified in the rules. The portfolio starts with a virtual $25,000 allocation. Default limits are 0.75% planned risk per trade, 3% aggregate risk, 12% per position, $3,000 hard order notional, 60% aggregate exposure and four positions including pending entries. Sector cap is two. The correlation gate allows fewer than two existing positions correlated at 0.85 or above, based on paired daily returns with at least 30 observations. Unknown sectors share a bucket. Whole-share sizing uses the limit ceiling, available cash, the smallest applicable budget and a 0.5% risk buffer. Overnight gaps can exceed that buffer.

| Initial exit policy | Stop and target |
|---|---|
| `STRUCTURE` | Stop below invalidation by 0.15 daily ATR. Target is the lower of configurable 2R and the nearest overhead resistance zone floor when one exists. |
| `VOLATILITY` | Structural rule with at least one daily ATR between reference and stop. Target uses the structural policy. |
| `FIXED` | Stop 1.5 daily ATR below reference. Target uses configurable 2R without a resistance cap. |

All three enforce the configured 1.5% minimum and 7% maximum reference stop distances. Sizing also checks the stop distance from the actual limit price. The default time exit is 15 exchange sessions after entry. Known earnings within one session can trigger an exit. Optional technical breakdown exits require two completed closes below their respective daily SMA20 values. These discretionary exits coexist with GTC broker-hosted stops and targets. The strategy does not trail stops, loosen them, or move profit targets after entry. Broker recovery checks ownership and terminal order state before replacing protection or closing. Cancellation and replacement are separate broker operations, so discretionary exit and recovery transitions still carry exposure if the process or broker fails between operations. The simulator models gaps through stops at the adverse open and ambiguous intrabar stop/target touches with stop first.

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
