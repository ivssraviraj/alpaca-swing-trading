# Alpaca price-action swing trading

The engine scans liquid US stocks for independently confirmed long setups. The
default research mode uses price action and deterministic risk checks. Optional
AI risk review and the original mandatory-approval baseline are configurable.
Authorized Alpaca paper brackets and broker reconciliation share the same risk
rules. See [STRATEGY.md](STRATEGY.md) and [BACKTEST_REPORT.md](BACKTEST_REPORT.md)
for the implementation and evidence.

## Local setup

Use Python **3.12**. The pre-existing `.venv` is Python 3.9 and was preserved.
The implementation was tested in `.venv312`.

```bash
python3.12 -m venv .venv312
source .venv312/bin/activate
pip install -r requirements.lock
pip install --no-deps -e .
cp .env.example .env
# Edit .env privately; never paste secret values into chat or commit them.
python -m trading_bot validate-config
python -m pytest
```

`requirements.lock` pins the runtime and developer packages used in validation.
`pip install -e ".[dev]"` is also supported but may select newer dependency versions.
On a fresh runner the application retrieves required history; caches are optional
optimizations, not prerequisites for correctness.

## Commands

| Command | Behavior |
|---|---|
| `python -m trading_bot test` | Offline pytest suite; no credentials required |
| `python -m trading_bot validate-config` | Validate settings without printing secrets |
| `python -m trading_bot check-alpaca` | Read-only paper account, clock, intraday and daily bars |
| `python -m trading_bot check-ai` | One small billed structured-output API check; no trade authority |
| `python -m trading_bot observe` | Reconcile and scan; never submit/cancel orders |
| `python -m trading_bot paper-dry-run` | Full evaluation and risk proposals; never mutate broker orders |
| `python -m trading_bot paper-execute` | Explicitly gated paper entries and exit management |
| `python -m trading_bot weekly-report` | Write local report; webhook only on Saturday in New York |
| `python -m trading_bot replay --days 100` | Historical data retrieval and chronological research; no orders |

Run a two-variant support-bounce replay with scheduled scans. Both variants reuse
the same bars and settings and differ only in the relative-strength gate.

```bash
python -m trading_bot replay --compare-support-bounce-rs --days 60 \
  --symbols AAPL JPM MSFT NVDA --archive /path/to/historical-evidence.json
```

Pass `--fixture` for an offline run. For a technical sensitivity test without
historical earnings coverage, set `REQUIRE_EVENT_CALENDAR=false` for that replay
command. The report `support_bounce_rs_comparison.json` includes both variants and
their P&L difference.

Run the complete offline fixture research without secrets:

```bash
python -m trading_bot replay --fixture tests/fixtures/market.json --archive tests/fixtures/events.json
python -m trading_bot replay --fixture tests/fixtures/market.json --strategy ai
python -m trading_bot replay --fixture tests/fixtures/market.json --archive tests/fixtures/events.json --price-action-matrix --every-bar
python -m scripts.benchmark_scan
```

The fixture is explicitly synthetic, including its calendar. Its engineered winner
and loser test mechanics, not an investment hypothesis. The AI command reports
`UNAVAILABLE` when no archived contemporaneous decisions exist. It never substitutes
bullish rules for an AI decision.

## Screen stocks for the swing universe

Run this standalone, read-only screen from the repository root:

```bash
python3 -m scripts.screen_swing_universe
python3 -m scripts.screen_swing_universe --reference /path/to/security_reference.csv
```

The script reads Alpaca credentials and `DAILY_DATA_FEED` from the environment or local
`.env`. It screens active, tradable assets on supported U.S. exchanges for
60 consecutive completed daily bars, a latest close of at least $5, and a
20-session median dollar volume of at least $10 million. Dollar volume is
daily close times volume from the chosen feed. IEX coverage is narrower than
SIP. Select `--feed sip` if your entitlement supports it. The last session is
eligible 15 minutes after the calendar close.

The reference CSV needs `symbol,security_type,domicile,market_cap_usd,as_of`.
Use Alpaca-format symbols, `CS` or `COMMON_STOCK` for classified eligible
common shares, `US` for U.S. domicile, and an ISO date within seven calendar
days of the screened session. The reference source must classify ADRs, funds
and pre-merger SPACs separately from eligible common shares. Market cap must
be at least $1 billion. With a reference, missing, incomplete or stale rows
are counted and skipped before requesting bars. Only rows marked `confirmed` in
`reports/swing_universe.json` passed all gates. Without a reference, the
report can include funds and other instruments under `reference_unverified`.

