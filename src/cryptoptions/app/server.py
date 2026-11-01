"""FastAPI server: serves the web app and a small JSON API over the core."""

from __future__ import annotations

import urllib.error
from dataclasses import asdict
from datetime import timedelta, timezone
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..gamma import breakeven_move, daily_moves_pct, gross_gamma, realized_vol, rms_move_pct
from ..hedging import (
    FUNDING_PCT,
    MAX_DAYS,
    TAKER_FEE_PCT,
    HedgeCosts,
    HedgeRule,
    paths_for,
    replay,
    simulate,
    whole_days_left,
)
from ..market import BybitSource, Chain, DemoSource
from ..position import FeeSchedule, Leg, Position, PositionError
from ..symbols import parse_symbol

STATIC = Path(__file__).parent / "static"
# Daily moves shown against the break-even line; one more close than that is fetched.
HISTORY_MOVES = 30


class LegIn(BaseModel):
    symbol: str
    side: str = Field(pattern="^(buy|sell)$")
    quantity: float = Field(gt=0, le=10_000)


class AnalyzeIn(BaseModel):
    coin: str
    legs: list[LegIn]
    move_pct: float = Field(0.0, ge=-95, le=500)
    days_elapsed: float = Field(0.0, ge=0)
    iv_change: float = Field(0.0, ge=-90, le=200)
    price_at: str = Field("market", pattern="^(market|mark)$")
    include_fees: bool = True
    fee_rate_pct: float = Field(0.03, ge=0, le=1)   # trading fee rate, percent of the index price


class HedgeSimIn(BaseModel):
    coin: str
    legs: list[LegIn]
    price_at: str = Field("market", pattern="^(market|mark)$")
    mode: str = Field(pattern="^(simulated|replay)$")
    days: int = Field(ge=1, le=MAX_DAYS)
    rule: str = Field(pattern="^(time|band)$")
    every_hours: Literal[1, 4, 8, 24] = 24
    band: Literal[0.05, 0.10, 0.20] = 0.10        # delta per bought option
    vol: float | None = None     # decimal; checked, and used, in simulated mode only
    fee_pct: float = Field(TAKER_FEE_PCT, ge=0, le=1)
    funding_pct: float = Field(FUNDING_PCT, ge=-1, le=1)


def position_from_legs(
    chain: Chain, legs: list[LegIn], price_at: str, fee_rate: float | None = None,
) -> tuple[Position, float, list[dict]]:
    """The position the legs describe, entered at today's prices, with its forward and each leg's details.

    Analyze and the hedge simulator both build positions here, so they price them the same way.
    ``fee_rate`` is Bybit's option trading fee rate as a decimal; None leaves option fees out.
    """
    built: list[Leg] = []
    forward = None
    details = []
    for item in legs:
        try:
            expiry, quote = chain.find(item.symbol)
        except KeyError as exc:
            raise HTTPException(
                409, f"{item.symbol} is no longer listed. Remove it and pick another strike."
            ) from exc
        if quote.mark_iv <= 0:
            raise HTTPException(
                409,
                f"Bybit has no implied volatility for {item.symbol} right now, so it cannot be valued. "
                "Try another strike.",
            )
        parsed = parse_symbol(item.symbol)
        side = 1 if item.side == "buy" else -1
        if price_at == "mark":
            entry = quote.mark
        else:
            entry = quote.ask if side == 1 else quote.bid
            if entry <= 0:
                raise HTTPException(
                    409,
                    f"Nobody is currently {'selling' if side == 1 else 'bidding for'} "
                    f"{item.symbol}, so there is no price to {item.side} at. Try another strike "
                    "or switch pricing to mark.",
                )
        built.append(Leg(parsed.option_type, parsed.strike, parsed.expiry, item.quantity,
                         side, entry, quote.mark_iv, item.symbol))
        forward = expiry.forward
        details.append({
            "symbol": item.symbol, "side": item.side, "quantity": item.quantity,
            "strike": parsed.strike, "type": parsed.option_type.value,
            "entry_price": entry, "mark": quote.mark, "mark_iv": quote.mark_iv,
            "spread_iv_points": quote.spread_iv_points,
        })
    fees = FeeSchedule.bybit(chain.coin, built[0].expiry, fee_rate) if fee_rate is not None and built else None
    try:
        position = Position(built, fees, index=forward)
    except PositionError as exc:
        raise HTTPException(422, str(exc)) from exc
    return position, forward, details


