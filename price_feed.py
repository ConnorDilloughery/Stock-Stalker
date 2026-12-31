#!/usr/bin/env python3
"""
Shared daily-price feed for the Undercurrent Pi scanners.

WHY THIS EXISTS
Technicals, radar, sector history and the backtest each had their own copy of
a Nasdaq chart request. When that API stopped answering in December 2026, all
of them failed at once, and some published empty files over good data. This
puts the request in one place, using Yahoo Finance's public chart endpoint
(the one market_scanner.py already uses for ETF distributions).

WHAT YOU GET
  fetch_daily(symbol, days) -> History(bars, splits)
    bars    [(iso_date, close, volume)], oldest first, completed sessions only
    splits  [(iso_date, ratio)], ratio = new shares per old share
            (2.0 for a 2-for-1, 1/60 for a 1-for-60 reverse split)

Closes are split-adjusted to today's share count, NOT dividend-adjusted.

Failures raise. PriceFeedDown means many requests in a row failed, so the
caller should stop rather than wait out a timeout for every ticker.
"""

import time
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

SOURCE = "Yahoo Finance public chart API (split-adjusted daily closes)"
CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
TIMEOUT = 15
RETRY_WAITS = (3, 15)      # seconds before each retry of a 429/5xx/network error
MAX_FAILS_IN_A_ROW = 8     # then treat the whole feed as down
NEW_YORK = ZoneInfo("America/New_York")

History = namedtuple("History", "bars splits")

_fails_in_a_row = 0


class PriceFeedDown(RuntimeError):
    """The feed itself is unavailable, not just one symbol."""


def _get(symbol, params):
    """One chart request with retries. A 4xx for an unknown symbol is that
    symbol's problem and does not count toward the feed being down."""
    global _fails_in_a_row
    if _fails_in_a_row >= MAX_FAILS_IN_A_ROW:
        raise PriceFeedDown(f"{_fails_in_a_row} price requests in a row failed")
    url = CHART_URL.format(symbol=symbol.strip().upper().replace(".", "-").replace("/", "-"))
    err = None
    for wait in (0,) + RETRY_WAITS:
        time.sleep(wait)
        try:
            resp = requests.get(url, params=params, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT)
        except requests.RequestException as e:
            err = e
            continue
        if resp.status_code == 429 or resp.status_code >= 500:
            err = RuntimeError(f"HTTP {resp.status_code}")
            continue
        if resp.status_code in (401, 403):
            err = RuntimeError(f"HTTP {resp.status_code}")
            break                       # blocked: retrying won't help
        _fails_in_a_row = 0
        resp.raise_for_status()
        return resp.json()
    _fails_in_a_row += 1
    raise RuntimeError(f"price request for {symbol} failed: {err}")


def fetch_daily(symbol, days, max_stale_days=None):
    """Daily history covering the last `days` calendar days. Raises ValueError
    if there is no data, or if the newest bar is older than max_stale_days
    (a delisted or halted ticker)."""
    now = datetime.now(timezone.utc)
    data = _get(symbol, {
        "period1": int((now - timedelta(days=days)).timestamp()),
        "period2": int((now + timedelta(days=1)).timestamp()),
        "interval": "1d", "events": "split",
    })
    result = ((data.get("chart") or {}).get("result") or [None])[0]
    if not result or not result.get("timestamp"):
        raise ValueError(f"no price history for {symbol}")
    quote = result["indicators"]["quote"][0]

    ny_now = now.astimezone(NEW_YORK)
    session_done = (ny_now.hour, ny_now.minute) >= (16, 15)
    by_date = {}
    for ts, close, vol in zip(result["timestamp"], quote.get("close") or [], quote.get("volume") or []):
        if close is None or close <= 0:
            continue
        day = datetime.fromtimestamp(ts, NEW_YORK).date()
        if day == ny_now.date() and not session_done:
            continue                    # still trading: not a close yet
        by_date[day.isoformat()] = (round(float(close), 4), float(vol or 0))
    bars = [(d, c, v) for d, (c, v) in sorted(by_date.items())]
    if not bars:
        raise ValueError(f"no completed sessions for {symbol}")
    if max_stale_days is not None:
        cutoff = (ny_now.date() - timedelta(days=max_stale_days)).isoformat()
        if bars[-1][0] < cutoff:
            raise ValueError(f"{symbol} last traded {bars[-1][0]}")

    splits = []
    for s in ((result.get("events") or {}).get("splits") or {}).values():
        if s.get("numerator") and s.get("denominator"):
            day = datetime.fromtimestamp(s["date"], NEW_YORK).date().isoformat()
            splits.append((day, s["numerator"] / s["denominator"]))
    return History(bars, sorted(splits))
