"""Exit decisions shared by the paper broker and simulator."""

from .calendar import held_sessions
from .evidence import imminent_earnings


def managed_exit(candidate, opened, now, events, history, settings):
    if held_sessions(opened, now) >= candidate.max_hold_sessions:
        return "time"
    if settings.earnings_exit_enabled and imminent_earnings(
        candidate.symbol, (e for e in events if e.known_at <= now), now, 1
    ):
        return "earnings"
    if settings.technical_exit_enabled and history is not None and len(history) >= 21:
        if (history.close.tail(2) < history.close.rolling(20).mean().tail(2)).all():
            return "technical_breakdown"
    return None