def create_app(demo: bool = False) -> FastAPI:
    source = DemoSource() if demo else BybitSource()
    app = FastAPI(title="Options101", docs_url="/api/docs", redoc_url=None)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc: RequestValidationError):
        # FastAPI's own answer repeats the input, and a NaN or Infinity from the body cannot be
        # written back as JSON, so the request would fail with a 500. Where and why is all the page reads.
        detail = [{"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": detail})

    def from_source(fetch, not_found: str):
        # One mapping from source errors to HTTP errors, shared by every endpoint that reads the market.
        try:
            return fetch()
        except KeyError as exc:
            raise HTTPException(404, not_found) from exc
        except urllib.error.HTTPError as exc:
            # Before URLError, which it subclasses: Bybit was reached and answered with an error status.
            raise HTTPException(502, f"Bybit answered with an error: HTTP {exc.code} {exc.reason}.") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise HTTPException(
                503,
                "Could not reach Bybit. Check your internet connection, or start the app "
                "with --demo to use sample data.",
            ) from exc
        except RuntimeError as exc:
            raise HTTPException(502, str(exc)) from exc

    def load_chain(coin: str):
        return from_source(lambda: source.chain(coin.upper()), f"No options found for {coin}.")

    @app.get("/api/status")
    def status():
        return {"source": source.name}

    @app.get("/api/coins")
    def coins():
        try:
            return {"source": source.name, "coins": source.coins()}
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise HTTPException(503, "Could not reach Bybit. Start the app with --demo to use sample data.") from exc

    @app.get("/api/chain/{coin}")
    def chain(coin: str):
        return load_chain(coin).to_dict()

    @app.get("/api/history/{coin}")
    def history(coin: str):
        coin = coin.upper()
        past = from_source(
            lambda: source.history(coin, days=HISTORY_MOVES + 1),
            f"No daily price history found for {coin}.",
        )
        closes = [c.close for c in past.closes]
        moves = daily_moves_pct(closes)
        # Each move belongs to the day it ended on, so the oldest close only anchors the first move.
        shown = list(zip(past.closes[1:], moves))[-HISTORY_MOVES:]
        return {
            "coin": past.coin,
            "symbol": past.symbol,
            "source": past.source,
            "as_of": past.as_of.isoformat(),
            "days": [{"date": c.date.isoformat(), "close": c.close, "move_pct": m} for c, m in shown],
            "realized_vol_7d": realized_vol(closes, 7),
            "realized_vol_30d": realized_vol(closes, 30),
            "rms_daily_move_pct_30d": rms_move_pct(closes, 30),
        }

    @app.post("/api/analyze")
    def analyze(body: AnalyzeIn):
        chain = load_chain(body.coin)
        fee_rate = body.fee_rate_pct / 100 if body.include_fees else None
        position, forward, details = position_from_legs(chain, body.legs, body.price_at, fee_rate)
        fees = position.fees if position.fees_on else None

        result = position.analyze(
            forward, chain.as_of, move_pct=body.move_pct,
            days_elapsed=body.days_elapsed, iv_change=body.iv_change,
        )
        # Optional overlay, read from today's Greeks. It only adds numbers; the position is unchanged.
        today = result.now
        move = breakeven_move(today.gamma, today.theta, gross_gamma(position, forward, chain.as_of))
        out = asdict(result)
        out.update({
            "legs": details,
            "forward": forward,
            "expiry": position.expiry.astimezone(timezone.utc).isoformat(),
            "as_of": chain.as_of.isoformat(),
            "reference_iv": position.reference_vol(),
            "source": chain.source,
            "gamma_trading": {
                "long_gamma": move is not None,
                "breakeven_move": move,
                "breakeven_move_pct": None if move is None else 100.0 * move / forward,
                "gamma": today.gamma,
                "theta": today.theta,
            },
            "fee_rate_pct": body.fee_rate_pct if fees else 0.0,
            "delivery_fee_rate_pct": fees.delivery_rate * 100 if fees else 0.0,
            "delivery_fee_applies": bool(fees and fees.charge_delivery),
        })
        return out

    @app.post("/api/hedge-sim")
    def hedge_sim(body: HedgeSimIn):
        # Optional analysis: it runs the position along price paths and changes nothing about it.
        if body.mode == "simulated":
            if body.vol is None:
                raise HTTPException(422, "Choose a volatility for the simulated prices to move at.")
            # written so that NaN fails it too
            if not 0.05 <= body.vol <= 3.0:
                raise HTTPException(422, "Choose a volatility from 5% to 300%.")
        chain = load_chain(body.coin)
        position, forward, _ = position_from_legs(chain, body.legs, body.price_at)
        days_left = whole_days_left(position, chain.as_of)
        if body.days > days_left:
            raise HTTPException(422, _too_close_to_expiry(days_left))
        rule = HedgeRule(body.rule, body.every_hours, body.band)
        costs = HedgeCosts(fee_rate=body.fee_pct / 100.0, funding_rate=body.funding_pct / 100.0)
        premium = position.net_premium
        out = {
            "mode": body.mode,
            "coin": chain.coin,
            "source": chain.source,
            "as_of": chain.as_of.isoformat(),
            "forward": forward,
            "premium": premium,
            "days": body.days,
            "rule": body.rule,
            "every_hours": body.every_hours,
            "band": body.band,
            "vol": body.vol if body.mode == "simulated" else None,
            "fee_pct": body.fee_pct,
            "funding_pct": body.funding_pct,
        }

        if body.mode == "simulated":
            sim = simulate(position, chain.as_of, forward, body.vol, body.days, rule, costs, paths=paths_for(position))
            out.update({
                # A bought option alone never loses more than its premium; hedged, it can.
                "worst_exceeds_premium": sim.hedged.worst < -premium,
                "paths": sim.paths,
                "hedged": asdict(sim.hedged),
                "unhedged": asdict(sim.unhedged),
                "costs": {"fees": sim.fees, "funding": sim.funding, "trades": sim.trades},
                "finals": {"hedged": sim.hedged_finals, "unhedged": sim.unhedged_finals},
            })
            return out

        hours = 24 * body.days
        # One more close than hours: the oldest only anchors the first move.
        past = from_source(
            lambda: source.hourly_history(chain.coin, hours=hours + 1),
            f"No hourly price history found for {chain.coin}.",
        )
        if len(past.closes) < hours + 1:
            raise HTTPException(422, _too_little_history(len(past.closes) - 1, past.symbol, body.days))
        run = replay(position, chain.as_of, forward, [c.close for c in past.closes], rule, costs)
        # Each candle's close is struck at the end of its hour.
        struck = [c.hour + timedelta(hours=1) for c in past.closes]
        out.update({
            "worst_exceeds_premium": run.hedged < -premium,
            "window": {"start": struck[0].isoformat(), "end": struck[-1].isoformat()},
            "hedged": run.hedged,
            "unhedged": run.unhedged,
            "costs": {"fees": run.fees, "funding": run.funding, "trades": run.trades},
            "path": {
                "hours": list(range(hours + 1)),
                "price": run.prices,
                "hedged": run.hedged_marks,
                "unhedged": run.unhedged_marks,
            },
        })
        return out

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    return app


def _too_little_history(moves: int, symbol: str, days: int) -> str:
    # a perpetual listed within the hour has no completed move at all
    if moves < 1:
        return f"Bybit has no hourly price moves for {symbol} yet, so there is nothing to replay."
    hours = "1 hour" if moves == 1 else f"{moves} hours"
    if days == 1:
        return f"Bybit has only {hours} of {symbol} price moves, less than a day, so there is nothing to replay yet."
    return f"Bybit has only {hours} of {symbol} price moves, fewer than {days} days. Choose fewer days."


def _too_close_to_expiry(days_left: int) -> str:
    # In whole days: "expires in 2.0 days, at most 1 day" is what rounding 1.97 days would say.
    if days_left < 1:
        return "This position expires in less than a day, so there is no whole day left to hedge over."
    plural = "" if days_left == 1 else "s"
    return (
        f"This position expires in under {days_left + 1} days, so the hedge can be simulated for "
        f"at most {days_left} day{plural}. Choose fewer days."
    )
