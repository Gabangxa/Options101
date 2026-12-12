import math
from datetime import datetime, timedelta, timezone

import pytest

from simple_options import OptionType, price
from simple_options.black76 import norm_cdf
from simple_options.market import DemoSource
from simple_options.position import Leg, Position
from simple_options.smile import Smile, VolRule

NOW = datetime(2026, 12, 7, 8, tzinfo=timezone.utc)
EXP = NOW + timedelta(days=30)
F = 100_000.0
T = 30 / 365
STRIKES = [60_000 + 2_500 * i for i in range(33)]       # 60k to 140k


def put_skew(k: float) -> float:
    """A typical crypto smile in log moneyness: puts dearer than calls, wings up."""
    return 0.55 - 0.25 * k + 0.6 * k * k


def skewed() -> Smile:
    return Smile.from_points(F, T, STRIKES, [put_skew(math.log(k / F)) for k in STRIKES])


def flat(vol: float = 0.5) -> Smile:
    return Smile.from_points(F, T, STRIKES, [vol] * len(STRIKES))


def leg(kind, strike, side=1, iv=None, smile=None):
    k = OptionType.parse(kind)
    vol = iv if iv is not None else (smile or skewed()).iv(strike)
    return Leg(k, strike, EXP, 1.0, side, price(F, strike, T, vol, k), vol)


# ---- the curve ----------------------------------------------------------------

def test_curve_passes_through_quotes_and_is_flat_beyond_them():
    s = skewed()
    for k in STRIKES:
        assert s.iv(k) == pytest.approx(put_skew(math.log(k / F)), abs=1e-12)
    assert s.iv(10_000) == pytest.approx(s.iv(STRIKES[0]))
    assert s.iv(500_000) == pytest.approx(s.iv(STRIKES[-1]))


def test_curve_does_not_overshoot_between_quotes():
    s = Smile.from_points(F, T, [80_000, 90_000, 100_000, 110_000], [0.70, 0.52, 0.50, 0.50])
    for i in range(1, 400):
        k = 80_000 + 30_000 * i / 400
        assert 0.50 - 1e-12 <= s.iv(k) <= 0.70 + 1e-12
    # flat between two equal quotes, where an ordinary cubic spline would dip
    assert s.iv(105_000) == pytest.approx(0.50)


def test_one_quote_is_a_flat_smile():
    s = Smile.from_points(F, T, [100_000], [0.6])
    assert s.iv(50_000) == s.iv(150_000) == 0.6


def test_smile_needs_a_positive_iv():
    with pytest.raises(ValueError):
        Smile.from_points(F, T, [100_000], [0.0])


def test_demo_chain_smile_matches_out_of_the_money_quotes():
    chain = DemoSource().chain("BTC")
    exp = next(e for e in chain.expiries if e.days >= 7)
    s = Smile.from_expiry(exp, chain.as_of)
    assert s is not None
    for row in exp.rows:
        q = row.put if row.strike < exp.forward else row.call
        assert q is not None
        assert s.iv(row.strike) == pytest.approx(q.mark_iv, abs=1e-12)


# ---- probabilities --------------------------------------------------------------

@pytest.mark.parametrize("x", [75_000, 90_000, 98_000, 100_000, 104_000, 115_000, 130_000])
def test_prob_above_is_minus_the_slope_of_call_prices_across_strikes(x):
    # Independent check: price calls on the smile at neighbouring strikes and difference them.
    s = skewed()
    h = 1.0

    def call(k):
        return price(F, k, T, s.iv(k), OptionType.CALL)

    assert s.prob_above(x) == pytest.approx(-(call(x + h) - call(x - h)) / (2 * h), abs=2e-5)


def test_flat_smile_gives_the_lognormal_probability():
    s = flat(0.5)
    sd = 0.5 * math.sqrt(T)
    for x in (80_000, 100_000, 125_000):
        assert s.prob_above(x) == pytest.approx(norm_cdf((math.log(F / x) - 0.5 * sd * sd) / sd), abs=1e-12)


def test_probabilities_fall_from_one_to_zero():
    s = skewed()
    xs = [1_000 * i for i in range(1, 400)]
    ps = [s.prob_above(x) for x in xs]
    assert ps[0] == pytest.approx(1.0, abs=1e-6) and ps[-1] == pytest.approx(0.0, abs=1e-6)
    # Inside the quoted strikes, apart from the outermost interval on each side, the
    # smile prices no negative probability.
    inner = [p for x, p in zip(xs, ps) if STRIKES[1] <= x <= STRIKES[-2]]
    assert all(b <= a + 1e-12 for a, b in zip(inner, inner[1:]))
    # Bending the smile flat beyond the last quotes costs only a little probability.
    assert all(b <= a + 0.02 for a, b in zip(ps, ps[1:]))


