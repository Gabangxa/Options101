"""Hedge simulator: what delta-hedging a position with the perpetual would return.

A bought option's delta can be offset with an opposite position in the coin's
USDT perpetual future, and brought back to flat as the price moves. What is
left is the gamma trade described in ``gamma``: moves bigger than the option
implies pay, smaller ones cost. This module runs a position along an hourly
price path, re-hedging by a chosen rule, and sets the result after trading
fees and funding against simply holding the position. The path is either
simulated at a volatility of the user's choosing (``simulate``, many paths),
or the coin's actual recent hourly moves applied to today's price
(``replay``). Neither is a forecast.

This is analysis only. Nothing here places orders, the hedge is never a leg
of the position, and the long-premium rule in ``position`` is unchanged.

Hedging changes the worst case. Held alone, a bought option can lose no more
than its premium. The hedge adds losses of its own: fees on every trade,
funding every 8 hours, and price moves between re-hedges. An out-of-the-money
call that gaps up to its strike just after its delta was sold, and then sits
there until expiry, loses its whole premium and the hedge's loss on the gap
as well. So a hedged result has its own worst case, which can be larger than
the premium, and must never be described with the premium-only maximum loss.

The model, version 1:

* One-hour steps from the chain's time; the horizon never passes expiry.
* The perpetual trades at the option's forward: the basis between them is ignored.
* Each leg is revalued with Black-76 at its own implied volatility, held
  fixed, as ``position`` does. The position is closed at that model value
  with no exit spread, the same convention as the rest of the app.
* Every perpetual trade pays the fee on its notional, the opening hedge and
  the final close included.
* Funding changes hands every 8 hours counted from the start, not on Bybit's
  00:00, 08:00 and 16:00 UTC clock. A positive rate means longs pay shorts.

Units: prices and P&L in USDT, the hedge in coins (positive is long), rates
as decimals unless a name ends in ``_PCT``.
"""

from __future__ import annotations

import math
import random
import statistics
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .black76 import DAYS_PER_YEAR, delta
from .position import MIN_VOL, Position
from .symbols import year_fraction

HOURS_PER_YEAR = DAYS_PER_YEAR * 24.0
FUNDING_EVERY_HOURS = 8
# Bybit's standard taker fee on USDT perpetuals, in percent of the traded notional
# (bybit.com/en/help-center/article/Futures-Contracts-Fees-Explained; VIP levels pay less).
# A re-hedge trades straight away, so it takes liquidity and pays the taker rate.
TAKER_FEE_PCT = 0.055
# Bybit's baseline funding rate per 8 hours, in percent. The live rate moves with
# the market and can turn negative.
FUNDING_PCT = 0.01
# The longest horizon offered. Each day is 24 more hourly steps on every simulated path.
MAX_DAYS = 30
# Simulated paths per request for a position of one or two legs: as many as keep the
# slowest request allowed under about 2 s. That is 30 days with two legs and delta
# worked out every hour (a band rule, or re-hedging hourly): measured at about 1.4 s
# with 400 paths, 1.9 s with 500.
PATHS = 400
# Each leg is one more delta per hour on every path, so a position of more legs gets
# proportionally fewer paths and takes about as long, down to this many. Below it the
# 5% and 95% marks would rest on a handful of paths each.
MIN_PATHS = 100
# Fixed, so the same request gives the same numbers, and requests that differ only in
# the rule or the costs see the same paths: "every 4 hours" against "once a day" is like for like.
SEED = 101


@dataclass(frozen=True)
class HedgeRule:
    """When the hedge is brought back to flat.

    ``"time"`` re-hedges every ``every_hours`` hours. ``"band"`` re-hedges
    whenever the position's delta, hedge included, has drifted more than
    ``band`` per bought option away from flat, checked every hour.
    """

    kind: str                # "time" or "band"
    every_hours: int = 24
    band: float = 0.10       # delta per bought option

    def __post_init__(self) -> None:
        if self.kind not in ("time", "band"):
            raise ValueError(f"Unknown hedge rule: {self.kind!r}")
        if not isinstance(self.every_hours, int) or self.every_hours < 1:
            raise ValueError("every_hours must be a whole number of hours, at least 1")
        if not self.band > 0:
            raise ValueError("band must be positive")


