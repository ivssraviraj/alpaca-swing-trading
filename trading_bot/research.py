"""Chronological research sharing deterministic risk gates with paper execution."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import pandas as pd

from .ai import validate_approval
from .calendar import NY, coverage, held_sessions, regular_completed, session_bounds
from .diagnostics import emit, safe_value, traced
from .entries import record_outcome
from .exits import managed_exit
from .models import Approval, Candidate, Event, News, Portfolio, Quote
from .pipeline import correlations
from .risk import size_candidate
from .signals import prior_daily, rank_candidate, regime, scan


@dataclass
class SimPosition:
    candidate: Candidate
    quantity: int
    entry: float
    opened: pd.Timestamp


@traced("research.replay")
def replay(
    intraday,
    daily,
    settings,
    mode="technical",
    archive=None,
    *,
    start=None,
    end_before=None,
    scheduled=False,
    scanner=scan,
):
    emit(
        "replay_started",
        "INFO",
        strategy=mode,
        symbols=list(intraday),
        intraday_bar_count=sum(len(f) for f in intraday.values()),
        slippage_bps=settings.slippage_bps,
        spread_bps=settings.spread_bps,
        fee_per_share=settings.fee_per_share,
        calendar_required=settings.require_event_calendar,
    )
    archive = archive or {}
    directory = settings.reports_dir
    directory.mkdir(parents=True, exist_ok=True)
    if (mode in {"event", "ai"} and not archive) or (mode == "ai" and not archive.get("approvals")):
        result = {
            "status": "UNAVAILABLE",
            "mode": mode,
            "reason": "No point-in-time event/news/AI archive; no invented approvals",
        }
        (directory / f"{mode}_summary.json").write_text(json.dumps(result, indent=2))
        emit("replay_unavailable", "WARNING", **result)
        return result
    if not intraday:
        raise ValueError("No replay data")
    legacy = settings.entry_engine == "LEGACY"
    if mode in {"event", "ai"}:
        legacy = True
        settings = settings.model_copy(update={"entry_engine": "LEGACY"})
    end = max(f.index[-1] for f in intraday.values() if not f.empty) + timedelta(days=1)
    intraday = {s: regular_completed(f, end) for s, f in intraday.items()}
    events = [Event.model_validate(e) for e in archive.get("events", [])]
    identities = archive.get("identities", {})
    indexes = {s: {t: i for i, t in enumerate(f.index)} for s, f in intraday.items()}
    times = sorted(set().union(*(set(f.index) for f in intraday.values())))
    if start is not None:
        times = [t for t in times if t >= start]
    if end_before is not None:
        times = [t for t in times if t < end_before]
    queued, positions, marks = {}, {}, {}
    trades, curve, funnel = [], [], Counter()
    scan_failures, setup_failures, scan_examples = Counter(), Counter(), {}
    cash, realized = settings.strategy_capital_usd, 0.0
    cost = (settings.slippage_bps + settings.spread_bps / 2) / 10000
    regime_cache, daily_cache = {}, {}

    def close(symbol, when, price, reason):
        nonlocal cash, realized
        pos = positions.pop(symbol)
        exit_price = price * (1 - cost) - settings.fee_per_share
        pnl = (exit_price - pos.entry) * pos.quantity
        cash += pos.quantity * exit_price
        realized += pnl
        emit(
            "replay_exit",
            symbol=symbol,
            at_bar=when,
            quantity=pos.quantity,
            price=exit_price,
            realized_pnl=pnl,
            reason=reason,
        )
        trades.append(
            dict(
                symbol=symbol,
                setup=pos.candidate.setup,
                regime=pos.candidate.regime.classification,
                sector=pos.candidate.sector,
                entry_time=pos.opened.isoformat(),
                exit_time=when.isoformat(),
                quantity=pos.quantity,
                entry=pos.entry,
                exit=exit_price,
                pnl=pnl,
                reason=reason,
                hold_sessions=held_sessions(pos.opened, when),
            )
        )

    for when in times:
        now = when.to_pydatetime()
        visible_events = [e for e in events if e.known_at <= now]
        rows = {s: intraday[s].iloc[indexes[s][when]] for s in intraday if when in indexes[s]}
        marks.update({s: float(r.open) for s, r in rows.items()})
        exited = set()
        # Time exits are known at the open; OHLC exit ordering stays conservative.
        for symbol, pos in list(positions.items()):
            if symbol not in rows:
                continue
            row, c = rows[symbol], pos.candidate
            reason = (
                ("time" if held_sessions(pos.opened, when) >= c.max_hold_sessions else None)
                if legacy
                else managed_exit(
                    c,
                    pos.opened,
                    now,
                    visible_events,
                    prior_daily(daily[symbol], now) if symbol in daily else None,
                    settings,
                )
            )
            if reason:
                close(symbol, when, float(row.open), reason)
            elif not legacy and row.open <= c.stop:
                close(symbol, when, float(row.open), "stop_gap")
            elif not legacy and row.open >= c.target:
                close(symbol, when, c.target, "target_gap")
            elif legacy and row.low <= c.stop:
                close(
                    symbol,
                    when,
                    min(float(row.open), c.stop),
                    "stop_both_touched" if row.high >= c.target else "stop",
                )
            elif legacy and row.high >= c.target:
                close(symbol, when, c.target, "target")
            else:
                continue
            exited.add(symbol)
        day = when.tz_convert("America/New_York").date()
        if day not in daily_cache:
            daily_cache[day] = {s: prior_daily(f, now) for s, f in daily.items()}
            regime_cache[day] = regime(daily, now, weekly=not legacy)
        past_daily = daily_cache[day]
        entered = 0
        for symbol, (c, available) in sorted(queued.items(), key=lambda x: rank_candidate(x[1][0])):
            if symbol not in rows or now < available:
                continue
            del queued[symbol]
            if symbol in positions or symbol in exited or entered >= settings.max_entries_per_scan:
                funnel["held_or_scan_cap"] += 1
                continue
            if now >= c.expires_at:
                funnel["expired"] += 1
                continue
            quote = Quote(
                symbol=symbol,
                bid=float(rows[symbol].open) * (1 - settings.spread_bps / 20000),
                ask=float(rows[symbol].open) * (1 + settings.spread_bps / 20000),
                at=now,
                feed=settings.data_feed,
            )
            if mode == "ai":
                record = archive.get("approvals", {}).get(c.signal_id)
                if record is None:
                    funnel["missing_historical_approval"] += 1
                    continue
                try:
                    validate_approval(
                        Approval.model_validate(record["approval"]),
                        c,
                        [News.model_validate(n) for n in record["news"]],
                        now,
                        settings,
                        historical=True,
                        events=[Event.model_validate(e) for e in record.get("events", [])],
                    )
                except (ValueError, KeyError):
                    funnel["invalid_historical_approval"] += 1
                    continue
                funnel["ai_approved"] += 1
            exposure = sum(p.quantity * marks[s] for s, p in positions.items())
            risk = sum(
                p.quantity * (max(0, marks[s] - p.candidate.stop) + marks[s] * 0.005)
                for s, p in positions.items()
            )
            p = Portfolio(
                equity=min(settings.strategy_capital_usd, cash + exposure),
                cash=cash,
                buying_power=cash,
                exposure=exposure,
                stop_risk=risk,
                positions={s: p.quantity for s, p in positions.items()},
                pending_symbols=[],
                sector_counts=dict(Counter(p.candidate.sector for p in positions.values())),
                safe=True,
                reasons=[],
            )
            calendar_ok = any(
                pd.Timestamp(s["known_at"]) <= when < pd.Timestamp(s["valid_until"])
                for s in archive.get("calendar_snapshots", [])
            )
            try:
                qty = size_candidate(
                    c,
                    quote,
                    p,
                    settings,
                    now,
                    visible_events,
                    calendar_ok,
                    correlations(symbol, past_daily, positions),
                )
            except ValueError as exc:
                funnel[str(exc)] += 1
                continue
            price = float(rows[symbol].open) * (1 + cost) + settings.fee_per_share
            if price > c.entry_high:
                funnel["limit_unfilled"] += 1
                continue
            cash -= qty * price
            positions[symbol] = SimPosition(c, qty, price, when)
            emit(
                "replay_entry", symbol=symbol, at_bar=when, quantity=qty, price=price, setup=c.setup
            )
            entered += 1
            funnel["entries"] += 1
            if legacy and rows[symbol].low <= c.stop:
                close(symbol, when, min(float(rows[symbol].open), c.stop), "entry_stop")
                exited.add(symbol)
            elif legacy and rows[symbol].high >= c.target:
                close(symbol, when, c.target, "entry_target")
                exited.add(symbol)
        if not legacy:
            for symbol, pos in list(positions.items()):
                if symbol not in rows:
                    continue
                row, c = rows[symbol], pos.candidate
                if row.low <= c.stop:
                    close(
                        symbol,
                        when,
                        c.stop,
                        "stop_both_touched" if row.high >= c.target else "stop",
                    )
                    exited.add(symbol)
                elif row.high >= c.target:
                    close(symbol, when, c.target, "target")
                    exited.add(symbol)
        marks.update({s: float(r.close) for s, r in rows.items()})
        scan_at = now + timedelta(minutes=5, seconds=30)
        scan_symbols = rows
        if scheduled:
            bounds = session_bounds(now)
            scan_at = now + timedelta(minutes=3)
            if bounds is None or (when - bounds[0]).total_seconds() % 900 != 0:
                scan_symbols = {}
        ranked = []
        for symbol in scan_symbols:
            if identities.get(symbol, {}).get("benchmark_only", False):
                continue
            if symbol in positions or symbol in queued or symbol in exited or symbol not in daily:
                continue
            i = indexes[symbol][when]
            if legacy and i < 60:
                continue
            available = scan_at
            identity = identities.get(symbol, {})
            diagnostic = {}
            candidates = scanner(
                symbol,
                identity.get("name", symbol),
                intraday[symbol].iloc[: i + 1].tail(150),
                daily[symbol],
                daily.get("SPY", pd.DataFrame()),
                [e for e in events if e.known_at <= available],
                regime_cache[day],
                settings,
                available,
                identity.get("sector", "UNKNOWN"),
                diagnostics=diagnostic,
            )
            reason = diagnostic.get("first_failure")
            if reason:
                scan_failures[reason] += 1
                if settings.debug_traces_enabled:
                    examples = scan_examples.setdefault(reason, [])
                    if len(examples) < 3:
                        examples.append(safe_value(diagnostic))
            for setup, failure in diagnostic.get("plan_failures", {}).items():
                setup_failures[f"{setup}:{failure}"] += 1
            funnel["technical_candidates"] += len(candidates)
            if mode == "event":
                candidates = [c for c in candidates if c.event_ids]
            if candidates:
                c = (
                    max(candidates, key=lambda c: c.score)
                    if legacy
                    else min(candidates, key=rank_candidate)
                )
                ranked.append(c)
        ranked.sort(key=rank_candidate)
        limit = len(ranked) if legacy and not scheduled else settings.shortlist_size
        funnel["shortlist_excluded"] += max(0, len(ranked) - limit)
        for c in ranked[:limit]:
            queued[c.symbol] = c, scan_at
            funnel["queued"] += 1
        equity = cash + sum(p.quantity * marks[s] for s, p in positions.items())
        curve.append(
            dict(
                timestamp=when.isoformat(),
                equity=equity,
                cash=cash,
                exposure=equity - cash,
                open_positions=len(positions),
            )
        )
    winners = [t["pnl"] for t in trades if t["pnl"] > 0]
    losers = [t["pnl"] for t in trades if t["pnl"] <= 0]
    peak, drawdown = settings.strategy_capital_usd, 0.0
    for point in curve:
        peak = max(peak, point["equity"])
        drawdown = max(drawdown, (peak - point["equity"]) / peak)
    marked = curve[-1]["equity"] if curve else cash

    def grouped(field):
        groups = {}
        for t in trades:
            row = groups.setdefault(t[field], {"trades": 0, "pnl": 0.0, "wins": 0})
            row["trades"] += 1
            row["pnl"] += t["pnl"]
            row["wins"] += int(t["pnl"] > 0)
        return groups

    benchmark = intraday.get("SPY")
    if benchmark is None and times and "SPY" in daily:
        spy = daily["SPY"].sort_index()
        dates = spy.index.tz_convert(NY).date
        first = times[0].tz_convert(NY).date()
        last = times[-1].tz_convert(NY).date()
        benchmark = spy[(dates >= first) & (dates < last)]
    elif benchmark is not None and times:
        benchmark = benchmark.loc[(benchmark.index >= times[0]) & (benchmark.index <= times[-1])]
    equity_series = pd.Series(
        [p["equity"] for p in curve],
        index=pd.DatetimeIndex([p["timestamp"] for p in curve], tz="UTC"),
        dtype=float,
    )
    daily_equity = (
        equity_series.tz_convert(NY).groupby(equity_series.index.tz_convert(NY).date).last()
    )
    returns = daily_equity.pct_change().dropna()
    downside = returns.clip(upper=0).pow(2).mean() ** 0.5
    elapsed = (times[-1] - times[0]).days if times else 0
    result = dict(
        status="COMPLETED",
        mode=mode,
        entry_engine=settings.entry_engine,
        entry_timeframe=settings.entry_timeframe,
        support_bounce_require_positive_rs=settings.support_bounce_require_positive_rs,
        enabled_setups=list(settings.enabled_setups),
        exit_policy=settings.exit_policy,
        scheduled_cadence=scheduled,
        symbols=len(intraday),
        bars=sum(map(len, intraday.values())),
        observed_from=str(times[0]) if times else None,
        observed_to=str(times[-1]) if times else None,
        starting_capital=settings.strategy_capital_usd,
        entries=funnel["entries"],
        closed_trades=len(trades),
        wins=len(winners),
        win_rate=len(winners) / len(trades) if trades else None,
        realized_pnl=realized,
        unrealized_pnl=marked - settings.strategy_capital_usd - realized,
        marked_equity=marked,
        return_pct=(marked / settings.strategy_capital_usd - 1) * 100,
        avg_winner=sum(winners) / len(winners) if winners else None,
        avg_loser=sum(losers) / len(losers) if losers else None,
        profit_factor=sum(winners) / -sum(losers) if sum(losers) < 0 else None,
        expectancy=realized / len(trades) if trades else None,
        max_drawdown_pct=drawdown * 100,
        mean_hold_sessions=sum(t["hold_sessions"] for t in trades) / len(trades)
        if trades
        else None,
        median_hold_sessions=float(pd.Series([t["hold_sessions"] for t in trades]).median())
        if trades
        else None,
        max_hold_sessions=settings.max_hold_sessions,
        open_positions=list(positions),
        mean_exposure=sum(p["exposure"] / p["equity"] for p in curve) / len(curve) if curve else 0,
        by_setup=grouped("setup"),
        by_regime=grouped("regime"),
        by_symbol=grouped("symbol"),
        by_sector=grouped("sector"),
        exits=dict(Counter(t["reason"] for t in trades)),
        funnel=dict(funnel),
        scanner_rejection_counts=dict(scan_failures),
        setup_plan_rejection_counts=dict(setup_failures),
        annualized_return=(marked / settings.strategy_capital_usd) ** (365.25 / elapsed) - 1
        if elapsed >= 90 and marked > 0
        else None,
        sharpe=float(returns.mean() / returns.std() * 252**0.5)
        if len(returns) >= 20 and returns.std() > 0
        else None,
        sortino=float(returns.mean() / downside * 252**0.5)
        if len(returns) >= 20 and downside > 0
        else None,
        spy_buy_hold_return=(
            float(benchmark.close.iloc[-1] / benchmark.open.iloc[0] - 1)
            if benchmark is not None and len(benchmark)
            else None
        ),
        coverage={
            s: coverage(f.loc[(f.index >= times[0]) & (f.index <= times[-1])])
            for s, f in intraday.items()
        }
        if times
        else {},
        slippage_bps=settings.slippage_bps,
        spread_bps=settings.spread_bps,
        fee_per_share=settings.fee_per_share,
        calendar_required=settings.require_event_calendar,
        caveats=[
            "Bar-open quotes/spreads are modeled, not observed executions; no queue/partial-fill or halt simulation",
            "30-second publication grace defers fills to the following available bar open",
            "Stops use gap-open/stop adverse fills; both levels touched uses stop-first assumption",
            "Current-universe survivorship and split-adjusted data biases; dividends excluded",
            "No profitability or statistical significance inferred from fixtures or small samples",
            "Historical AI requires contemporaneously archived evidence and matching decisions",
        ],
    )
    pd.DataFrame(trades).to_csv(directory / "replay_trades.csv", index=False)
    pd.DataFrame(curve).to_csv(directory / "replay_equity_curve.csv", index=False)
    (directory / f"{mode}_summary.json").write_text(json.dumps(result, indent=2))
    if settings.debug_traces_enabled:
        (directory / "replay_scan_examples.json").write_text(json.dumps(scan_examples, indent=2))
    emit("replay_completed", "INFO", strategy=mode, result=result)
    return result


def fixture_frames(path):
    from .providers import decode_frame

    data = json.loads(Path(path).read_text())
    return (
        {s: decode_frame(f) for s, f in data["intraday"].items()},
        {s: decode_frame(f) for s, f in data["daily"].items()},
    )


def compare_support_bounce_rs(
    intraday, daily, settings, archive=None, *, scheduled=True, start=None, end_before=None
):
    if settings.entry_engine != "PRICE_ACTION" or "support_bounce" not in settings.enabled_setups:
        raise ValueError("Support-bounce comparison requires the price-action support-bounce setup")
    results = {}
    for label, required in (("baseline", False), ("positive_rs", True)):
        config = settings.model_copy(
            update={
                "support_bounce_require_positive_rs": required,
                "reports_dir": settings.reports_dir / f"support-bounce-{label}",
            }
        )
        results[label] = replay(
            intraday,
            daily,
            config,
            archive=archive,
            scheduled=scheduled,
            start=start,
            end_before=end_before,
        )
    fields = ("entries", "closed_trades", "realized_pnl", "return_pct", "max_drawdown_pct")
    results["delta"] = {
        field: results["positive_rs"][field] - results["baseline"][field] for field in fields
    }
    (settings.reports_dir / "support_bounce_rs_comparison.json").write_text(
        json.dumps(results, indent=2)
    )
    return results


@traced("research.compare")
def compare(intraday, daily, settings, archive=None):
    results = {}
    for mode in ("technical", "event", "ai"):
        config = settings.model_copy(update={"reports_dir": settings.reports_dir / mode})
        results[mode] = replay(intraday, daily, config, mode, archive)
    results["cost_sensitivity"] = {}
    for bps in (10, 20, 30):
        config = settings.model_copy(
            update={"slippage_bps": bps, "reports_dir": settings.reports_dir / f"cost-{bps}"}
        )
        results["cost_sensitivity"][bps] = replay(intraday, daily, config, "technical", archive)
    (settings.reports_dir / "comparison.json").write_text(json.dumps(results, indent=2))
    return results


def _matrix_scanner(setups):
    """Share deterministic setup calculations, never positions or orders, between variants."""
    cache = {}

    def evaluate(
        symbol,
        name,
        intra,
        daily,
        benchmark,
        events,
        market_regime,
        settings,
        now,
        sector,
        diagnostics,
    ):
        if settings.entry_engine == "LEGACY":
            return scan(
                symbol,
                name,
                intra,
                daily,
                benchmark,
                events,
                market_regime,
                settings,
                now,
                sector,
                diagnostics,
            )
        key = (
            now,
            symbol,
            settings.entry_timeframe,
            settings.exit_policy,
            settings.max_hold_sessions,
            settings.no_chase_fraction,
            settings.max_stop_fraction,
            settings.support_bounce_require_positive_rs,
        )
        if key not in cache:
            all_settings = settings.model_copy(update={"enabled_setups": setups})
            detail = {}
            candidates = scan(
                symbol,
                name,
                intra,
                daily,
                benchmark,
                events,
                market_regime,
                all_settings,
                now,
                sector,
                detail,
            )
            cache[key] = candidates, detail
        candidates, detail = cache[key]
        active = settings.enabled_setups
        picks = [c for c in candidates if c.setup in active]
        diagnostics.update(detail)
        if "patterns" in detail:
            patterns = {k: v for k, v in detail["patterns"].items() if k in active}
            failures = {
                k: v
                for k, v in detail["plan_failures"].items()
                if k in active or k == settings.entry_timeframe
            }
            record_outcome(diagnostics, picks, patterns, failures)
        return picks

    return evaluate


def price_action_matrix(intraday, daily, settings, archive, periods=(), *, scheduled=True):
    """Run frozen configurations independently, with warmup observations and reset capital."""
    if settings.critical_events_path is not None:
        raise ValueError("Use timestamped critical events in the historical archive for research")
    experiments = {}
    for label, start, end in periods or (("sample", None, None),):
        configurations = [("legacy", {"entry_engine": "LEGACY"})]
        for timeframe in ("1Day", "1Hour", "15Min", "5Min", "1Hour+15Min"):
            for setup in ("combined", *settings.enabled_setups):
                if timeframe == "1Day" and setup == "gap_and_go":
                    continue
                configurations.append(
                    (
                        f"{timeframe}/{setup}",
                        {
                            "entry_engine": "PRICE_ACTION",
                            "entry_timeframe": timeframe,
                            "setup_timeframes": {},
                            "enabled_setups": settings.enabled_setups
                            if setup == "combined"
                            else (setup,),
                        },
                    )
                )
        for policy in ("FIXED", "VOLATILITY"):
            configurations.append(
                (
                    f"5Min/exit-{policy.lower()}",
                    {
                        "entry_engine": "PRICE_ACTION",
                        "entry_timeframe": "5Min",
                        "setup_timeframes": {},
                        "exit_policy": policy,
                    },
                )
            )
        configurations.append(
            (
                "5Min/exit-breakdown",
                {
                    "entry_engine": "PRICE_ACTION",
                    "entry_timeframe": "5Min",
                    "setup_timeframes": {},
                    "technical_exit_enabled": True,
                },
            )
        )
        configurations.append(
            (
                "5Min/hold-10",
                {
                    "entry_engine": "PRICE_ACTION",
                    "entry_timeframe": "5Min",
                    "setup_timeframes": {},
                    "max_hold_sessions": 10,
                },
            )
        )
        for name, override in (
            ("stop-cap-9pct", {"max_stop_fraction": 0.09}),
            ("no-chase-25bps", {"no_chase_fraction": 0.0025}),
            ("shortlist-10", {"shortlist_size": 10}),
        ):
            configurations.append(
                (
                    f"5Min/filter-{name}",
                    {
                        **override,
                        "entry_engine": "PRICE_ACTION",
                        "entry_timeframe": "5Min",
                        "setup_timeframes": {},
                    },
                )
            )
        experiments[label] = {}
        scanner = _matrix_scanner(settings.enabled_setups)
        for name, overrides in configurations:
            cfg = settings.model_copy(
                update={
                    **overrides,
                    "reports_dir": settings.reports_dir / label / name,
                    "research_mode": "TECHNICAL_ONLY",
                    "strategy_capital_usd": 25000,
                }
            )
            experiments[label][name] = replay(
                intraday,
                daily,
                cfg,
                archive=archive,
                start=start,
                end_before=end,
                scheduled=scheduled,
                scanner=scanner,
            )
    (settings.reports_dir / "price_action_matrix.json").write_text(
        json.dumps(experiments, indent=2) + "\n"
    )
    return experiments