def test_put_skew_makes_a_deep_fall_less_likely_than_one_volatility_suggests():
    # For a put at 90k, its own IV alone overstates the chance of ending below it:
    # the skew's slope moves probability from just below the strike out into the far tail.
    s = skewed()
    vol = s.iv(90_000)
    sd = vol * math.sqrt(T)
    lognormal_below = norm_cdf((math.log(90_000 / F) + 0.5 * sd * sd) / sd)
    assert 1 - s.prob_above(90_000) < lognormal_below - 0.01


def test_prob_between():
    s = skewed()
    assert s.prob_between(90_000, 110_000) == pytest.approx(s.prob_above(90_000) - s.prob_above(110_000))
    assert s.prob_between(110_000, 90_000) == 0.0


# ---- how IV responds to the price ---------------------------------------------

def test_strike_rule_keeps_every_strikes_iv():
    s = skewed()
    for k in (85_000, 100_000, 120_000):
        for new in (70_000, 100_000, 140_000):
            assert s.iv_after_move(k, new, VolRule.STRIKE) == pytest.approx(s.iv(k))


def test_moneyness_rule_keeps_at_the_money_iv():
    s = skewed()
    for new in (80_000, 95_000, 120_000):
        assert s.iv_after_move(new, new, VolRule.MONEYNESS) == pytest.approx(s.iv(F))


def test_skew_rule_moves_iv_along_the_skew_and_atm_twice_as_far():
    # Linear in log moneyness, away from the flattened ends: the rule's exact shape shows.
    strikes = [50_000 + 1_000 * i for i in range(101)]
    s = Smile.from_points(F, T, strikes, [0.5 - 0.2 * math.log(k / F) for k in strikes])
    move = math.log(95_000 / F)
    fixed = s.iv_after_move(100_000, 95_000, VolRule.SKEW) - s.iv(100_000)
    atm = s.iv_after_move(95_000, 95_000, VolRule.SKEW) - s.iv(F)
    assert fixed == pytest.approx(-0.2 * move, rel=1e-6)     # a fall lifts a fixed strike's IV
    assert atm == pytest.approx(2 * fixed, rel=1e-6)


def test_vol_rule_accepts_its_name():
    assert skewed().iv_after_move(90_000, 95_000, "skew") == skewed().iv_after_move(90_000, 95_000, VolRule.SKEW)


# ---- positions on a smile ---------------------------------------------------------

def test_todays_values_do_not_depend_on_the_rule():
    s = skewed()
    legs = [leg("P", 95_000, smile=s), leg("C", 110_000, smile=s)]
    base = Position(legs)
    for rule in VolRule:
        p = Position(legs, smile=s, vol_rule=rule)
        assert p.pnl(F, NOW) == pytest.approx(base.pnl(F, NOW), abs=1e-9)
        assert p.evaluate(F, NOW).ivs == pytest.approx([l.iv for l in legs])


def test_strike_rule_and_flat_smile_reproduce_fixed_iv_scenarios():
    s = skewed()
    legs = [leg("P", 95_000, smile=s)]
    base = Position(legs)
    on_strike = Position(legs, smile=s, vol_rule=VolRule.STRIKE)
    on_flat = Position([leg("P", 95_000, iv=0.5)], smile=flat(0.5), vol_rule=VolRule.SKEW)
    flat_base = Position([leg("P", 95_000, iv=0.5)])
    at = NOW + timedelta(days=5)
    for fwd in (80_000, 95_000, 120_000):
        assert on_strike.pnl(fwd, at, -3) == pytest.approx(base.pnl(fwd, at, -3), abs=1e-9)
        assert on_flat.pnl(fwd, at, 2) == pytest.approx(flat_base.pnl(fwd, at, 2), abs=1e-9)


def test_skew_rule_lifts_a_bought_puts_value_in_a_fall():
    s = skewed()
    legs = [leg("P", 95_000, smile=s)]
    skew = Position(legs, smile=s, vol_rule=VolRule.SKEW)
    strike = Position(legs, smile=s, vol_rule=VolRule.STRIKE)
    at = NOW + timedelta(days=3)
    assert skew.pnl(88_000, at) > strike.pnl(88_000, at) + 50
    point = skew.evaluate(88_000, at, 0.0, NOW)
    assert point.ivs[0] > legs[0].iv
    # and the volatility lever still adds on top
    assert skew.evaluate(88_000, at, 5.0, NOW).ivs[0] == pytest.approx(point.ivs[0] + 0.05)


def test_chance_of_profit_reads_the_smile():
    s = skewed()
    put = leg("P", 90_000, smile=s)
    p = Position([put], smile=s)
    (be,) = p.breakevens()
    assert p.analyze(F, NOW).prob_profit_at_expiry == pytest.approx(1 - s.prob_above(be), abs=1e-9)


def test_chance_of_profit_on_a_flat_smile_matches_the_single_volatility():
    legs = [leg("C", 100_000, iv=0.5), leg("P", 100_000, iv=0.5)]
    with_smile = Position(legs, smile=flat(0.5)).analyze(F, NOW).prob_profit_at_expiry
    without = Position(legs).analyze(F, NOW).prob_profit_at_expiry
    assert with_smile == pytest.approx(without, abs=1e-9)
