"""Independent long-only entry rules and bounded trade-plan construction."""

from datetime import timedelta
from math import floor as round_down
from math import isfinite

import pandas as pd

from .calendar import NY, coverage, regular_completed, schedule, session_bounds, session_candles
from .models import Candidate
from .signals import prior_daily, relative_strength
from .structure import market_structure

MINUTES = {"5Min": 5, "15Min": 15, "1Hour": 60, "1Hour+15Min": 15}


def setup_levels(history, structure, previous, signal, earlier, relative, gap_break):
    """Return setup-specific invalidation anchors for every independently valid rule."""
    atr = structure.atr
    resistance = float(history.high.tail(20).max())
    average = float(history.close.tail(20).mean())
    rising = history.close.iloc[-1] > average > history.close.iloc[-25:-5].mean()
    bullish = signal.close > max(signal.open, previous.close)
    breakout = previous.close <= resistance < signal.close
    zones = [
        z for z in structure.support if (z.low - 0.25 * atr <= signal.low <= z.high < signal.close)
    ]
    support = max(zones, key=lambda z: (z.touches, z.high), default=None)
    valid = {}
    if bullish and support and signal.close > previous.high:
        valid["support_bounce"] = min(float(signal.low), support.low)
    if breakout:
        valid["breakout"] = resistance
    if (
        earlier is not None
        and earlier.close.gt(resistance).any()
        and resistance - 0.25 * atr <= previous.low <= resistance + 0.25 * atr
        and previous.close >= resistance
        and bullish
        and signal.close > previous.high
    ):
        valid["breakout_retest"] = min(resistance, float(previous.low))
    if rising and previous.low <= average < signal.close and bullish:
        valid["pullback"] = min(float(previous.low), float(signal.low))
    recent_high = float(history.high.tail(5).max())
    if rising and previous.close <= recent_high < signal.close:
        valid["trend_continuation"] = float(history.low.tail(3).min())
    if breakout and relative is not None and relative > 0.03:
        valid["relative_strength_breakout"] = resistance
    if bullish and gap_break is not None and previous.close <= gap_break < signal.close:
        valid["gap_and_go"] = min(float(previous.low), gap_break)
    return valid


def _observations(timeframe, frame, daily, now, opened, settings, diagnostic):
    def reject(code):
        diagnostic["code"] = code
        return None

    if timeframe == "1Day":
        if (
            not opened + timedelta(minutes=15)
            <= now
            < opened + timedelta(minutes=15 + settings.signal_ttl_minutes)
        ):
            return reject("DAILY_SIGNAL_OUTSIDE_WINDOW")
        signal = daily.iloc[-1]
        signal_session = session_bounds(daily.index[-1])
        if not signal_session:
            return reject("DAILY_SIGNAL_SESSION_MISSING")
        return daily.iloc[:-1], daily.iloc[-2], signal, daily.iloc[-6:-2], signal_session[1], None

    minutes = MINUTES[timeframe]
    candles = session_candles(frame.loc[frame.index >= opened], now, minutes)
    expected = opened + (
        (pd.Timestamp(now) - opened - pd.Timedelta(seconds=30)) // pd.Timedelta(minutes=minutes)
    ) * pd.Timedelta(minutes=minutes)
    diagnostic.update(
        completed_candles=len(candles),
        expected_close=expected.isoformat() if expected > opened else None,
        latest_close=candles.completed_at.iloc[-1].isoformat() if len(candles) else None,
        previous_close=candles.completed_at.iloc[-2].isoformat() if len(candles) >= 2 else None,
    )
    if len(candles) < 2:
        if expected < opened + timedelta(minutes=2 * minutes):
            return reject("CANDLE_SESSION_WARMUP")
        return reject("CANDLE_INSUFFICIENT_COMPLETED")
    previous, signal = candles.iloc[-2], candles.iloc[-1]
    if signal.completed_at != expected:
        return reject("CANDLE_EXPECTED_CLOSE_MISSING")
    if previous.completed_at != candles.index[-1]:
        return reject("CANDLE_CONFIRMATION_GAP")
    if now >= signal.completed_at + timedelta(minutes=settings.signal_ttl_minutes):
        return reject("CANDLE_SIGNAL_EXPIRED")
    if timeframe == "1Hour+15Min":
        hourly = session_candles(frame.loc[frame.index >= opened], now, 60)
        expected_hour = opened + (
            (signal.completed_at - opened) // pd.Timedelta(hours=1)
        ) * pd.Timedelta(hours=1)
        diagnostic.update(
            expected_hourly_close=expected_hour.isoformat(),
            latest_hourly_close=hourly.completed_at.iloc[-1].isoformat() if len(hourly) else None,
        )
        if hourly.empty or hourly.completed_at.iloc[-1] != expected_hour:
            return reject("CANDLE_HOURLY_CONFIRMATION_MISSING")
        if hourly.close.iloc[-1] < hourly.open.iloc[-1]:
            return reject("CANDLE_HOURLY_CONFIRMATION_BEARISH")
    opening_range = frame.loc[
        (frame.index >= opened) & (frame.index < opened + timedelta(minutes=15))
    ]
    opening_grid = pd.date_range(opened, periods=3, freq="5min")
    gap_break = None
    if (
        opening_range.index.equals(opening_grid)
        and candles.index[-1] >= opening_grid[-1] + timedelta(minutes=5)
        and opening_range.open.iloc[0] >= 1.02 * daily.close.iloc[-1]
    ):
        gap_break = float(opening_range.high.max())
    return daily, previous, signal, candles.iloc[-6:-2], signal.completed_at, gap_break


