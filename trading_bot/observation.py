"""Forward-only price markouts for rejected candidates; these are not simulated fills."""

from __future__ import annotations

from datetime import timedelta

from .calendar import held_sessions
from .diagnostics import emit, traced
from .models import Candidate
from .signals import prior_daily


def pending_rejections(store, now):
    unique = {}
    cutoff = (now - timedelta(days=60)).isoformat()
    for row in store.events("candidate_rejected", start=cutoff):
        record = row["payload"]
        if "candidate" not in record:
            continue
        c = Candidate.model_validate(record["candidate"])
        if now - c.signal_at > timedelta(days=60):
            continue
        unique[c.signal_id] = c
    done = store.get_many("markout:" + sid + ":15" for sid in unique)
    return [c for sid, c in unique.items() if not done.get("markout:" + sid + ":15")][-1000:]


@traced("observation.markouts")
def capture_markouts(store, daily, now):
    pending = pending_rejections(store, now)
    emit("markouts_pending", candidates=len(pending), daily_symbols=len(daily), as_of=now)
    observed = store.get_many("markout:" + c.signal_id + ":5" for c in pending)
    for c in pending:
        if c.symbol not in daily:
            emit("markout_skipped", symbol=c.symbol, reason="missing_daily_data")
            continue
        history = prior_daily(daily[c.symbol], now)
        for horizon in (5, 15):
            key = "markout:" + c.signal_id + ":" + str(horizon)
            if observed.get(key):
                continue
            eligible = [
                t
                for t in history.index
                if t > c.signal_at and held_sessions(c.signal_at, t) >= horizon
            ]
            if not eligible:
                continue
            first = eligible[0]
            actual_horizon = held_sessions(c.signal_at, first)
            if actual_horizon != horizon:
                # Missing the requested observation day is not silently treated as an exact markout.
                continue
            close = float(history.loc[first, "close"])
            outcome = {
                "signal_id": c.signal_id,
                "symbol": c.symbol,
                "setup": c.setup,
                "horizon_sessions": horizon,
                "observation_at": first.isoformat(),
                "reference": c.reference,
                "observed_close": close,
                "gross_price_return": close / c.reference - 1,
                "label": "REJECTED CANDIDATE PRICE MARKOUT — NOT A TRADE OR REALIZABLE P&L",
            }
            store.audit("forward_markout", outcome, now, key=key)
            store.put(key, True)
