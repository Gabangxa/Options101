"""Open interest and the implied volatility index from Deribit's public API: read only, no key.

Deribit holds most of the crypto option market's open contracts (about twelve
times Bybit's in BTC, December 2026), so where traders are positioned is read
from both exchanges. Simple Options only reads here; nothing is ever traded on Deribit.

Deribit lists BTC and ETH options settled in the coin itself (``BTC-18DEC26-50000-C``)
and, for these and several other coins, options settled in USDC
(``XRP_USDC-26MAR27-1d45-C``, where ``d`` is the decimal point). Open interest
is in coins for both, as on Bybit, so the two add up.
"""

from __future__ import annotations

import json
import math
import random
import re
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timezone

from .black76 import OptionType
from .market import _DEMO_MARKETS, DEMO_OPEN_INTEREST_USD, DemoSource, demo_open_interest
from .symbols import _MONTHS

DERIBIT_URL = "https://www.deribit.com/api/v2"
# Open interest moves slowly; the volatility index is read as daily closes.
BOOK_CACHE_SECONDS = 60.0
INDEX_CACHE_SECONDS = 3600.0
INDEX_DAYS = 365
# Coins whose options Deribit also settles in the coin itself. Every coin it lists has USDC-settled options.
INVERSE = ("BTC", "ETH")
# Coins with a Deribit volatility index (DVOL: the implied volatility 30 days ahead).
VOL_INDEX = ("BTC", "ETH")

_NAME_RE = re.compile(
    r"^(?P<base>[A-Z0-9]+)(?:_USDC)?-(?P<day>\d{1,2})(?P<month>[A-Z]{3})(?P<year>\d{2})-"
    r"(?P<strike>\d+(?:d\d+)?)-(?P<kind>[CP])$"
)


class DeribitError(RuntimeError):
    """Deribit answered, but not with the data asked for."""


@dataclass(frozen=True)
class VenueInterest:
    """Open contracts in one option, in coins."""
    coin: str
    expiry: date
    strike: float
    kind: OptionType
    open_interest: float


def parse_name(name: str) -> tuple[str, date, float, OptionType] | None:
    """Coin, expiry date, strike and kind of a Deribit option name; None for anything else."""
    match = _NAME_RE.match(name)
    month = _MONTHS.get(match["month"]) if match else None
    if not match or month is None:
        return None
    try:
        expiry = date(2000 + int(match["year"]), month, int(match["day"]))
    except ValueError:
        return None
    return match["base"], expiry, float(match["strike"].replace("d", ".")), OptionType.parse(match["kind"])


def parse_book(rows: list, coin: str) -> list[VenueInterest]:
    """The ``coin`` options in a ``get_book_summary_by_currency`` result with open contracts."""
    if not isinstance(rows, list):
        raise DeribitError("Deribit's book summary was not a list")
    out = []
    for row in rows:
        try:
            parsed = parse_name(row["instrument_name"])
            contracts = float(row.get("open_interest") or 0.0)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise DeribitError(f"Deribit's book summary was not in the expected shape ({exc!r})") from exc
        if parsed is None or parsed[0] != coin or not (math.isfinite(contracts) and contracts > 0):
            continue
        out.append(VenueInterest(coin, parsed[1], parsed[2], parsed[3], contracts))
    return out


def parse_index(result: dict) -> list[float]:
    """Daily closes of a ``get_volatility_index_data`` result, oldest first."""
    try:
        candles = sorted((int(row[0]), float(row[4])) for row in result["data"])
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise DeribitError(f"Deribit's volatility index was not in the expected shape ({exc!r})") from exc
    closes = [close for _, close in candles]
    if any(not (math.isfinite(c) and c > 0) for c in closes):
        raise DeribitError("Deribit sent a volatility index value that is not a volatility")
    return closes