@dataclass(frozen=True)
class HedgeCosts:
    fee_rate: float          # share of each perpetual trade's notional: 0.00055 is 0.055%
    funding_rate: float      # per 8 hours, on the hedge's notional; positive means longs pay shorts

    def __post_init__(self) -> None:
        if self.fee_rate < 0:
            raise ValueError("fee_rate cannot be negative")


@dataclass
class HedgeRun:
    """One position along one price path, hedged and held alone."""

    hedged: float            # final P&L with the hedge, after fees and funding
    unhedged: float          # final P&L of the position alone
    hedge: float             # the perpetual's own gain or loss, before fees and funding
    fees: float              # paid
    funding: float           # paid; negative when the hedge was paid funding
    trades: int              # perpetual trades, the opening hedge and the close included
    # Each hour's forward, and P&L after that hour's trade; empty unless asked for
    prices: list[float] = field(default_factory=list)
    hedged_marks: list[float] = field(default_factory=list)
    unhedged_marks: list[float] = field(default_factory=list)


@dataclass(frozen=True)
class Summary:
    """How final P&L is spread across simulated paths."""

    mean: float
    median: float
    p5: float
    p95: float
    worst: float
    best: float
    prob_profit: float       # share of paths that end above zero

    @classmethod
    def of(cls, finals: Sequence[float]) -> "Summary":
        cuts = statistics.quantiles(finals, n=20, method="inclusive")
        return cls(
            mean=statistics.fmean(finals),
            median=statistics.median(finals),
            p5=cuts[0],
            p95=cuts[18],
            worst=min(finals),
            best=max(finals),
            prob_profit=sum(1 for x in finals if x > 0) / len(finals),
        )


@dataclass
class Simulation:
    paths: int
    hedged: Summary
    unhedged: Summary
    fees: float              # mean paid per path
    funding: float           # mean paid per path; negative when the hedge was paid on average
    trades: float            # mean perpetual trades per path
    # final P&L of each path, hedged and alone, paired by index
    hedged_finals: list[float]
    unhedged_finals: list[float]


