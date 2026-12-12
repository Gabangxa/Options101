import math
import random
import statistics
from datetime import datetime, timedelta, timezone

import pytest

from simple_options import OptionType, greeks, price, year_fraction
from simple_options.hedging import (
    HedgeCosts,
    HedgeRule,
    Summary,
    gbm_path,
    hedge_path,
    replay,
    simulate,
    whole_days_left,
)
from simple_options.market import BybitSource, DemoSource, parse_hourly_klines
from simple_options.position import Leg, Position

NOW = datetime(2026, 10, 24, 8, tzinfo=timezone.utc)
F = 100_000.0
IV = 0.5
FREE = HedgeCosts(fee_rate=0.0, funding_rate=0.0)
HOURLY = HedgeRule("time", every_hours=1)


def call(strike, days=30.0, iv=IV, qty=1.0, side=1):
    """A call bought (or, with ``side=-1``, sold) at its Black-76 value, expiring ``days`` after NOW."""
    expiry = NOW + timedelta(days=days)
    value = price(F, strike, year_fraction(expiry, NOW), iv, OptionType.CALL)
    return Leg(OptionType.CALL, strike, expiry, qty, side, value, iv)


def leg_delta(leg, forward, hour):
    return greeks(forward, leg.strike, year_fraction(leg.expiry, NOW + timedelta(hours=hour)),
                  leg.iv, leg.option_type).delta


def leg_value(leg, forward, hour):
    return price(forward, leg.strike, year_fraction(leg.expiry, NOW + timedelta(hours=hour)),
                 leg.iv, leg.option_type)


# ---- one path, by hand ---------------------------------------------------


def test_a_flat_path_without_costs_is_pure_time_decay():
    position = Position([call(F)])
    run = replay(position, NOW, F, [100.0] * 73, HOURLY, FREE)
    assert run.hedge == 0.0
    assert run.hedged == run.unhedged
    assert run.unhedged == pytest.approx(position.pnl(F, NOW + timedelta(hours=72)), rel=1e-9)
    assert run.unhedged < 0
    assert len(run.unhedged_marks) == 73
    assert run.prices == [F] * 73
    assert run.hedged_marks == run.unhedged_marks


def test_on_a_flat_path_the_fees_are_the_opening_and_closing_trades():
    position = Position([call(F)])
    rule = HedgeRule("band", band=0.10)
    fee = 0.00055
    free = replay(position, NOW, F, [100.0] * 73, rule, FREE)
    run = replay(position, NOW, F, [100.0] * 73, rule, HedgeCosts(fee, 0.0))
    opening = leg_delta(position.legs[0], F, 0)
    # three still days move an at-the-money delta far less than the band, so nothing is re-hedged
    assert run.trades == 2
    assert run.fees == pytest.approx(fee * F * (opening + opening), rel=1e-12)
    assert run.hedged == pytest.approx(free.hedged - run.fees, rel=1e-12)


def test_a_short_hourly_replay_matches_a_hand_calculation():
    leg = call(102_000, days=20)
    position = Position([leg])
    fee = 0.00055
    closes = [100.0, 101.0, 99.5, 100.5]
    run = replay(position, NOW, F, closes, HOURLY, HedgeCosts(fee, 0.0001))

    s0, s1, s2, s3 = (F * c / 100.0 for c in closes)
    # short the option's delta at hours 0, 1 and 2, then close the hedge at hour 3
    h0, h1, h2 = (-leg_delta(leg, s, hour) for hour, s in enumerate((s0, s1, s2)))
    assert h0 < 0
    hedge = h0 * (s1 - s0) + h1 * (s2 - s1) + h2 * (s3 - s2)
    fees = fee * (abs(h0) * s0 + abs(h1 - h0) * s1 + abs(h2 - h1) * s2 + abs(h2) * s3)
    unhedged = leg_value(leg, s3, 3) - leg.entry_price

    assert run.trades == 4
    assert run.hedge == pytest.approx(hedge, abs=1e-9)
    assert run.fees == pytest.approx(fees, abs=1e-9)
    assert run.funding == 0.0                     # the first funding time is hour 8
    assert run.unhedged == pytest.approx(unhedged, abs=1e-9)
    assert run.hedged == pytest.approx(unhedged + hedge - fees, abs=1e-9)
    # each hour is marked after that hour's trade
    after_hour_1 = (leg_value(leg, s1, 1) - leg.entry_price + h0 * (s1 - s0)
                    - fee * (abs(h0) * s0 + abs(h1 - h0) * s1))
    assert run.hedged_marks[1] == pytest.approx(after_hour_1, abs=1e-9)
    assert run.hedged_marks[-1] == run.hedged


