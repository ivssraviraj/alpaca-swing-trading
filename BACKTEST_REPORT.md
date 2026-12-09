# Price Action Engine replay — December 6, 2026

## Baseline and inputs

The preserved pre-change revision is `a7956f1ca0a71e645057da214b4a984af33057e7`. Before editing the scanner, its original bundled fixture produced two entries and two closes, 50% wins, $7.56 net realized P&L and 0.02882% maximum bar-snapshot drawdown on $25,000. The earlier November 22 report remains available at the baseline revision. The fixture contains engineered outcomes and a synthetic calendar. Its daily bars also omit the previous exchange session and include a weekday market holiday, so the stricter Price Action Engine rejects its daily history. The new test suite supplies separate exchange-aligned fixtures for execution, multi-timeframe and support-bounce mechanics.

The market sample contains six stocks (AAPL, MSFT, NVDA, AMD, JPM and XOM) and three benchmark-only ETFs (SPY, QQQ and IWM). Alpaca returned 13,716 regular-session five-minute bars and 1,170 daily bars on split-adjusted IEX. Intraday warmup begins November 6. Daily warmup begins June 1. Date ranges are New York dates with right boundaries excluded. Portfolios reset to $25,000 for development (November 9–25), validation (November 25–December 2), and chronological holdout (December 2–5). The configurations were fixed for the matrix. This short holdout is a mechanics and data-coverage check. It does not validate an edge across regimes.

The simulations use nominal 15-minute scan slots at minutes 03, 18, 33 and 48, with a modeled quote and earliest subsequent available five-minute open. The matrix uses 10 bps modeled slippage per side and a 5 bps round-trip spread, plus the existing portfolio sizing and portfolio gates. The legacy row uses the preserved scanner and legacy exit simulation. It represents a technical comparison to the previous scanner. Historical mandatory AI and optional AI-risk-filter comparisons need matched, contemporaneous evidence packages. No historical AI decision was reconstructed. SPY is independent buy-and-hold over each same bar span, without dividends.

Twenty-five authentic, deduplicated Finnhub calendar snapshots were usable as timestamped inputs. They covered parts of only five market sessions with potential fill slots. Each simulation used only the active coverage window and retained the required calendar gate. The archive contains no relevant symbol events for this subset. Tradability was not independently reconstructed at each historical timestamp and sector labels use the current mapping. Entry fills, after-hours gaps and stop/target ordering are approximated from OHLCV. Simulated management exits can run at bar opens. Broker execution is driven by invocations and actual liquidity.

## Market results

[BACKTEST_MATRIX.csv](BACKTEST_MATRIX.csv) contains 141 runs across the three
periods, with an individual row for every applicable setup/timeframe, portfolio
and sensitivity. It includes net P&L, capital utilization, marks, expectancy,
rejected attempts by reason, exits and results by market regime.
Development and validation produced zero fills in all matrix variants. SPY
returned −3.103% in development and +5.120% in validation. The holdout results
below describe simulated portfolios with only three sessions of history.

| Combined portfolio | Plans across all phases | Holdout fills / closes | Holdout net P&L | Holdout return | Holdout max drawdown |
|---|---:|---:|---:|---:|---:|
| Legacy technical | 5 | 0 / 0 | $0.00 | 0.000% | 0.000% |
| Daily only | 5 | 0 / 0 | $0.00 | 0.000% | 0.000% |
| Hourly | 6 | 0 / 0 | $0.00 | 0.000% | 0.000% |
| 15-minute | 27 | 1 / 1 | -$228.28 | -0.913% | 0.913% |
| Five-minute (default) | 29 | 2 / 2 | -$317.75 | -1.271% | 1.282% |
| Hourly + 15-minute | 17 | 1 / 1 | -$228.28 | -0.913% | 0.913% |
| SPY buy-and-hold | — | — | — | −1.327% | — |

The five-minute portfolio's two completed trades were support bounces, both
losses. The 15-minute and hourly-plus-15-minute portfolios each closed one
support-bounce loss. Rounded holdout returns are close to SPY in some rows, but
idle cash and different exposure make this weak evidence about trade quality.
The baseline took no trades. The sample gives no basis to promote a timeframe
or to claim higher returns over the baseline.

### Eligible trade plans by setup and timeframe

Counts below come from isolated setup replays and span all three phases.
Repeated observations of a symbol can count separately. A plan still needs to
pass the quote, calendar, portfolio and fill gates.

| Isolated setup | Daily | 1 hour | 15 minutes | 5 minutes | 1 hour + 15 minutes |
|---|---:|---:|---:|---:|---:|
| Support bounce | 1 | 2 | 9 | 9 | 5 |
| Breakout | 2 | 2 | 4 | 3 | 2 |
| Breakout retest | 0 | 0 | 7 | 8 | 5 |
| Pullback | 0 | 0 | 0 | 0 | 0 |
| Trend continuation | 1 | 0 | 1 | 1 | 1 |
| Relative strength breakout | 1 | 0 | 1 | 1 | 1 |
| Gap and go | — | 2 | 5 | 7 | 3 |

