from datetime import timedelta

import pandas as pd
import pytest

from trading_bot.calendar import NY, schedule, session_candles
from trading_bot.entries import MINUTES
from trading_bot.exits import managed_exit
from trading_bot.models import Event
from trading_bot.risk import check_critical_events
from trading_bot.signals import regime, scan
from trading_bot.structure import market_structure

from .helpers import NOW, cfg, environment, frames


def aligned_frames():
    bars, daily = frames()
    sessions = schedule("2026-08-01", "2026-11-09").tail(len(daily))
    daily.index = sessions.index.tz_localize(NY)
    return bars, daily


def settings(tmp_path, **overrides):
    return cfg(
        tmp_path,
        **{
            "entry_engine": "PRICE_ACTION",
            "research_mode": "TECHNICAL_ONLY",
            **overrides,
        },
    )


@pytest.mark.parametrize(
    "case,code",
    [
        ("open", "CANDLE_SESSION_WARMUP"),
        ("incomplete_pair", "CANDLE_INSUFFICIENT_COMPLETED"),
        ("latest_missing", "CANDLE_EXPECTED_CLOSE_MISSING"),
        ("previous_missing", "CANDLE_CONFIRMATION_GAP"),
    ],
)
def test_candle_rejection_reports_code_and_timestamps(tmp_path, case, code):
    bars, daily = aligned_frames()
    now = NOW
    if case == "open":
        now = NOW.replace(hour=14, minute=33)
    elif case == "incomplete_pair":
        bars = bars.tail(1)
    elif case == "latest_missing":
        bars = bars.iloc[:-1]
    else:
        bars = bars.drop(bars.index[-2])
    detail = {}
    options = settings(tmp_path, entry_timeframe="5Min")

    assert not scan(
        "AAPL",
        "Fixture",
        bars,
        daily,
        daily,
        [],
        regime({}, now),
        options,
        now,
        diagnostics=detail,
    )
    assert detail["first_failure"] == code
    check = detail["candle_checks"]["5Min"]
    assert check["code"] == code
    if case == "open":
        assert check["expected_close"] is None
    elif case == "latest_missing":
        assert pd.Timestamp(check["expected_close"]) - pd.Timestamp(
            check["latest_close"]
        ) == timedelta(minutes=5)
    elif case == "previous_missing":
        assert pd.Timestamp(check["latest_close"]) - pd.Timestamp(
            check["previous_close"]
        ) == timedelta(minutes=10)


def test_multiple_setups_qualify_independently(tmp_path):
    bars, daily = aligned_frames()
    now = NOW
    state = regime({"SPY": daily}, now)
    options = settings(tmp_path, exit_policy="FIXED")
    chosen = scan("AAPL", "Fixture", bars, daily, daily, [], state, options, now)
    names = {c.setup for c in chosen}
    assert {"breakout", "trend_continuation"} <= names
    just_breakout = options.model_copy(update={"enabled_setups": ("breakout",)})
    assert [
        c.setup for c in scan("AAPL", "Fixture", bars, daily, daily, [], state, just_breakout, now)
    ] == ["breakout"]
    assert all(c.stop < c.entry_low and c.entry_high < c.target for c in chosen)


@pytest.mark.parametrize("benchmark_change", [-1, 0, 1, None])
def test_support_bounce_uses_range_resistance_and_survives_hostile_market(
    tmp_path, benchmark_change
):
    bars, daily = aligned_frames()
    daily["open"] = daily["close"] = 100
    daily["low"], daily["high"] = 98, 101
    daily.iloc[-1, daily.columns.get_loc("high")] = 108
    bars["open"] = bars["close"] = 98.5
    bars["high"], bars["low"] = 99.0, 98.0
    bars.loc[bars.index[-1], ["close", "high"]] = [99.6, 100.0]
    options = settings(tmp_path, enabled_setups=("support_bounce",))
    state = regime({}, NOW).model_copy(update={"classification": "HOSTILE", "size_multiplier": 0.5})
    candidates = scan("AAPL", "Fixture", bars, daily, daily, [], state, options, NOW)
    assert len(candidates) == 1 and candidates[0].setup == "support_bounce"
    assert candidates[0].stop < 98 < candidates[0].reference < candidates[0].target < 108
    benchmark = daily.copy()
    if benchmark_change is None:
        benchmark = benchmark.iloc[:0]
    else:
        benchmark.iloc[-1, benchmark.columns.get_loc("close")] += benchmark_change
    gated = options.model_copy(update={"support_bounce_require_positive_rs": True})
    diagnostics = {}
    filtered = scan(
        "AAPL", "Fixture", bars, daily, benchmark, [], state, gated, NOW, diagnostics=diagnostics
    )
    passes = benchmark_change == -1
    assert bool(filtered) == passes
    if not passes:
        assert diagnostics["plan_failures"]["support_bounce"] == "relative_strength_not_positive"