@pytest.mark.parametrize("rate", [0.0001, -0.0001])
def test_funding_is_on_the_hedge_held_into_each_eighth_hour(rate):
    leg = call(F, days=20)
    position = Position([leg])
    closes = [100.0, 100.4, 100.9, 100.2, 99.8, 99.1, 99.6, 100.3, 100.8]
    run = replay(position, NOW, F, closes, HedgeRule("time", every_hours=4), HedgeCosts(0.0, rate))

    s = [F * c / 100.0 for c in closes]
    h0, h4 = -leg_delta(leg, s[0], 0), -leg_delta(leg, s[4], 4)
    assert run.trades == 3                        # opened, re-hedged at hour 4, closed at hour 8
    # charged at hour 8 on the hedge held through hour 7 to 8, before it is closed
    assert run.funding == pytest.approx(h4 * s[8] * rate, abs=1e-12)
    # a positive rate means longs pay shorts, so the short hedge is paid: negative funding paid
    assert (run.funding < 0) == (rate > 0)
    hedge = h0 * (s[4] - s[0]) + h4 * (s[8] - s[4])
    assert run.hedge == pytest.approx(hedge, abs=1e-9)
    assert run.hedged == pytest.approx(run.unhedged + hedge - run.funding, abs=1e-9)


def test_a_gap_to_the_strike_just_after_hedging_loses_more_than_the_premium():
    # out of the money with a little over three days left, so three days later it is hours from expiry
    leg = call(105_000, days=3.2)
    position = Position([leg])
    gap_then_still = [100.0] + [105.0] * 72
    run = replay(position, NOW, F, gap_then_still, HedgeRule("time", every_hours=24), FREE)
    # the short hedge loses its delta times the gap, and nothing moves after it
    assert run.hedge == pytest.approx(-leg_delta(leg, F, 0) * 5_000.0, rel=1e-12)
    # the option alone can never lose more than its premium; with the hedge it can
    assert run.unhedged > -position.net_premium
    assert run.hedged < -position.net_premium


def test_the_band_is_per_bought_option():
    rule = HedgeRule("band", band=0.10)
    costs = HedgeCosts(0.00055, 0.0)
    path = gbm_path(F, IV, 72, random.Random(7))
    one = hedge_path(Position([call(F)]), NOW, path, rule, costs)
    two = hedge_path(Position([call(F, qty=2.0)]), NOW, path, rule, costs)
    # twice the options drift twice as far against twice the band, so they re-hedge at the same hours
    assert one.trades == two.trades > 2
    assert two.fees == pytest.approx(2 * one.fees, rel=1e-12)


def test_the_band_counts_only_the_bought_options():
    # a debit spread is one bought option: its band is 0.10, not 0.10 for each of its two legs
    bought, sold = call(F, days=5), call(110_000, days=5, side=-1)

    def spread_delta(forward, hour):
        return leg_delta(bought, forward, hour) - leg_delta(sold, forward, hour)

    drift = abs(spread_delta(0.97 * F, 1) - spread_delta(F, 0))
    assert 0.10 < drift < 0.20
    run = replay(Position([bought, sold]), NOW, F, [100.0, 97.0, 97.0, 97.0], HedgeRule("band", band=0.10), FREE)
    assert run.trades == 3                        # opened, re-hedged after the 3% drop, closed


