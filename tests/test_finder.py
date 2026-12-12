import math
from datetime import datetime, timedelta, timezone

import pytest

from simple_options import OptionType, greeks, year_fraction
from simple_options.finder import KINDS, Z80, View, find_trades
from simple_options.market import DemoSource, build_chain
from simple_options.position import FeeSchedule, Leg, Position
from simple_options.smile import Smile

NOW = datetime(2026, 12, 7, 8, 30, tzinfo=timezone.utc)
EXPIRY = datetime(2027, 1, 29, 8, tzinfo=timezone.utc)     # a Friday
F = 100_000.0
VOL = 0.5


def flat_chain(spread: float = 0.0):
    """A chain priced at one volatility for every strike, with bid and ask ``spread`` apart."""
    t = year_fraction(EXPIRY, NOW)
    rows = []
    for k in range(70_000, 132_500, 2_500):
        for kind in (OptionType.CALL, OptionType.PUT):
            g = greeks(F, k, t, VOL, kind)
            rows.append({
                "symbol": f"BTC-29JAN27-{k}-{kind.value}-USDT",
                "bid1Price": max(g.price - spread / 2, 0.0), "ask1Price": g.price + spread / 2,
                "markPrice": g.price, "markIv": VOL, "bid1Iv": VOL, "ask1Iv": VOL,
                "underlyingPrice": F, "delta": g.delta, "gamma": g.gamma, "vega": g.vega,
                "theta": g.theta, "openInterest": 0,
            })
    return build_chain("BTC", "demo", rows, {}, NOW)


def demo():
    chain = DemoSource().chain("BTC")
    exp = next(e for e in chain.expiries if e.days >= 7 and e.expiry.weekday() == 4)
    return chain, exp


def market_view(sd: float, mean: float = F) -> View:
    """The view a flat market itself holds: lognormal with this mean and log sd."""
    median = mean * math.exp(-0.5 * sd * sd)
    return View(median * math.exp(-Z80 * sd), median * math.exp(Z80 * sd))


# ---- the view ----------------------------------------------------------------

def test_a_range_is_read_as_80_percent_likely():
    v = View(90_000, 110_000)
    assert v.median == pytest.approx(math.sqrt(90_000 * 110_000))
    assert v.below(110_000) - v.below(90_000) == pytest.approx(0.8)
    assert v.above(v.median) == pytest.approx(0.5)


def test_a_single_price_is_still_a_narrow_range():
    v = View(100_000, 100_000)
    assert v.sd > 0
    assert v.below(101_000) - v.below(99_000) > 0.9


@pytest.mark.parametrize("low, high", [(0, 100), (-5, 100), (200, 100), (100, math.inf)])
def test_a_view_needs_a_sensible_range(low, high):
    with pytest.raises(ValueError):
        View(low, high)


# ---- scoring ------------------------------------------------------------------

def test_no_trade_has_an_edge_when_your_view_is_the_markets_own():
    # Fees off, priced at the mark: under the market's own distribution, every option and
    # every combination of them is worth exactly what it costs.
    chain = flat_chain()
    t = year_fraction(EXPIRY, NOW)
    found = find_trades(chain, "29JAN27", market_view(VOL * math.sqrt(t)), price_at="mark", fee_rate=None)
    assert {i.kind for i in found.ideas} == set(KINDS)
    for idea in found.ideas:
        assert idea.expected_pnl == pytest.approx(0.0, abs=1e-6 * idea.max_loss + 1e-6), idea.title


def test_costs_make_every_trade_lose_on_average_with_no_view():
    t = year_fraction(EXPIRY, NOW)
    found = find_trades(flat_chain(spread=100.0), "29JAN27", market_view(VOL * math.sqrt(t)))
    assert found.ideas and all(i.expected_pnl < 0 for i in found.ideas)


