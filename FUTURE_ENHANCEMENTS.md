# Future enhancements

This roadmap separates proposed work from current behavior. It covers the
[Sheets research workflow](#sheets-watchlist-and-staged-ai-research) and the
[quantitative engine roadmap](#quantitative-swing-trading-engine-roadmap).

## After-hours position monitoring and exits

Status: deferred pending provider access. Verify that the workflow credentials
can read current SIP quotes in premarket and after-hours and that the overnight
feed provides eligible fresh quotes before restoring automated exit monitoring.
Keep the session, quote freshness, ownership, and order recovery safeguards.
Delayed prices may support monitoring only.

## Sheets watchlist and staged AI research

Status: planned; not implemented. Requested on 2026-11-22.

The user can paste watchlist symbols into Google Sheets, the Python engine can
publish technically qualified candidates, and personal ChatGPT can research those
symbols and return cited findings. Python imports the research, refreshes market
evidence, and optionally uses a smaller API model for structured validation before
its deterministic risk and order-management code makes any broker request.

This is a useful separation of slower research from timely execution. Sheets is a
human-readable exchange surface. The database remains the authority for imported
research revisions, decisions, execution intents, budgets and checkpoints; Alpaca
remains the authority for orders, fills and positions.

GPT-5.4 is the preferred research/review model. It is also the current API default
until the staged design is implemented and validated. GPT-5.4 mini is a candidate
for the later validation stage, not an enabled fallback or an execution agent.
Personal ChatGPT model availability is separate from the API model setting: request
the preferred model where available and record the actual model, or explicitly
record it as undisclosed rather than inferring it from an API model name.

```mermaid
flowchart TD
  U[User adds symbols to Watchlist] --> P[Python normalizes symbols and scans market data]
  P --> Q[Research Queue: candidates and context revisions]
  Q --> C[Personal ChatGPT research using preferred GPT-5.4 where available]
  C --> R[Research Results: cited facts, risks and expiry]
  R --> D[Python imports and validates an immutable research revision]
  D --> F[Refresh technical setup, news, quote and portfolio]
  F --> V[Optional smaller model checks evidence and returns structured verdict]
  V --> G[Python deterministic risk gates and durable order intent]
  G --> B[Existing Alpaca paper executor]
  B --> L[Broker-confirmed fills and status back to Sheets]
  D --> X[Missing, changed or expired evidence: wait or request new research]
  V --> X
```

### Proposed sheet layout and ownership

Use dedicated new tabs in the user's chosen spreadsheet; preserve existing
portfolio tabs and the current `Alpaca Paper Fills` ledger. Confirm the destination,
tab names and available read/write permissions during implementation.

| Tab | Writer | Purpose and minimum fields |
|---|---|---|
| `Watchlist` | User | Stable watch ID, symbol, enabled flag, priority, question/research intent; never order instructions |
| `Research Queue` | Python | Request ID, symbol, origin (watchlist/scanner), context revision/hash, requested-at UTC, setup snapshot, research questions, status |
| `Research Results` | ChatGPT or user-assisted import | Request ID, report ID/revision, schema version, symbol, research-as-of UTC, valid-until UTC, source references, cited facts, thesis, contradictions, upcoming events, missing information, invalidation conditions, model/provenance, completion marker |
| `Engine Status` | Python | Request/report IDs, import disposition, rejection reason, fresh signal ID, decision, intent/order ID when present; research status is separate from execution status |
| `Alpaca Paper Fills` | Existing Python reporter | Existing confirmed-fill schema, unchanged; a proposed order never appears as a fill |

Represent source evidence as structured records containing URL, publisher, title,
publication/update time when available, capture time, relevant excerpt and the
fact it supports. For larger reports, keep a canonical payload in durable storage
and put its reference/hash in the sheet. A narrative recommendation or numeric
confidence by itself is insufficient. Do not store secrets in any tab.

### Import, freshness and execution contract

1. Normalize and validate watchlist symbols against supported tradable assets.
   Deduplicate work by symbol and material research context; multiple technical
   setups can reference one research report without forcing another research run.
2. Assign stable IDs and revisions; never identify work by sheet row number.
   Import only explicitly completed reports with a valid schema and matching
   request, symbol and revision. Read back a consistent revision/content hash;
   incomplete writes, conflicting edits or concurrent changes require retry or
   rejection. Finalized report edits create a new revision and invalidate any
   downstream decision bound to the previous revision.
3. Treat sheet content and research as untrusted evidence. Verify source identity,
   timestamps, symbol/entity and cited facts against captured source material.
   Unsupported claims, missing sources, instructions embedded in news, and
   unresolved material contradictions prevent a positive verdict. Use RAW writes
   and do not execute sheet formulas, URLs or free-text commands as instructions.
4. Separate research validity from signal validity. Research can take minutes or
   hours; the original 15-minute technical signal will often expire. A valid thesis
   must be paired with a newly computed setup and fresh quote before entry.
   Research TTL depends on the catalyst and session; material news or an earnings
   release invalidates it immediately. A completed research row never revives an
   expired trade approval or authorizes an order by itself.
5. Before any small-model call, check position ownership, pending entries, available
   slots, calendar restrictions and other cheap deterministic exclusions. Send only
   the relevant verified research, fresh candidate, new/contradictory evidence and
   required schema. The smaller model returns APPROVE, REJECT or UNCERTAIN with
   evidence bindings; it cannot invent missing evidence or access broker credentials.
6. Bind the result to the report revision, fresh candidate and evidence hashes,
   model, prompt/schema version and expiration. New contradictory evidence requires
   renewed research or rejection; a smaller model cannot erase an unresolved risk
   merely to convert an UNCERTAIN or REJECT result into APPROVE.
7. Python performs all final sizing, spread, freshness, earnings, exposure, sector,
   correlation, cash and ownership checks. Only the existing paper executor can
   submit an order, under the existing activation gates and database writer lock.
   Repeated sheet reads cannot duplicate broker intents or fills.
8. Record request/report revisions and import outcomes in the database before
   acknowledging them in Sheets. Use a durable reporting outbox and stable keys
   to recover a crash between database commit and sheet acknowledgement. Sheets
   provides no transactional order queue; a spreadsheet status is not the broker
   submission checkpoint. Research/Sheets failures block dependent new entries
   while owned-position protection and exit management continue independently.

### Personal ChatGPT handoff and automation limits

Phase one is explicitly user-invoked: open the research queue in personal ChatGPT,
request research, then use a supported Sheets write action or paste the structured
result into the designated results tab. The Python importer does not need a timed
ChatGPT response or assume that changing a cell triggers research automatically.

Connected-app reads, writes, background runs and approvals depend on the actual
ChatGPT plan, interface, app and account permissions. Verify a complete read,
research and write-back round trip before scheduling anything. Do not assume a
Plus subscription supplies an unattended worker or the exact API model requested.
There is no browser-scraping/session-cookie automation of personal ChatGPT.

For later unattended research, use a supported connected-app/task workflow only
after its capabilities are demonstrated, or implement an explicit API research
worker using GPT-5.4. An API worker needs a real news/retrieval source or supported
search tools: the current AIService has no browsing tools. API research and
validation have separate token/cost budgets; ChatGPT subscription usage is tracked
separately. Provider sharing allowances are conditional billing benefits, never a
reason to remove local cost controls, and do not cover every tool charge.

### Implementation phases and acceptance criteria

1. **Watchlist and queue, observation only.** Add a separate opt-in Sheets input
   adapter; import the user's symbols and publish deduplicated candidate requests.
   Preserve all existing sheet data. Validate schema, symbol errors, RAW writes,
   row moves, repeated polls, pagination and access failures with fixtures first.
2. **Research handoff, dry-run only.** Implement the report schema, revisioned
   importer, source verification, durable journal and acknowledgements. Demonstrate
   a user-invoked personal ChatGPT round trip. Reject stale, future-dated, wrong-symbol,
   unsupported, partial and edited reports; prove the dry run creates no orders.
3. **Smaller-model comparison.** Compare GPT-5.4 mini against preferred GPT-5.4 on
   the same fixed, independently reviewed evidence packages. Measure unsupported
   claim rate, missed risk/contradiction rate, false approvals, abstentions, JSON
   validity, total tokens including reasoning, latency and paid-equivalent cost.
   Define acceptance thresholds before evaluation; do not equate agreement between
   models or a short profitable backtest with factual accuracy.
4. **Guarded paper integration.** Enable consumption only after the importer and
   model comparison pass and the existing paper activation/recovery requirements
   are met. Test duplicate reports, ambiguous order responses, database crashes,
   sheet outages, model failures and research changes between validation and
   submission. No automatic downgrade or no-research bypass on failure.

The future adapter must have its own activation control. Existing `SHEETS_ENABLED`
continues to mean confirmed-fill reporting only. This roadmap does not add watchlist
imports, research writes, a smaller-model fallback, a ChatGPT schedule, or an
execution path to the running application.

### References checked

- [GPT-5.4 model, structured outputs and pricing](https://developers.openai.com/api/docs/models/gpt-5.4)
- [Connected apps in ChatGPT and capability/permission differences](https://help.openai.com/en/articles/11487775-connected-apps-in-chatgpt)
- [Reasoning tokens and output limits](https://developers.openai.com/api/docs/guides/reasoning)
- [Data-sharing allowance scope and exclusions](https://help.openai.com/en/articles/10306912-sharing-feedback-evals-and-api-data-with-openai)

## Quantitative swing trading engine roadmap

Status: proposed future scope; added 2026-12-03. Source: the supplied
`quantitative-swing-trading-engine.md`, **Quantitative Swing Trading Engine**,
dated December 3, 2026, sections 1–18. Its architecture observations and research
proposals are planning inputs, not instructions to execute a rewrite, migrate the
database, change trading settings, or enable orders.

The proposed objective is an efficient, explainable, long-only stock/ETF engine
using $25,000 research capital. The 30% annual net portfolio return objective
($7,500 before personal taxes) is an unvalidated research target. Evaluate returns
after trading and operating costs; do not increase risk or force trades to reach
that target. The proposed 4–5 concurrent positions remain subject to portfolio
limits and available opportunities.

### Existing foundation and design differences

Reuse the current implementation before adding another engine. The supplied
document describes an earlier architecture snapshot; these distinctions determine
the actual remaining scope:

| Area | Current repository behavior | Remaining enhancement / decision |
|---|---|---|
| Candle storage | `state.py` has compressed, symbol-scoped `bar_cache` reads; `providers.py` refreshes intraday data incrementally | Measure remaining transfer and compare bounded caches with separating rebuildable candles from transactional state |
| Audit export | `Store.export()` exports committed events inserted through that store instance | Add restart-safe delivery/backfill and retention; this is not yet a durable export outbox |
| Universe | Static-symbol configuration and daily cached liquidity selection exist; an uncached build still retrieves the asset catalog | Add maintained universe versions and a separate daily technical watchlist |
| Signals and replay | Nine technical setups, chronological simulation, shared risk checks and cost comparisons exist | Extend the existing research path for the proposed universe, timeframes, exits and validation |
| AI review | Paper execution requires evidence-bound AI approval; technical-only research is supported | Study a rule-based baseline separately; decide the AI/news layer's role before any execution-policy change |
| Exits | Initial ATR-derived stop, fixed target and 15-session default holding limit; trailing replacement is deferred | Research monotonic ATR trailing stops and dynamic holding reassessment, then validate broker integration |
| Portfolio limits | Four positions, $3,000 order cap and 12% position exposure by default, plus aggregate/sector/correlation gates | Treat the source's $5,000 illustrative position and 4–5 positions as research assumptions, not new defaults |

Implementation references: [universe](trading_bot/universe.py),
[market data](trading_bot/providers.py), [state and export](trading_bot/state.py),
[replay](trading_bot/research.py), [settings](trading_bot/config.py), and
[current strategy](STRATEGY.md). Existing cache/export regression coverage is in
[test_database_transfer.py](tests/test_database_transfer.py); local coverage does
not establish measured production savings or external-service readiness.

### Priorities and dependencies

P0 establishes evidence and architecture choices; P1 develops and validates the
rule-based research engine; P2 covers conditional follow-on work. These are proposed
priorities, not delivery dates or claims that the features are implemented.

| ID | Priority | Enhancement | Completion evidence |
|---|---|---|---|
| QE-01 | P0 | Evaluate reuse and framework fit | Capability/cost matrix and a small representative replay; document keep/adapt/replace decisions |
| QE-02 | P0 | Versioned static universe and daily technical watchlist | Reproducible session watchlist, membership history, expiry policy and independent position monitoring |
| QE-03 | P0 | Bounded market data, storage and reporting | Measured request/transfer/runtime baseline, reduced repeat traffic and restart-safe export recovery |
| QE-04 | P1 | Objective breakout/pullback rules and monitoring experiments | Frozen rule definitions and controlled comparisons against existing setups |
| QE-05 | P1 | Statistical movement-potential estimates without ML | Out-of-sample conditional outcomes with uncertainty and explicit insufficient-data results |
| QE-06 | P1 | ATR trailing exits and holding reassessment | Conservative replay results followed by broker cancel/replace and recovery acceptance |
| QE-07 | P0 → P1 | Reproducible replay and independent validation | Initial pilot followed by untouched stock/time cohorts and realistic portfolio results |
| QE-08 | P1 | Portfolio risk and deployment acceptance | Predeclared risk/cost thresholds, operational checks and forward paper evidence |
| QE-09 | P2 | External recommendation benchmarks | Timestamped, complete recommendation history evaluated after subscription and execution costs |
| QE-10 | P2 | Optional ML and staged AI research | Incremental unseen-data benefit over the frozen rule-based baseline |

QE-01 and the data/experiment contract in QE-07 precede a major implementation
choice. QE-02 and QE-03 provide inputs for QE-04–QE-06. QE-08 gates deployment;
QE-09 and QE-10 are optional and do not block the baseline research.

### QE-01 — Reuse and framework evaluation

- Compare extending `trading_bot/research.py` with the source's preliminary leads:
  LEAN, VectorBT, Backtrader and Backtesting.py. Freqtrade is an architecture
  reference to assess for fit, not a presumed US-equity execution replacement.
  TradingView and recommendation services belong in a separate tools/data comparison.
- Verify current maintenance, licensing, data entitlements, cost, multi-symbol
  portfolio accounting, Alpaca adapter needs, multi-timeframe support and custom
  exit behavior during that research. The supplied shortlist is not a verified
  capability comparison or a platform selection.
- Run one representative breakout/pullback replay with daily selection, costs,
  gaps and overlapping positions. Record data conversion and adapter effort as
  well as runtime. Preserve useful signal/risk interfaces and execution recovery.

Acceptance: a documented choice backed by the representative experiment. A faster
backtest or a mature framework alone is not evidence of a profitable strategy.

### QE-02 — Static universe and daily watchlist

- Maintain an explicit versioned stock/ETF universe, with monthly review and
  effective-dated additions/removals. Approximately 1,000 stocks and 30–50 liquid
  ETFs are planning sizes, not required counts. Research $1B/$2B/$5B stock market-cap
  thresholds using a timestamped fundamentals source; apply separate ETF criteria.
- Track symbol changes, mergers, delistings and corporate actions. Historical
  eligibility must use membership and information available at the replay date;
  today's static list cannot establish survivorship-free historical performance.
- Screen once per session using completed daily data: objective trend/pivots,
  SMA20/SMA50, dollar liquidity, ATR percentage, relative strength, momentum and
  volume. Approximately 60 daily bars is an initial baseline; each indicator's
  warm-up determines the actual requirement. RSI and ranking weights are hypotheses.
- Persist up to 100 qualifying candidates with universe/rule versions, input-data
  cutoff, feature values, rank, setup context, creation time, intended session and
  expiry. Publish the snapshot atomically and reuse it for intraday entry checks.
  Define an explicit missing/stale-watchlist policy that defers dependent entries.
- Compare a fixed 100-stock list with daily selection from the larger universe.
  Test limited retention of still-valid setups to reduce rank-cutoff churn. A
  candidate is not an entry signal, and removed candidates do not end monitoring
  of open positions or pending orders. Recheck current entry tradability.

Acceptance: repeatable watchlists from identical inputs; one successful broad
screen per intended session under retries; expired/partial snapshots cannot enable
entries; all owned positions remain in the protection/exit path.

### QE-03 — Data, storage and operating-cost efficiency

- Measure API calls, returned bars/bytes, database reads/writes and transfer,
  cache hits, export size, runtime and provider failures by run and query family.
  Compare cold starts and repeated intraday runs at 100- and 1,000-stock scale.
  Source-reported Neon usage is historical context, not a current measurement or
  proof of which query caused the transfer.
- Fetch daily screening data in batches; persist compact screening outputs and
  fetch deeper intraday history only where needed. Five or six recent candles
  are only a lightweight check, not a replacement for indicator warm-up. Compare
  the proposed 260 fifteen-minute bars for selected candidates with actual needs.
- Evaluate memory/bounded temporary files for run-local data and versioned Parquet
  or object storage for reusable research datasets. Cross-run caching on ephemeral
  GitHub runners needs explicit persistence, expiry, feed and adjustment metadata.
  Retain the current symbol-scoped cache until measurements justify an alternative.
- Separate verbose diagnostics from essential business audit events. Extend
  per-run exports with a durable outbox/checkpoint, stable event IDs, idempotent
  delivery, compressed archives and a recovery/backfill path for a crash before
  artifact publication. Define retention and restore requirements for each class.
- Keep intents, ownership, fills, cost basis, locks, budgets and delivery
  checkpoints transactional. Sheets remains a reporting/research exchange surface.
  Evaluate database migration separately, after backup, restore verification and
  broker reconciliation; replacing a provider alone does not remove excess traffic.

Acceptance: before/after measurements for the same workload, bounded transfer
growth, complete recoverable business records and preserved duplicate prevention.
Choose cost/latency budgets from the baseline before judging the change.

### QE-04 — Deterministic entries and monitoring cadence

- Specify higher highs/lows, confirmed pivots, resistance/support windows,
  breakout buffers, pullback depth, volume confirmation and trend invalidation
  mathematically. A pivot becomes usable only after its confirmation bars arrive.
- Compare breakout, pullback and a combined strategy against the existing setups.
  Resolve duplicate signals for one symbol and correlated simultaneous entries;
  record why a candidate was selected, rejected or deferred.
- Evaluate 15-minute, 30-minute, hourly and daily entry checks using the same
  underlying fine-grained data where available. Distinguish scan frequency from
  signal candle timeframe: the existing signals use five-minute bars. Explicitly
  define session alignment, partial bars, completion delay, signal TTL and warm-up.
- Require an entry trigger, acceptable price range, invalidation level and net
  reward/risk at the executable price. Recover missed bars for state reconstruction
  without submitting an expired signal. Position protection runs independently of
  the chosen entry cadence.

Acceptance: shared capital/risk/cost assumptions across comparisons, reproducible
decisions without future information, and reports of missed setups, price
deterioration, false breakouts, drawdown and operating cost as well as returns.

### QE-05 — Movement potential without machine learning

- Combine price structure, ATR context and historical comparable-setup outcomes.
  ATR describes volatility; it does not independently predict direction.
- Estimate outcomes over 5/10/20 trading sessions for illustrative +3%/+5%/+10%
  and −3%/−5% moves. Separately label horizon returns, maximum favorable/adverse
  excursions and the probability of hitting a favorable threshold before a stop.
  Define censoring, gaps and ambiguous intrabar ordering for those labels.
- Report sample counts, uncertainty, holding distributions and net expectancy.
  Account for overlapping observations and common market exposure. Sparse groups
  return insufficient evidence rather than a precise-looking probability.
- Fit outcome tables on development data only, then evaluate probability
  calibration and decision benefit on unseen data. Favorable excursion is not
  realizable profit; a 75th-percentile excursion is not a 75% success probability.

Acceptance: every estimate identifies its setup, observation window, dataset
version and sample support; simulated realized returns validate any entry filter
derived from it. Analyst valuation targets remain a separate longer-horizon input.

### QE-06 — ATR trailing stops and dynamic holding periods

- Test ATR multipliers 1.5/2.0/2.5/3.0 with explicit ATR timeframe, high-water-mark
  convention, update cadence and tick rounding. For a long position, research
  `new_stop = max(previous_stop, highest_price_since_entry - multiplier * ATR)`;
  increasing volatility must not lower an established stop.
- Compare fixed targets, trailing exits and combinations under identical entries.
  Model when a revised stop becomes effective; do not use a bar's high to ratchet
  a stop and assume a favorable high/low sequence inside that same bar.
- Compare the current 15-session holding policy with reassessment at 5/10/15/20
  sessions based on progress, trend validity, expected return and switching costs.
  Longer holds are a research option; protective/event exits remain independent.
- Before paper integration, define a broker-supported replacement state machine
  for stop/target interaction, partial fills, filled-during-replacement races,
  rejection, timeout, restart and quantity changes. Establish how protection is
  retained or recovered and verify actual broker behavior.

Acceptance: robust unseen-data exit results and demonstrated recovery/protection
behavior. This proposal does not enable trailing replacement or remove the current
holding limit. Stops still cannot guarantee their execution price across gaps.

### QE-07 — Replay, reproducibility and validation

- Begin with a broker-free 100-stock, 60-trading-session pilot using $25,000
  virtual capital. Supply additional earlier history for indicators such as SMA50.
  If warm-up consumes part of the 60 sessions, report the shorter scored window.
  The pilot validates mechanics, not annual profitability.
- Reuse datasets locally and replay chronologically with an explicit simulated
  clock. Version data, feed, adjustments, universe membership, code, rules,
  configuration and experiment results; archive missing-data and exclusion reasons.
- Model next-available execution, spreads, slippage, fees, gaps, exchange calendars,
  cash constraints, liquidity, corporate actions and end-of-test open positions.
  Identify remaining simulator limits, including partial fills and dividends,
  rather than assuming the existing replay already covers them.
- Separate Group A development from a frozen 100-stock Group B validation cohort,
  plus unseen time periods and a final holdout/walk-forward evaluation. Represent
  sectors and liquidity ranges using information available at the cohort cutoff.
  Any validation set used for retuning becomes development data.
- Additional engineering proposal: register experiments and selection criteria
  before running parameter comparisons; keep rejected trials as well as winners.
  Prevent overlapping outcome windows from leaking across validation boundaries
  using a documented purge/embargo policy appropriate to the longest outcome window.
  Use parameter sensitivity and time-block resampling to assess fragility rather
  than treating trades in the same market period as independent observations.

Acceptance: deterministic replay with no production writes or broker orders,
matched-input baseline comparisons, chronological leakage checks and multiple
market regimes beyond the pilot. Report total-return SPY/QQQ, cash and simple
momentum comparisons where suitable data exists; mark unavailable benchmarks.

### QE-08 — Risk limits, metrics and deployment gates

- Preserve shared deterministic sizing, cash, exposure, sector and correlation
  checks. Evaluate portfolio outcomes with concurrent positions and pending-order
  reservations, not just isolated trade returns. Specify drawdown tolerance and
  position-risk budgets before choosing a winning strategy.
- Report net portfolio return, drawdown, Sharpe/Sortino, profit factor, expectancy,
  win rate/payoff distribution, holding time, turnover, capital utilization,
  sample size, execution costs, infrastructure costs and failure rates. Separate
  trading performance from allocated operating expenses and show both.
- Additional engineering proposals: test entry pauses/recovery after a drawdown
  breach, data-quality failures and execution incidents; stress correlated gaps
  and degraded liquidity. Evaluate regime filters through controlled comparisons
  with the existing regime behavior, not unexplained adaptive parameter changes.
- Predeclare numerical thresholds for risk, evidence sufficiency, benchmark
  comparison, slippage sensitivity, cost and runtime. The source leaves these
  unresolved; this roadmap does not invent acceptance values from the 30% target.
- Progress through offline replay, untouched validation, forward observation and
  explicitly gated paper execution. Compare research and runtime decisions on
  identical timestamped inputs; verify reconciliation, recovery, stale-data
  handling and restart behavior. Retain the existing paper-only boundary and
  [external acceptance requirements](ACCEPTANCE.md).

Acceptance: a versioned go/no-go report with measured thresholds and remaining
limitations. Short-period annualization or a profitable synthetic fixture cannot
serve as the deployment criterion.

### QE-09 — External recommendations as independent benchmarks

Research Zacks and other candidate services for original publication timestamps,
entry/stop/target detail, horizon, complete losing and withdrawn calls, revisions,
historical access, licensing and programmatic availability. These capabilities
have not been verified by this roadmap update.

Archive recommendations as originally available and simulate a separate portfolio
under the same cash, risk, holding and cost rules as the internal strategy. Include
subscription costs and publication-to-action delay. Compare standalone use and
incremental screening value; do not infer a swing-trading edge from long-horizon
ratings or retrospective lists. Acceptance requires auditable unseen-period
results; unavailable complete history is an explicit evidence gap.

### QE-10 — Conditional ML and AI extensions

Machine learning remains outside the proposed quantitative V1. Only consider a
separate ML ranker or outcome model after a reproducible rule-based baseline and
adequate point-in-time data exist. Require unseen-data improvement after added
cost, calibration/drift monitoring, versioning and a defined fallback policy.

The existing [Sheets and staged research proposal](#sheets-watchlist-and-staged-ai-research)
remains complementary. Compare its verified research/news layer with the technical
baseline using contemporaneous evidence. AI research and structured review are
distinct from ML price prediction. The role of AI approval in any redesigned
execution path remains an explicit policy decision; this roadmap creates no
automatic bypass, fallback model or new broker authority.