def test_once_a_day_for_three_days_is_four_trades():
    path = gbm_path(F, IV, 72, random.Random(3))
    run = hedge_path(Position([call(F)]), NOW, path, HedgeRule("time", every_hours=24), FREE)
    assert run.trades == 4                        # opened, re-hedged after one and two days, closed


def test_a_horizon_past_expiry_is_refused():
    position = Position([call(F, days=2.5)])
    assert whole_days_left(position, NOW) == 2
    with pytest.raises(ValueError, match="expiry"):
        simulate(position, NOW, F, IV, 3, HOURLY, FREE, paths=10)
    replay(position, NOW, F, [100.0] * 61, HOURLY, FREE)      # 60 hours runs right up to expiry
    with pytest.raises(ValueError, match="expiry"):
        replay(position, NOW, F, [100.0] * 62, HOURLY, FREE)


def test_rules_outside_their_range_are_refused():
    with pytest.raises(ValueError):
        HedgeRule("weekly")
    with pytest.raises(ValueError):
        HedgeRule("time", every_hours=0)
    with pytest.raises(ValueError):
        HedgeRule("band", band=0.0)


# ---- many simulated paths ------------------------------------------------

MC_PATHS = 2000
HORIZON_DAYS = 2


def hedged_mean_and_error(vol):
    sim = simulate(Position([call(F)]), NOW, F, vol, HORIZON_DAYS, HOURLY, FREE, paths=MC_PATHS)
    finals = sim.hedged_finals
    return sim, statistics.fmean(finals), statistics.stdev(finals) / math.sqrt(len(finals))


def test_hedging_at_the_implied_volatility_earns_nothing_on_average_and_removes_most_risk():
    sim, mean, error = hedged_mean_and_error(IV)
    assert abs(mean) < 3 * error
    assert statistics.stdev(sim.hedged_finals) < 0.1 * statistics.stdev(sim.unhedged_finals)


@pytest.mark.parametrize("vol", [IV + 0.15, IV - 0.15])
def test_the_hedged_mean_is_half_gamma_times_the_variance_gap(vol):
    sim, mean, error = hedged_mean_and_error(vol)
    t_exp, horizon = 30 / 365, HORIZON_DAYS / 365
    gamma = greeks(F, F, t_exp, IV, OptionType.CALL).gamma
    expected = 0.5 * gamma * F ** 2 * (vol ** 2 - IV ** 2) * horizon
    assert (mean > 0) == (vol > IV)
    # Two parts. Sampling noise: three standard errors, 1.3% to 3.3% of expected with these paths.
    # The formula: it reads gamma once, today, while gamma grows as expiry nears and falls as the
    # forward wanders off the strike; that is about 1% here (exact against expected, below), so
    # 3% of expected on top of the noise is room enough. The second line keeps the noise small.
    assert mean == pytest.approx(expected, abs=3 * error + 0.03 * abs(expected))
    assert 3 * error < 0.05 * abs(expected)

    # Exactly: the hedge's gains average zero on a martingale, so the mean is what the option is
    # expected to be worth after the horizon. Two lognormal stretches, at vol and then at the
    # leg's IV, price like one Black-76 option on their total variance.
    total_vol = math.sqrt((vol ** 2 * horizon + IV ** 2 * (t_exp - horizon)) / t_exp)
    exact = price(F, F, t_exp, total_vol, OptionType.CALL) - price(F, F, t_exp, IV, OptionType.CALL)
    assert mean == pytest.approx(exact, abs=3 * error)