def paths_for(position: Position) -> int:
    """How many paths to simulate ``position`` on: ``PATHS`` for one or two legs, fewer for more."""
    return max(MIN_PATHS, PATHS * 2 // max(2, len(position.legs)))


def whole_days_left(position: Position, start: datetime) -> int:
    """Whole days from ``start`` to expiry: the longest horizon that does not run past it."""
    return math.floor((position.expiry - start).total_seconds() / 86400.0)


def hedge_path(
    position: Position,
    start: datetime,
    path: Sequence[float],
    rule: HedgeRule,
    costs: HedgeCosts,
    marks: bool = False,
) -> HedgeRun:
    """Delta-hedge ``position`` along ``path``, and hold it unhedged alongside.

    ``path`` is the forward at ``start`` and at each hour after it. The hedge
    is opened at the first price and closed at the last, where the position is
    valued. With ``marks``, both are also valued at every hour in between.
    """
    hours = len(path) - 1
    if hours < 1:
        raise ValueError("a path needs at least two hourly prices")
    t0 = year_fraction(position.expiry, start)
    # a little slack, so a horizon ending exactly at expiry is not refused over rounding
    if hours > t0 * HOURS_PER_YEAR + 1e-6:
        raise ValueError(f"a {hours}-hour path runs past the option's expiry")

    # each leg's delta at the volatility ``Position`` values it at, floor included
    legs = [(leg.signed_qty, leg.strike, max(leg.iv, MIN_VOL), leg.option_type) for leg in position.legs]
    band = rule.band * sum(leg.quantity for leg in position.legs if leg.side == 1)

    # Delta is hand-rolled because it runs every hour of every path. The value is needed far
    # less often, so it is ``Position``'s own: the unhedged result is exactly what the app shows.
    def options_delta(s: float, t: float) -> float:
        total = 0.0
        for qty, strike, vol, kind in legs:
            total += qty * delta(s, strike, t, vol, kind)
        return total

    held = hedge = fees = funding = 0.0
    trades = 0
    hedged_marks: list[float] = []
    unhedged_marks: list[float] = []
    for k, s in enumerate(path):
        t = max(t0 - k / HOURS_PER_YEAR, 0.0)
        if k > 0:
            hedge += held * (s - path[k - 1])
            if k % FUNDING_EVERY_HOURS == 0:
                # on the hedge held into this hour, before any trade now
                funding += held * s * costs.funding_rate
        # Delta is worked out only when the rule looks at it: it is most of the run time.
        if k == hours:
            target = 0.0
        elif k == 0 or (rule.kind == "time" and k % rule.every_hours == 0):
            target = -options_delta(s, t)
        elif rule.kind == "band":
            options = options_delta(s, t)
            target = -options if abs(options + held) > band else held
        else:
            target = held
        if target != held:
            fees += costs.fee_rate * abs(target - held) * s
            trades += 1
            held = target
        if marks:
            unhedged = position.pnl(s, start + timedelta(hours=k))
            unhedged_marks.append(unhedged)
            hedged_marks.append(unhedged + hedge - fees - funding)

    unhedged = unhedged_marks[-1] if marks else position.pnl(path[-1], start + timedelta(hours=hours))
    return HedgeRun(
        hedged=unhedged + hedge - fees - funding,
        unhedged=unhedged,
        hedge=hedge,
        fees=fees,
        funding=funding,
        trades=trades,
        prices=list(path) if marks else [],
        hedged_marks=hedged_marks,
        unhedged_marks=unhedged_marks,
    )


def gbm_path(forward: float, vol: float, hours: int, rng: random.Random) -> list[float]:
    """The forward now and after each of ``hours`` hours: lognormal steps at ``vol``, no drift.

    With no drift the forward is a martingale, as Black-76 assumes, so a hedge
    earns nothing on average and what is left comes from ``vol`` against the
    legs' implied volatility.
    """
    dt = 1.0 / HOURS_PER_YEAR
    drift = -0.5 * vol * vol * dt
    sd = vol * math.sqrt(dt)
    path = [forward]
    s = forward
    for _ in range(hours):
        s *= math.exp(drift + sd * rng.gauss(0.0, 1.0))
        path.append(s)
    return path


def simulate(
    position: Position,
    start: datetime,
    forward: float,
    vol: float,
    days: int,
    rule: HedgeRule,
    costs: HedgeCosts,
    paths: int = PATHS,
    seed: int = SEED,
) -> Simulation:
    """Hedge ``position`` along ``paths`` simulated forwards of ``days`` days at volatility ``vol``.

    Every path comes from one generator seeded with ``seed``, so the same
    inputs give the same numbers and runs that differ only in the rule or the
    costs see the same paths.
    """
    if days < 1:
        raise ValueError("days must be at least 1")
    if days > whole_days_left(position, start):
        raise ValueError(f"{days} days runs past the option's expiry")
    if paths < 2:
        raise ValueError("at least two paths are needed to describe a spread")
    if not vol > 0:
        raise ValueError("volatility must be positive")
    rng = random.Random(seed)
    runs = [hedge_path(position, start, gbm_path(forward, vol, 24 * days, rng), rule, costs) for _ in range(paths)]
    hedged = [run.hedged for run in runs]
    unhedged = [run.unhedged for run in runs]
    return Simulation(
        paths=paths,
        hedged=Summary.of(hedged),
        unhedged=Summary.of(unhedged),
        fees=statistics.fmean(run.fees for run in runs),
        funding=statistics.fmean(run.funding for run in runs),
        trades=statistics.fmean(run.trades for run in runs),
        hedged_finals=hedged,
        unhedged_finals=unhedged,
    )


def replay(
    position: Position,
    start: datetime,
    forward: float,
    closes: Sequence[float],
    rule: HedgeRule,
    costs: HedgeCosts,
) -> HedgeRun:
    """Hedge ``position`` along past hourly closes, replayed from today's forward.

    Each hour moves the forward by the same percentage as the closes moved,
    so the path keeps the past's moves but starts at today's price. The run is
    marked every hour.
    """
    if len(closes) < 2:
        raise ValueError("a replay needs at least two hourly closes")
    path = [forward * c / closes[0] for c in closes]
    return hedge_path(position, start, path, rule, costs, marks=True)
