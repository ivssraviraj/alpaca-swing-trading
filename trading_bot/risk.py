from __future__ import annotations

import json
from dataclasses import replace
from decimal import Decimal

from strategy import shares_for_trade

from .ai import validate_research
from .calendar import entry_session
from .diagnostics import emit, traced
from .evidence import imminent_earnings
from .models import Approval, Candidate, Event, OrderPlan, Portfolio, Quote


@traced("risk.plan_order")
def plan_order(
    candidate: Candidate,
    approval: Approval | None,
    news,
    quote: Quote,
    portfolio: Portfolio,
    settings,
    now,
    events=(),
    calendar_ok=False,
    correlations=None,
) -> OrderPlan:
    validate_research(approval, candidate, news, now, settings, events)
    qty = size_candidate(
        candidate, quote, portfolio, settings, now, events, calendar_ok, correlations
    )
    return OrderPlan(
        candidate=candidate,
        approval=approval,
        quantity=qty,
        limit_price=candidate.entry_high,
        validated_at=now,
    )


@traced("risk.size_candidate")
def size_candidate(
    candidate: Candidate,
    quote: Quote,
    portfolio: Portfolio,
    settings,
    now,
    events=(),
    calendar_ok=False,
    correlations=None,
) -> int:
    """Shared deterministic gates for execution and research. No order side effects."""
    emit(
        "risk_inputs",
        symbol=candidate.symbol,
        signal_id=candidate.signal_id,
        as_of=now,
        signal_at=candidate.signal_at,
        expires_at=candidate.expires_at,
        bid=quote.bid,
        ask=quote.ask,
        quote_at=quote.at,
        quote_age_seconds=(now - quote.at).total_seconds(),
        spread_bps=(quote.ask - quote.bid) / quote.ask * 10000 if quote.ask else None,
        max_spread_bps=settings.max_spread_bps,
        max_quote_age_seconds=settings.max_quote_age_seconds,
        entry_low=candidate.entry_low,
        entry_high=candidate.entry_high,
        stop=candidate.stop,
        target=candidate.target,
        calendar_ok=calendar_ok,
        earnings_blackout_sessions=settings.earnings_blackout_sessions,
        portfolio_safe=portfolio.safe,
        portfolio_reasons=portfolio.reasons,
        exposure=portfolio.exposure,
        stop_risk=portfolio.stop_risk,
        equity=portfolio.equity,
        cash=portfolio.cash,
        positions=list(portfolio.positions),
        pending_symbols=portfolio.pending_symbols,
        sector=candidate.sector,
        sector_counts=portfolio.sector_counts,
        correlations=correlations,
        kill_switch=settings.kill_switch,
    )
    if settings.kill_switch:
        raise ValueError("Kill switch blocks new entries")
    if not portfolio.safe:
        raise ValueError("Portfolio reconciliation unsafe")
    if not entry_session(now, settings.entry_close_buffer_minutes):
        raise ValueError("Outside entry session")
    if not candidate.signal_at <= now < candidate.expires_at:
        raise ValueError("Expired technical signal")
    if settings.require_event_calendar and not calendar_ok:
        raise ValueError("Upcoming earnings calendar unavailable")
    check_critical_events(candidate.symbol, events, now, settings)
    if imminent_earnings(
        candidate.symbol,
        (e for e in events if e.known_at <= now),
        now,
        settings.earnings_blackout_sessions,
    ):
        raise ValueError("Imminent earnings binary risk")
    if any(
        e.kind == "macro"
        and e.known_at <= now
        and str(e.facts.get("impact", "")).lower() == "high"
        and abs((e.event_at - now).total_seconds()) <= 1800
        for e in events
    ):
        raise ValueError("High-impact macro event within 30 minutes")
    if quote.symbol != candidate.symbol or quote.feed != settings.data_feed:
        raise ValueError("Wrong quote symbol/feed")
    if not 0 <= (now - quote.at).total_seconds() <= settings.max_quote_age_seconds:
        raise ValueError("Stale or future quote")
    if (quote.ask - quote.bid) / quote.ask * 10000 > settings.max_spread_bps:
        raise ValueError("Spread too wide")
    if not candidate.entry_low <= quote.bid <= quote.ask <= candidate.entry_high:
        raise ValueError("Price outside entry zone / no-chase ceiling")
    if candidate.symbol in portfolio.positions or candidate.symbol in portfolio.pending_symbols:
        raise ValueError("Existing position or pending order")
    if portfolio.sector_counts.get(candidate.sector, 0) >= settings.max_per_sector:
        raise ValueError("Sector concentration limit")
    correlations = correlations or {}
    if any(s not in correlations for s in portfolio.positions):
        raise ValueError("Missing portfolio correlation evidence")
    if (
        sum(correlations[s] >= settings.correlation_limit for s in portfolio.positions)
        >= settings.max_correlated_positions
    ):
        raise ValueError("Correlated-position limit")
    # Size at the hard limit ceiling, not the lower reference/quote price.
    price = candidate.entry_high
    costs = (
        price * (2 * settings.slippage_bps + settings.spread_bps) / 10000
        + 2 * settings.fee_per_share
    )
    if (candidate.target - price - costs) / (
        price - candidate.stop + costs
    ) < settings.min_net_reward_risk:
        raise ValueError("Reward/risk after costs insufficient")
    limits = settings.limits()
    limits = replace(
        limits,
        risk_per_trade=limits.risk_per_trade * Decimal(str(candidate.regime.size_multiplier)),
    )
    qty = shares_for_trade(
        Decimal(str(price)),
        Decimal(str(candidate.stop)),
        Decimal(str(portfolio.equity)),
        Decimal(str(min(portfolio.cash, portfolio.buying_power))),
        Decimal(str(portfolio.exposure)),
        Decimal(str(portfolio.stop_risk)),
        len(portfolio.positions) + len(portfolio.pending_symbols),
        limits,
    )
    qty = min(qty, int(settings.max_order_notional // price))
    if qty <= 0:
        raise ValueError("Portfolio, cash or risk limit exceeded")
    emit(
        "risk_passed",
        "INFO",
        symbol=candidate.symbol,
        quantity=qty,
        notional=qty * price,
        modeled_risk_per_share=price - candidate.stop + costs,
        risk_fraction=settings.risk_per_trade,
        regime_multiplier=candidate.regime.size_multiplier,
    )
    return qty


def check_critical_events(symbol, events, now, settings):
    """Operator-verified restrictions stay active until explicitly removed from the registry."""
    if settings.critical_events_path is not None:
        try:
            raw = json.loads(settings.critical_events_path.read_text())
            if not isinstance(raw, list):
                raise ValueError("Expected a list of verified events")
            registry = [Event.model_validate(item) for item in raw]
            if any(
                e.kind != "critical_adverse"
                or not e.source.strip()
                or not e.url.startswith("https://")
                for e in registry
            ):
                raise ValueError("Invalid verified critical-risk record")
            events = [*events, *registry]
        except (OSError, ValueError) as exc:
            raise ValueError("Critical-risk registry unavailable or invalid") from exc
    if any(
        event.kind == "critical_adverse"
        and event.symbol in {symbol, "MARKET"}
        and event.known_at <= now
        and event.event_at <= now
        for event in events
    ):
        raise ValueError("Verified critical adverse event")