def test_summaries_describe_the_finals():
    sim = simulate(Position([call(F)]), NOW, F, 0.6, 3, HedgeRule("time", every_hours=8),
                   HedgeCosts(0.00055, 0.0001), paths=200)
    for summary, finals in ((sim.hedged, sim.hedged_finals), (sim.unhedged, sim.unhedged_finals)):
        assert len(finals) == sim.paths == 200
        assert summary.mean == pytest.approx(statistics.fmean(finals))
        assert summary.median == pytest.approx(statistics.median(finals))
        assert (summary.worst, summary.best) == (min(finals), max(finals))
        assert summary.worst <= summary.p5 <= summary.median <= summary.p95 <= summary.best
        assert summary.prob_profit == sum(1 for x in finals if x > 0) / 200
    assert sim.trades == 10                        # opened, re-hedged 8 times, closed
    assert sim.fees > 0
    assert sim.funding < 0                         # short hedges are paid a positive rate


def test_a_summary_cuts_at_the_5th_and_95th_percentiles():
    summary = Summary.of([x - 50.0 for x in range(1, 101)])      # -49 to 50
    # inclusive cuts: the 5% mark is 5% of the way along the 99 gaps from lowest to highest
    assert (summary.p5, summary.median, summary.p95) == pytest.approx((-44.05, 0.5, 45.05))
    assert (summary.worst, summary.best, summary.mean, summary.prob_profit) == (-49.0, 50.0, 0.5, 0.5)


def test_the_same_inputs_give_the_same_numbers_and_every_rule_sees_the_same_paths():
    position = Position([call(F)])
    costs = HedgeCosts(0.00055, 0.0001)
    daily = simulate(position, NOW, F, 0.6, 3, HedgeRule("time", every_hours=24), costs, paths=50)
    again = simulate(position, NOW, F, 0.6, 3, HedgeRule("time", every_hours=24), costs, paths=50)
    assert daily == again
    banded = simulate(position, NOW, F, 0.6, 3, HedgeRule("band", band=0.05), costs, paths=50)
    assert banded.unhedged_finals == daily.unhedged_finals
    assert banded.hedged_finals != daily.hedged_finals


def test_a_wider_band_trades_less():
    position = Position([call(F)])
    trades = [
        simulate(position, NOW, F, IV, 3, HedgeRule("band", band=band), FREE, paths=100).trades
        for band in (0.05, 0.10, 0.20)
    ]
    assert trades[0] > trades[1] > trades[2] >= 2


def test_simulated_paths_start_at_the_forward_and_step_hourly():
    path = gbm_path(F, IV, 48, random.Random(1))
    assert len(path) == 49 and path[0] == F
    assert all(p > 0 for p in path)


def test_simulated_forwards_average_today_s_forward():
    # The forward is a martingale, as Black-76 assumes. At this volatility, ten days of paths without
    # the drift correction would average about 5.6% high, and with its sign flipped 11% low: seven
    # standard errors or more either way.
    rng = random.Random(5)
    ends = [gbm_path(F, 2.0, 240, rng)[-1] / F for _ in range(2000)]
    error = statistics.stdev(ends) / math.sqrt(len(ends))
    assert abs(statistics.fmean(ends) - 1) < 3 * error


# ---- hourly closes ---------------------------------------------------------

HOUR_MS = 3_600_000
# 14:20 UTC on Bybit's clock, so the 14:00 candle is still forming
FORMING_MS = int(datetime(2026, 10, 25, 14, tzinfo=timezone.utc).timestamp() * 1000)
SERVER_MS = FORMING_MS + 20 * 60_000


def hourly_body(closes, retcode=0, msg="OK"):
    """A Bybit kline body: one completed hour per close, then the forming hour, newest first."""
    rows = [[str(FORMING_MS), "1", "1", "1", "999.0", "0", "0"]]
    for age, close in enumerate(reversed(closes), start=1):
        rows.append([str(FORMING_MS - age * HOUR_MS), "1", "1", "1", str(close), "0", "0"])
    return {"retCode": retcode, "retMsg": msg, "result": {"list": rows}, "time": SERVER_MS}