def price_action_scan(
    symbol, name, intraday, daily, benchmark, market_regime, settings, now, sector, diagnostics
):
    detail = diagnostics if diagnostics is not None else {}
    detail.update(symbol=symbol, as_of=now.isoformat(), sector=sector)

    def reject(reason):
        detail.update(outcome="rejected", first_failure=reason)
        return []

    bounds = session_bounds(now)
    if bounds is None or not bounds[0] <= now <= bounds[1]:
        return reject("outside_signal_session")
    opened = bounds[0]
    daily = prior_daily(daily, now)
    if len(daily) < settings.min_daily_bars:
        return reject("insufficient_daily_bars")
    liquidity = (daily.close * daily.volume).tail(20).median()
    if not isfinite(liquidity) or liquidity < settings.min_daily_dollar_volume:
        return reject("insufficient_daily_liquidity")
    dates = daily.index.tz_convert(NY).date
    sessions = schedule(str(dates[-settings.min_daily_bars]), str(opened.tz_convert(NY).date()))
    if len(sessions) < settings.min_daily_bars + 1 or list(
        dates[-settings.min_daily_bars :]
    ) != list(sessions.index.date[-settings.min_daily_bars - 1 : -1]):
        return reject("missing_required_daily_bars")
    frame = regular_completed(intraday, now)
    observed = coverage(frame)
    candle_checks = {}
    detail.update(intraday_coverage=observed, candle_checks=candle_checks)
    choices, patterns, failures = [], {}, {}
    timeframes = {}
    for setup in settings.enabled_setups:
        timeframes.setdefault(
            settings.setup_timeframes.get(setup, settings.entry_timeframe), []
        ).append(setup)
    for timeframe, setups in timeframes.items():
        check = {}
        candle_checks[timeframe] = check
        if (
            timeframe != "1Day"
            and not frame.empty
            and observed["fraction"] < settings.min_intraday_coverage
        ):
            check["code"] = failures[timeframe] = "CANDLE_COVERAGE_BELOW_MINIMUM"
            continue
        inputs = _observations(timeframe, frame, daily, now, opened, settings, check)
        if inputs is None:
            failures[timeframe] = check["code"]
            continue
        history, previous, signal, earlier, completed, gap = inputs
        cutoff = daily.index[-1] if timeframe == "1Day" else now
        structure = market_structure(history, cutoff)
        bench = prior_daily(benchmark, cutoff) if not benchmark.empty else benchmark
        relative = relative_strength(history, bench) if not bench.empty else None
        levels = setup_levels(history, structure, previous, signal, earlier, relative, gap)
        for setup in setups:
            patterns[setup] = setup in levels
            if setup not in levels:
                continue
            if (
                setup == "support_bounce"
                and settings.support_bounce_require_positive_rs
                and (relative is None or not isfinite(relative) or relative <= 0)
            ):
                failures[setup] = "relative_strength_not_positive"
                continue
            price = float(signal.close)
            if price < settings.min_price:
                failures[setup] = "price_below_minimum"
                continue
            distance = 1.5 * structure.atr
            if settings.exit_policy != "FIXED":
                distance = price - levels[setup] + 0.15 * structure.atr
                if settings.exit_policy == "VOLATILITY":
                    distance = max(distance, structure.atr)
            stop = round(price - max(distance, price * settings.min_stop_fraction), 2)
            if stop <= 0 or (price - stop) / price > settings.max_stop_fraction:
                failures[setup] = "stop_distance_exceeds_limit"
                continue
            floor = round(price * 0.998, 2)
            target = round(price + settings.reward_to_risk * (price - stop), 2)
            if settings.exit_policy != "FIXED":
                overhead = sorted(z.low for z in structure.resistance if z.low > price)
                if overhead:
                    target = round(min(target, overhead[0]), 2)
            rate = (2 * settings.slippage_bps + settings.spread_bps) / 10000
            minimum = settings.min_net_reward_risk
            economic_ceiling = (
                (target + minimum * stop) / (1 + minimum) - 2 * settings.fee_per_share
            ) / (1 + rate)
            cap = min(price * (1 + settings.no_chase_fraction), economic_ceiling)
            ceiling = round_down(cap * 100 + 1e-9) / 100
            if ceiling < price:
                failures[setup] = "net_reward_risk_below_minimum"
                continue
            costs = ceiling * rate + 2 * settings.fee_per_share
            rr = (target - ceiling - costs) / (ceiling - stop + costs)
            if not isfinite(rr) or target <= ceiling or rr < settings.min_net_reward_risk:
                failures[setup] = "net_reward_risk_below_minimum"
                continue
            expires = opened + timedelta(minutes=15) if timeframe == "1Day" else completed
            expires += timedelta(minutes=settings.signal_ttl_minutes)
            choices.append(
                Candidate(
                    symbol=symbol,
                    company=name,
                    setup=setup,
                    signal_at=completed,
                    reference_at=completed,
                    reference=price,
                    trigger=price,
                    entry_low=floor,
                    entry_high=ceiling,
                    stop=stop,
                    target=target,
                    risk_per_share=price - stop,
                    net_reward_risk=rr,
                    max_hold_sessions=settings.max_hold_sessions,
                    volume_ratio=float(signal.volume / previous.volume)
                    if previous.volume > 0
                    else 0,
                    relative_strength=relative,
                    regime=market_regime,
                    sector=sector,
                    reasons=[
                        f"{setup} confirmed on completed {timeframe} data",
                        f"Structural invalidation anchor {levels[setup]:.2f}",
                    ],
                    expires_at=expires,
                    score=rr,
                )
            )
    record_outcome(detail, choices, patterns, failures)
    return choices


def record_outcome(detail, choices, patterns, failures):
    detail.update(patterns=patterns, plan_failures=failures)
    if choices:
        detail.update(outcome="signals", first_failure=None, setups=[c.setup for c in choices])
    else:
        reason = (
            next(iter(failures.values()), "no_matching_setup")
            if any(patterns.values()) or not patterns
            else "no_matching_setup"
        )
        detail.update(outcome="rejected", first_failure=reason, setups=[])