### Exit and filter sensitivity

| Five-minute variant | Holdout fills / closes | Holdout net P&L |
|---|---:|---:|
| Structural exit | 2 / 2 | -$317.75 |
| Fixed 1.5 ATR / 2R | 3 / 2 | -$139.57 |
| Structural with one ATR minimum | 1 / 1 | -$89.47 |
| Structural with two-close SMA20 breakdown | 3 / 3 | -$30.08 |
| Ten-session maximum hold | 2 / 2 | -$317.75 |
| 9% maximum stop distance | 2 / 2 | -$317.75 |
| 25 bps no-chase cap | 1 / 1 | -$89.47 |
| Ten-symbol shortlist | 2 / 2 | -$317.75 |

The fixed-exit variant finished with one marked open position. The breakout,
retest and trend variants can produce valid plans in this sample, but the fills
do not measure their relative edge. Widening the stop cap added one development
plan that was blocked by the earnings-calendar gate. Widening the shortlist
did not produce more fills. The narrower no-chase cap produced one fewer holdout
fill than the default. The breakdown exit reduced losses in this sample, which
is insufficient to enable it by default. For the default combined scanner,
19 planned entry attempts across development and validation were blocked by
unavailable earnings-calendar coverage. In development, the legacy scanner
logged 552 stop-distance and 260 reward-to-risk first failures. The revised
five-minute scanner logged one stop-distance and 45 reward-to-risk first
failures after pattern evaluation. These failure counts come from different
rule ordering and are not estimates of saved trades.

## Interpreting the November 24 rejection funnel

The supplied 100-symbol review reported 50 stop-distance, 21 reward-to-risk, 28 unmatched-pattern and one missing-bar first failure. The legacy scanner applies uniform stop distance, then net reward-to-risk, before rejecting unmatched patterns. It also applies a second legacy rule to breakouts and pullbacks. The first two counts therefore include symbols that might have failed pattern matching. They do not quantify forgone valid trades. The original 100-symbol bar/quote snapshots were not available for an independent rerun.

The new scanner records pattern results before candidate-specific risk checks. The economic entry cap narrows the entry zone when the configured maximum would reduce modeled net reward below the minimum. Position, sector, correlation, quote and calendar restrictions remain in shared risk. The matrix includes a wider stop cap, narrower no-chase zone and larger shortlist as isolated sensitivities and compares fixed, structural, volatility and breakdown exits plus a ten-session hold. The six-symbol universe and thin calendar coverage provide little evidence on shortlist, sector, correlation or aggregate exposure limits. Holding periods and equity utilization are observable on simulated positions, with insufficient data for meaningful annualized return, Sharpe or Sortino across these phases. Small stop/target samples cannot establish false-breakout or stop-out rates.

## Reproduce

Run the synthetic mechanics and study the full reports using Python 3.12.

```bash
ENTRY_ENGINE=LEGACY python -m trading_bot replay \
  --fixture tests/fixtures/market.json --archive tests/fixtures/events.json

python -m trading_bot replay --fixture tests/fixtures/market.json \
  --archive tests/fixtures/events.json --price-action-matrix --every-bar

DATA_FEED=iex DAILY_DATA_FEED=iex REQUIRE_EVENT_CALENDAR=true python -m trading_bot replay \
  --fixture /tmp/swing-real-bars.json --archive /tmp/swing-real-evidence.json \
  --price-action-matrix --boundaries 2026-11-09 2026-11-25 2026-12-02 2026-12-05
```

The last command uses this machine's temporary copy of the retrieved price sample and timestamped evidence. Provide equivalent `intraday` and `daily` frame dictionaries in the fixture format and real calendar snapshots in the evidence archive for a repeatable study elsewhere. Each experiment writes its summary, trades, and equity curve under `REPORTS_DIR/<period>/<variant>`. `price_action_matrix.json` collects all summaries. A credible follow-up needs longer historical data spanning distinct regimes, point-in-time universe membership, and complete calendar archives. Quote histories and paper fill observations are required to evaluate the impact of entry timing and exits on actual execution.

## Files changed for this delivery

- `.env.example`, `CONFIGURATION.md`, `README.md`, `STRATEGY.md`, `BACKTEST_REPORT.md`, `BACKTEST_MATRIX.csv`
- `scripts/generate_config_reference.py`
- `trading_bot/ai.py`, `calendar.py`, `cli.py`, `config.py`, `entries.py`, `execution.py`, `exits.py`, `models.py`, `pipeline.py`, `providers.py`, `research.py`, `risk.py`, `signals.py`, `structure.py`, `universe.py`
- `tests/helpers.py`, `tests/test_price_action.py`