def test_hourly_klines_drop_the_forming_hour_and_run_oldest_first():
    closes = parse_hourly_klines(hourly_body([101.0, 102.0, 103.0]))
    assert [c.close for c in closes] == [101.0, 102.0, 103.0]
    assert [c.hour.hour for c in closes] == [11, 12, 13]
    assert closes[-1].hour == datetime(2026, 10, 25, 13, tzinfo=timezone.utc)


def test_hourly_klines_with_a_missing_hour_are_refused():
    body = hourly_body([101.0, 102.0, 103.0, 104.0])
    del body["result"]["list"][2]                 # the 12:00 candle
    with pytest.raises(RuntimeError, match="12:00"):
        parse_hourly_klines(body)


def test_hourly_klines_with_an_hour_listed_twice_are_refused():
    body = hourly_body([101.0, 102.0, 103.0])
    rows = body["result"]["list"]
    rows.insert(2, list(rows[2]))                 # the 12:00 candle again
    with pytest.raises(RuntimeError, match="12:00 UTC hour listed twice"):
        parse_hourly_klines(body)


@pytest.mark.parametrize("close", ["NaN", "Infinity", "0"])
def test_hourly_klines_with_a_close_that_is_not_a_price_are_refused(close):
    body = hourly_body([101.0, 102.0, 103.0])
    body["result"]["list"][2][4] = close
    with pytest.raises(RuntimeError, match="not a price"):
        parse_hourly_klines(body)


def test_hourly_klines_reject_a_malformed_body_as_a_bybit_error():
    with pytest.raises(RuntimeError, match="expected shape"):
        parse_hourly_klines({"retCode": 0, "result": {"list": [["oops"]]}, "time": SERVER_MS})


def test_live_hourly_history_fetches_one_extra_candle_and_is_cached(fake_bybit):
    url, state = fake_bybit
    state["body"] = hourly_body([100.0 + i for i in range(10)])
    source = BybitSource(base_url=url)
    past = source.hourly_history("ETH", hours=4)
    assert (past.coin, past.symbol, past.source) == ("ETH", "ETHUSDT", "live")
    # the fake answers with only as many rows as asked for, so this shows the forming hour is fetched on top
    assert [c.close for c in past.closes] == [106.0, 107.0, 108.0, 109.0]
    assert past.closes[-1].hour == datetime(2026, 10, 25, 13, tzinfo=timezone.utc)
    request = state["requests"][0]
    assert "symbol=ETHUSDT" in request and "interval=60" in request and "limit=5" in request
    source.hourly_history("ETH", hours=4)
    assert len(state["requests"]) == 1


def test_live_hourly_history_for_a_coin_without_a_perpetual_is_a_key_error(fake_bybit):
    url, state = fake_bybit
    state["body"] = hourly_body([], retcode=10001, msg="params error: Symbol Is Invalid")
    with pytest.raises(KeyError):
        BybitSource(base_url=url).hourly_history("NOPE", hours=24)


def test_demo_hourly_history_is_steady_unbroken_and_ends_with_the_last_full_hour():
    first, again = DemoSource().hourly_history("BTC", 169), DemoSource().hourly_history("BTC", 169)
    assert first.closes == again.closes
    assert len(first.closes) == 169
    this_hour = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    assert first.closes[-1].hour == this_hour - timedelta(hours=1)
    hours = [c.hour for c in first.closes]
    assert all(b - a == timedelta(hours=1) for a, b in zip(hours, hours[1:]))
    nearest = DemoSource().chain("BTC").expiries[0]
    assert first.closes[-1].close == pytest.approx(nearest.forward, rel=0.01)
    atm_iv = min(nearest.rows, key=lambda r: abs(r.strike - nearest.forward)).call.mark_iv
    returns = [math.log(b.close / a.close) for a, b in zip(first.closes, first.closes[1:])]
    realized = math.sqrt(365 * 24 * sum(r * r for r in returns) / len(returns))
    assert 0.5 * atm_iv < realized < 1.5 * atm_iv
    with pytest.raises(KeyError):
        DemoSource().hourly_history("NOPE", 24)
