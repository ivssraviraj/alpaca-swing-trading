"""Point-in-time daily structure shared by price-action entry rules."""

from dataclasses import dataclass
from math import isfinite
from statistics import median

import pandas as pd


@dataclass(frozen=True)
class Zone:
    low: float
    high: float
    touches: int


@dataclass(frozen=True)
class Structure:
    atr: float
    support: tuple[Zone, ...]
    resistance: tuple[Zone, ...]


def market_structure(history, as_of):
    """Daily bars use session-date labels. Exclude the decision's entire NY session."""
    day = pd.Timestamp(as_of).tz_convert("America/New_York").date()
    bars = history.loc[history.index.tz_convert("America/New_York").date < day].tail(60)
    if len(bars) < 15:
        raise ValueError("Insufficient daily structure")
    prior = bars.close.shift()
    atr = float(
        pd.concat(
            [bars.high - bars.low, (bars.high - prior).abs(), (bars.low - prior).abs()], axis=1
        )
        .max(axis=1)
        .tail(14)
        .mean()
    )
    if not isfinite(atr) or atr <= 0:
        raise ValueError("Invalid daily ATR")
    width = atr * 0.15

    def zones(column, swing, extreme):
        values = bars[column].tolist()
        # Only pivots with two completed daily bars to their right qualify.
        levels = [
            price
            for i, price in enumerate(values[2:-2], 2)
            if price == swing(values[i - 2 : i + 3])
            and values[i - 1] != price
            and values[i + 1] != price
        ]
        clusters = []
        for price in sorted(levels):
            if clusters and price - clusters[-1][0] <= 2 * width:
                clusters[-1].append(price)
            else:
                clusters.append([price])
        pivot = float((bars.high.iloc[-1] + bars.low.iloc[-1] + bars.close.iloc[-1]) / 3)
        classic = 2 * pivot - float(bars.high.iloc[-1] if column == "low" else bars.low.iloc[-1])
        # Prior-session extremes, classic floor pivots and 20-session range boundaries.
        observed = {median(group): len(group) for group in clusters}
        for price in (values[-1], extreme(values[-20:]), classic):
            if price > width and all(abs(price - center) > width for center in observed):
                observed[price] = 1
        return tuple(
            Zone(float(price - width), float(price + width), count)
            for price, count in sorted(observed.items())
            if price > width
        )

    return Structure(atr, zones("low", min, min), zones("high", max, max))