class DeribitSource:
    name = "Deribit"

    def __init__(self, base_url: str = DERIBIT_URL):
        self.base_url = base_url
        self._cache: dict[str, tuple[float, object]] = {}
        self._lock = threading.Lock()

    def _get(self, method: str, params: dict):
        url = f"{self.base_url}/public/{method}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"User-Agent": "simple-options/0.2"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            try:
                body = json.load(resp)
            except ValueError as exc:
                raise DeribitError(f"Deribit {method} did not answer with JSON") from exc
        if not isinstance(body, dict):
            raise DeribitError(f"Deribit {method} did not answer with a JSON object")
        if "error" in body:
            error = body["error"] if isinstance(body["error"], dict) else {}
            raise DeribitError(f"Deribit {method} returned {error.get('code')}: {error.get('message')}")
        if "result" not in body:
            raise DeribitError(f"Deribit {method} answered without a result")
        return body["result"]

    def _cached(self, key: str, loader, ttl: float):
        with self._lock:
            hit = self._cache.get(key)
            if hit and time.monotonic() - hit[0] < ttl:
                return hit[1]
        value = loader()
        with self._lock:
            self._cache[key] = (time.monotonic(), value)
        return value

    def _book(self, currency: str) -> list:
        return self._cached(
            f"book:{currency}", lambda: self._get("get_book_summary_by_currency", {"currency": currency, "kind": "option"}),
            BOOK_CACHE_SECONDS,
        )

    def open_interest(self, coin: str) -> list[VenueInterest]:
        """Every ``coin`` option on Deribit with open contracts; empty if Deribit lists none."""
        rows = parse_book(self._book("USDC"), coin)      # one answer covers every coin's USDC options
        if coin in INVERSE:
            rows += parse_book(self._book(coin), coin)
        return rows

    def vol_index(self, coin: str) -> list[float] | None:
        """The last year of daily closes of the coin's DVOL, oldest first; None if it has none."""
        if coin not in VOL_INDEX:
            return None

        def load():
            now_ms = int(time.time() * 1000)
            return parse_index(self._get("get_volatility_index_data", {
                "currency": coin, "resolution": "1D",
                "start_timestamp": now_ms - (INDEX_DAYS + 1) * 86_400_000, "end_timestamp": now_ms,
            }))[-INDEX_DAYS:]
        return self._cached(f"dvol:{coin}", load, INDEX_CACHE_SECONDS)


class DemoDeribit:
    """Sample Deribit data for demo mode, on the demo chain's own dates and strikes."""
    name = "Deribit"

    def open_interest(self, coin: str) -> list[VenueInterest]:
        chain = DemoSource().chain(coin)
        scale = 10 * DEMO_OPEN_INTEREST_USD / _DEMO_MARKETS[coin][0]
        out = []
        for exp in chain.expiries:
            if exp.days < 1:
                continue      # Deribit lists fewer daily expiries than Bybit; leave the nearest out
            strikes = [r.strike for r in exp.rows]
            step = min((b - a for a, b in zip(strikes, strikes[1:])), default=1.0)
            years = exp.days / 365
            for k in strikes:
                for kind in (OptionType.CALL, OptionType.PUT):
                    oi = demo_open_interest(f"{coin}-{exp.expiry:%Y%m%d}-deribit", k, exp.forward, years, step, kind, scale)
                    out.append(VenueInterest(coin, exp.expiry.date(), k, kind, oi))
        return out

    def vol_index(self, coin: str) -> list[float] | None:
        if coin not in VOL_INDEX:
            return None
        atm = _DEMO_MARKETS[coin][1] * 100
        rng = random.Random(f"{coin}-dvol-{datetime.now(timezone.utc).date()}")
        level, closes = atm, []
        for _ in range(INDEX_DAYS):
            closes.append(round(level, 2))
            level = max(level + 0.08 * (atm - level) + rng.gauss(0.0, 2.5), 15.0)
        return closes[::-1]      # walked back from today's level, so it ends where the demo chain trades

