"""Reading an exchange's answer over HTTP, where the connection can drop part way through one.

A dropped connection leaves http.client.IncompleteRead, which is not an OSError, so it
escaped every "could not reach the exchange" handler and became an internal server
error. Here it becomes CutOff, a ConnectionError, after one more try.
"""

from __future__ import annotations

import http.client
import urllib.request
from collections.abc import Callable

# A cut-off answer is usually a passing network fault, so it is asked for once more.
TRIES = 2


class CutOff(ConnectionError):
    """The connection closed before the whole answer arrived."""


def read_body(stream) -> bytes:
    """Every byte of ``stream``, a response or an HTTPError carrying one; CutOff if it stops early."""
    try:
        return stream.read()
    except http.client.IncompleteRead as exc:
        raise CutOff(f"the answer stopped after {len(exc.partial)} bytes") from exc


def get_body(make_request: Callable[[], urllib.request.Request], timeout: float = 15) -> bytes:
    """The whole body of the answer to ``make_request()``.

    The request is built again for the second try, so a signed one carries a fresh
    timestamp. An HTTPError passes through untouched, for the caller to read.
    """
    for _ in range(TRIES - 1):
        try:
            return _once(make_request, timeout)
        except CutOff:
            pass
    return _once(make_request, timeout)


def _once(make_request: Callable[[], urllib.request.Request], timeout: float) -> bytes:
    with urllib.request.urlopen(make_request(), timeout=timeout) as resp:
        return read_body(resp)