def test_a_bullish_view_ranks_calls_first_and_a_bearish_one_puts():
    chain, exp = demo()
    up = find_trades(chain, exp.code, View(exp.forward * 1.06, exp.forward * 1.14))
    down = find_trades(chain, exp.code, View(exp.forward * 0.86, exp.forward * 0.94))
    assert up.ideas[0].kind in ("call", "call_spread")
    assert down.ideas[0].kind in ("put", "put_spread")
    # where you differ from the market, you think your trade more likely to pay than it does
    assert up.ideas[0].chance_view > up.ideas[0].chance_market
    assert [i.expected_return for i in up.ideas] == sorted((i.expected_return for i in up.ideas), reverse=True)


def test_numbers_match_the_position_analysis():
    # The finder's exact piecewise-line maths against Position's own scan, fees and smile included.
    chain, exp = demo()
    found = find_trades(chain, exp.code, View(exp.forward * 0.95, exp.forward * 1.1))
    smile = Smile.from_expiry(exp, chain.as_of)
    fees = FeeSchedule.bybit("BTC", exp.expiry, 0.0003)
    t = year_fraction(exp.expiry, chain.as_of)
    for idea in found.ideas:
        legs = []
        for item in idea.legs:
            e, q = chain.find(item["symbol"])
            side = 1 if item["side"] == "buy" else -1
            strike = next(r.strike for r in e.rows if q in (r.call, r.put))
            kind = OptionType.CALL if item["symbol"].split("-")[3] == "C" else OptionType.PUT
            legs.append(Leg(kind, strike, e.expiry, 1.0, side, q.ask if side == 1 else q.bid, q.mark_iv, q.symbol))
        p = Position(legs, fees, index=exp.forward, smile=smile)
        assert idea.net_premium == pytest.approx(p.net_premium)
        assert idea.max_loss == pytest.approx(p.max_loss(), rel=1e-9), idea.title
        if p.max_gain() is None:
            assert idea.max_gain is None
        else:
            assert idea.max_gain == pytest.approx(p.max_gain(), rel=1e-9), idea.title
        assert idea.breakevens == pytest.approx(p.breakevens(), rel=1e-9), idea.title
        assert idea.chance_market == pytest.approx(p.prob_profit_at_expiry(exp.forward, p.reference_vol(), t), abs=1e-9)


def test_the_markets_80_percent_range():
    chain, exp = demo()
    found = find_trades(chain, exp.code, View(exp.forward, exp.forward * 1.1))
    lo, hi = found.market_range
    assert lo < exp.forward < hi
    smile = Smile.from_expiry(exp, chain.as_of)
    assert smile is not None
    assert smile.prob_between(lo, hi) == pytest.approx(0.8, abs=1e-6)
    assert found.market_chance_in_range == pytest.approx(smile.prob_between(exp.forward, exp.forward * 1.1))


def test_only_options_with_a_price_to_trade_at_are_used():
    chain = flat_chain(spread=100.0)
    for exp in chain.expiries:
        for row in exp.rows:
            if row.strike != 100_000 and row.put is not None:
                row.put.bid = 0.0          # nobody bids for these puts, so none can be sold
    found = find_trades(chain, "29JAN27", View(85_000, 95_000))
    sold_puts = [leg["symbol"] for idea in found.ideas for leg in idea.legs
                 if leg["side"] == "sell" and leg["symbol"].endswith("-P-USDT")]
    assert sold_puts and all("-100000-" in s for s in sold_puts)


def test_an_unknown_expiry_is_a_key_error():
    chain, _ = demo()
    with pytest.raises(KeyError):
        find_trades(chain, "1JAN20", View(1, 2))


def test_it_reports_what_it_looked_at():
    found = find_trades(flat_chain(), "29JAN27", View(95_000, 105_000))
    assert found.considered > 100
    assert found.expiry_code == "29JAN27" and found.forward == pytest.approx(F)
    assert found.days == pytest.approx((EXPIRY - NOW) / timedelta(days=1))