## Safe defaults and activation

`PAPER_ORDERS_ENABLED=false`, `AI_ENABLED=false`, `SHEETS_ENABLED=false`; no
notification destination is assumed. `paper-execute` needs every documented gate,
an available earnings calendar, the configured research mode,
fresh data/quotes, isolated ownership, sufficient risk capacity, and persistent state.
`PAPER_ONLY_ACK` never authorizes live trading. The only supported broker endpoint
is `https://paper-api.alpaca.markets`; no live fallback exists.

Use `KILL_SWITCH=true` to freeze entries **while keeping execution mode and its
credentials enabled for exit management**. Turning execution off makes every mode
read-only; existing broker GTC exits remain hosted at Alpaca, but the application
cannot repair or time-exit positions in read-only mode. See [OPERATIONS.md](OPERATIONS.md).

## Preferred scheduler: Cloudflare

Use **Cloudflare Workers Cron + D1** to dispatch the scanner on GitHub Actions.
The [setup and cutover guide](infra/scheduler/README.md) covers the free account,
credentials, two consecutive weekend dummy slots, and then `observe` activation.
The Worker ships disabled in `probe` mode; deployment and the live test are still
pending. Native scanning remains the temporary fallback until explicit cutover.
The Saturday report stays on GitHub cron. Durable duplicate/stale-slot guards remain
in the engine; Cloudflare does not eliminate GitHub API or runner-queue delays.

## Scope and limits

The scanner starts with the 538 reviewed stocks in
[universe_constants.py](trading_bot/universe_constants.py). It checks Alpaca
eligibility and daily liquidity once per session, then monitors up to
`UNIVERSE_SIZE` candidates (100 by default). The 140 ETPs are listed separately
for future review. Market and sector ETFs still provide context, and existing
positions remain managed independently of the candidate list. IEX data covers
a more limited market than SIP. Historical replay uses today's stock cohort
and can have survivorship bias.

Debug logging is enabled by default across workflows. Actions run summaries show the
scan funnel and rejection reasons; the audit artifact includes `runtime.jsonl` and
per-symbol `scan_diagnostics.json`. See [debugging a workflow run](OPERATIONS.md#debugging-a-workflow-run)
for interpreting overlapping checks, fixing sector mappings, and reducing verbosity later.

Alpaca news supplies timestamped excerpts. Optional Finnhub calendars require your
entitlement; no consensus, exact release chronology, SEC filing access, or analyst
revision is invented. Historical AI evaluation needs forward-captured records.
GitHub Actions is best-effort, not continuous monitoring; partial-fill recovery,
cancellation races, and broker outages remain important external acceptance tests.

## Documentation

- [ARCHITECTURE.md](ARCHITECTURE.md): module boundaries, state, audit schema
- [FUTURE_ENHANCEMENTS.md](FUTURE_ENHANCEMENTS.md): prioritized quantitative engine roadmap, research validation, data efficiency, and staged Sheets/ChatGPT research
- [STRATEGY.md](STRATEGY.md): seven price-action setups, research modes, costs and risk limits
- [CONFIGURATION.md](CONFIGURATION.md): every environment variable and default
- [OPERATIONS.md](OPERATIONS.md): ownership, failures, recovery, notification policy
- [BACKTEST_REPORT.md](BACKTEST_REPORT.md): executed research and limitations
- [TEST_REPORT.md](TEST_REPORT.md): commands and actual validation results
- [DEPLOYMENT.md](DEPLOYMENT.md): one commit/push and post-push checks
- [Cloudflare scheduler](infra/scheduler/README.md): preferred clock, free setup, dummy verification and observe cutover
- [ACCEPTANCE.md](ACCEPTANCE.md): implemented, externally blocked, and deferred items

The original `strategy.py`, `replay.py`, and `data_audit.py` remain available for
legacy research and regression tests. `engine.py --mode ...` is a compatibility
wrapper for the new CLI; its old technical-only order path is removed. The old
low-level replay's optional calendar-day behavior is preserved for comparison;
the supported application replay and execution default to **15 trading sessions**.