def test_structure_ignores_open_daily_bar_and_unconfirmed_pivot():
    _, daily = aligned_frames()
    daily.iloc[-1, daily.columns.get_loc("low")] = 5
    structure = market_structure(daily, NOW)
    assert not any(z.touches > 1 and z.low < 5 < z.high for z in structure.support)
    future = daily.tail(1).copy()
    future.index = pd.DatetimeIndex([pd.Timestamp(NOW).tz_convert(NY).normalize()])
    future.iloc[0, future.columns.get_loc("high")] = 10000
    assert market_structure(pd.concat([daily, future]), NOW) == structure


@pytest.mark.parametrize("day,utc_open", [("2026-11-27", 14), ("2026-07-02", 13)])
def test_session_aggregation_early_close_dst_and_missing_bars(day, utc_open):
    opened, closed = schedule(day, day).iloc[0]
    assert opened.hour == utc_open
    idx = pd.date_range(opened, closed, freq="5min", inclusive="left")
    bars = pd.DataFrame(
        {"open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 1}, index=idx
    )
    for minutes in set(MINUTES.values()):
        candles = session_candles(bars, closed + timedelta(seconds=30), minutes)
        assert candles.index[0] == opened
        assert candles.completed_at.iloc[-1] == closed
        assert int(candles.volume.sum()) == len(idx)
        missing = session_candles(bars.drop(idx[1]), closed, minutes)
        assert (opened if minutes > 5 else idx[1]) not in missing.index
        assert closed not in missing.completed_at.values


def test_current_signal_bar_cannot_confirm_before_publication(tmp_path):
    bars, daily = aligned_frames()
    options = settings(tmp_path, enabled_setups=("breakout",), exit_policy="FIXED")
    state = regime({}, NOW)
    assert not scan(
        "AAPL", "Fixture", bars, daily, daily, [], state, options, NOW - timedelta(seconds=1)
    )
    assert scan("AAPL", "Fixture", bars, daily, daily, [], state, options, NOW)
    assert not scan(
        "AAPL", "Fixture", bars.drop(bars.index[-2]), daily, daily, [], state, options, NOW
    )


def test_registry_blocks_known_risk_independent_of_research(tmp_path):
    path = tmp_path / "restrictions.json"
    event = Event(
        id="verified-1",
        symbol="AAPL",
        kind="critical_adverse",
        event_at=NOW,
        known_at=NOW,
        source="Operator reviewed filing",
        url="https://example.com/test",
    )
    path.write_text("[" + event.model_dump_json() + "]")
    options = settings(tmp_path, critical_events_path=path, ai_enabled=False)
    check_critical_events("AAPL", [], NOW - timedelta(seconds=1), options)
    with pytest.raises(ValueError, match="Verified critical"):
        check_critical_events("AAPL", [], NOW, options)
    check_critical_events("MSFT", [], NOW, options)
    path.write_text("null")
    with pytest.raises(ValueError, match="registry"):
        check_critical_events("MSFT", [], NOW, options)


def test_technical_only_pipeline_reaches_risk_without_news_or_ai(tmp_path):
    env = environment(
        tmp_path, entry_engine="PRICE_ACTION", research_mode="TECHNICAL_ONLY", ai_enabled=False
    )
    bars, daily = aligned_frames()
    env.pipeline.data.daily = lambda symbols, now: {symbol: daily for symbol in symbols}
    env.pipeline.data.intraday = lambda symbols, now: {symbol: bars for symbol in symbols}

    def forbidden(*args, **kwargs):
        pytest.fail("Technical-only must not call news or AI")

    env.pipeline.evidence.news = forbidden
    env.pipeline.ai.evaluate = forbidden
    with env.store.writer():
        result = env.pipeline.run("observe")
    assert result["signals"] > 0
    assert result["ai_review_attempts"] == 0


def test_optional_breakdown_exit_is_configurable(tmp_path):
    from .helpers import candidate

    legacy = cfg(tmp_path)
    plan = candidate(legacy)
    _, daily = aligned_frames()
    daily.iloc[-2:, daily.columns.get_loc("close")] = 80
    assert managed_exit(plan, NOW, NOW, [], daily, legacy) is None
    enabled = legacy.model_copy(update={"technical_exit_enabled": True})
    assert managed_exit(plan, NOW, NOW, [], daily, enabled) == "technical_breakdown"


@pytest.mark.parametrize("failure", ["news", "ai"])
def test_optional_research_outage_still_allows_a_protected_paper_order(tmp_path, failure):
    env = environment(
        tmp_path, entry_engine="PRICE_ACTION", research_mode="TECHNICAL_WITH_AI_RISK_FILTER"
    )
    env.market.bars, env.market.day = aligned_frames()
    if failure == "news":
        env.evidence.fail = TimeoutError("fixture news outage")
    else:
        env.ai_client.fail = TimeoutError("fixture AI outage")
    with env.store.writer():
        result = env.pipeline.run("paper-execute")
        assert env.broker.reconcile(NOW).safe
    assert result["submitted"] == 1
    assert len(env.trading.submissions) == 1
    order = env.trading.submissions[0]
    assert order.stop_loss.stop_price < order.limit_price < order.take_profit.limit_price


def test_multi_timeframe_signal_uses_only_completed_current_buckets(tmp_path):
    bars, daily = aligned_frames()
    bars.loc[bars.index[-1], ["open", "high", "low", "close"]] = [127.0, 127.1, 126.9, 127.0]
    bars.loc[bars.index[59], ["close", "high"]] = [131.0, 131.1]
    options = settings(
        tmp_path, exit_policy="FIXED", entry_timeframe="15Min", enabled_setups=("breakout",)
    )
    closing = bars.index[59] + timedelta(minutes=5, seconds=30)
    state = regime({}, closing)
    assert not scan(
        "AAPL", "Fixture", bars, daily, daily, [], state, options, closing - timedelta(seconds=1)
    )
    plans = scan("AAPL", "Fixture", bars, daily, daily, [], state, options, closing)
    assert plans[0].signal_at == closing - timedelta(seconds=30)
    assert plans[0].reference == 131
    assert not scan(
        "AAPL", "Fixture", bars.drop(bars.index[58]), daily, daily, [], state, options, closing
    )


def test_retest_requires_earlier_break_and_gap_requires_opening_range():
    from types import SimpleNamespace

    from trading_bot.entries import setup_levels
    from trading_bot.structure import Structure

    _, history = aligned_frames()
    resistance = history.high.tail(20).max()
    bar = SimpleNamespace(open=resistance, low=resistance, close=resistance + 2)
    previous = SimpleNamespace(high=resistance + 0.5, low=resistance - 0.2, close=resistance + 0.25)
    earlier = pd.DataFrame({"close": [resistance + 1]})
    structure = Structure(atr=4.0, support=(), resistance=())
    found = setup_levels(history, structure, previous, bar, earlier, 0.04, resistance + 1)
    assert {"breakout_retest", "gap_and_go"} <= set(found)
    absent = setup_levels(history, structure, previous, bar, None, 0.04, None)
    assert "breakout_retest" not in absent and "gap_and_go" not in absent


def test_fresh_execution_mode_keeps_registry_veto_when_news_fails(tmp_path):
    path = tmp_path / "restrictions.json"
    event = Event(
        id="verified-1",
        symbol="AAPL",
        kind="critical_adverse",
        event_at=NOW,
        known_at=NOW,
        source="Reviewed filing",
        url="https://example.com/test",
    )
    path.write_text("[" + event.model_dump_json() + "]")
    env = environment(
        tmp_path,
        entry_engine="PRICE_ACTION",
        research_mode="TECHNICAL_WITH_AI_RISK_FILTER",
        critical_events_path=path,
    )
    env.market.bars, env.market.day = aligned_frames()
    env.evidence.fail = TimeoutError("fixture news outage")
    with env.store.writer():
        result = env.pipeline.run("paper-execute")
    assert result["signals"] > 0 and result["submitted"] == 0
    assert result["candidate_rejection_counts"]["risk_and_quote_validation"] == 1
    assert not env.trading.submissions


def test_optional_ai_veto_requires_a_cited_critical_risk(tmp_path):
    env = environment(
        tmp_path, entry_engine="PRICE_ACTION", research_mode="TECHNICAL_WITH_AI_RISK_FILTER"
    )
    env.market.bars, env.market.day = aligned_frames()
    env.ai_client.mutate = lambda d: d.model_copy(
        update={"decision": "REJECT", "critical_risks": ["Fixture material adverse filing"]}
    )
    with env.store.writer():
        result = env.pipeline.run("paper-execute")
    assert result["ai_review_attempts"] == 1
    assert result["candidate_rejection_counts"] == {"approval_revalidation": 1}
    assert not env.trading.submissions
