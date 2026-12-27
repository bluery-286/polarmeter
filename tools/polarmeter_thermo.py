#!/usr/bin/env python3
"""Market thermometer v1: where today sits among the last 750 sessions (about three years), 0-100.

Six readings of the index close and VIX are each turned into a trailing percentile, averaged, and the average is
turned into a percentile again, so the scale is used evenly. It does not forecast direction. Three Yahoo requests a
run (^KS11, ^GSPC, ^VIX daily bars), plus the official KOSPI closes that fill the sessions Yahoo dropped. Never raises: a market that cannot be computed keeps its previous block, marked
`carried`, and the app decides by the session date whether it may still be shown.
"""
from __future__ import annotations

import math
import statistics
import urllib.parse
from bisect import bisect_left, bisect_right, insort
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from polarmeter_market_calendar import us_equity_close_time

FORMULA_VERSION = 'thermo-v1'
CHART_URL = 'https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=10y&interval=1d'
WINDOW = 750
MIN_POINTS = 250
RECENT = 8
# 250 for the one-year high, then two percentile windows on top of each other.
MIN_SESSIONS = 250 + 2 * WINDOW + RECENT
PARTS = ('ma60_gap', 'rsi14', 'return20', 'high250', 'calm20', 'vix')
MARKETS = {'kr': ('^KS11', 'Asia/Seoul'), 'us': ('^GSPC', 'America/New_York')}
FEED_DELAY = timedelta(minutes=20)
# The longest KRX holiday runs reach ten calendar days; an index older than this has stopped, whatever the calendar.
MAX_INDEX_AGE_DAYS = 11

Row = tuple[str, float]


def _positive(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value > 0 else None


def rows_from_chart(payload: Any) -> list[Row]:
    result = payload['chart']['result'][0]
    meta = result['meta']
    zone = ZoneInfo(meta['exchangeTimezoneName'])
    rows: dict[str, float] = {}
    for stamp, close in zip(result['timestamp'], result['indicators']['quote'][0]['close']):
        value = _positive(close)
        if value is not None:
            rows[datetime.fromtimestamp(stamp, zone).date().isoformat()] = value
    # The latest bar is often null or behind the quote.
    price, stamp = _positive(meta.get('regularMarketPrice')), _positive(meta.get('regularMarketTime'))
    if price is not None and stamp is not None:
        day = datetime.fromtimestamp(stamp, zone).date().isoformat()
        if not rows or day >= max(rows):
            rows[day] = price
    return sorted(rows.items())


def percentiles(values: list[float | None]) -> list[float | None]:
    """Mid-rank percentile of each value among the last WINDOW entries, itself included."""
    out: list[float | None] = []
    seen: list[float] = []
    for i, value in enumerate(values):
        if i >= WINDOW and values[i - WINDOW] is not None:
            del seen[bisect_left(seen, values[i - WINDOW])]
        if value is None:
            out.append(None)
            continue
        insort(seen, value)
        lo, hi = bisect_left(seen, value), bisect_right(seen, value)
        out.append(100 * (lo + 0.5 * (hi - lo)) / len(seen) if len(seen) >= MIN_POINTS else None)
    return out


def readings(market: str, rows: list[Row], vix: list[Row]) -> dict[str, list[float | None]]:
    closes = [close for _, close in rows]
    n = len(closes)
    rets = [0.0] + [math.log(closes[i] / closes[i - 1]) for i in range(1, n)]

    def sd(i: int, k: int) -> float | None:
        return (statistics.pstdev(rets[i - k + 1:i + 1]) or None) if i >= k else None

    sd60, sd20 = [sd(i, 60) for i in range(n)], [sd(i, 20) for i in range(n)]
    rsi: list[float | None] = [None] * n
    gain = loss = 0.0
    for i in range(1, n):
        gain = (gain * 13 + max(rets[i], 0)) / 14
        loss = (loss * 13 + max(-rets[i], 0)) / 14
        if i >= 30 and gain + loss > 0:
            rsi[i] = 100 * gain / (gain + loss)
    vix_days = [day for day, _ in vix]
    # KOSPI closes before the same date's US session, so it only knows the VIX of an earlier date.
    find = bisect_left if market == 'kr' else bisect_right
    vix_at = [find(vix_days, day) - 1 for day, _ in rows]
    return {
        'ma60_gap': [(closes[i] / (sum(closes[i - 59:i + 1]) / 60) - 1) / sd60[i] if sd60[i] else None for i in range(n)],
        'rsi14': rsi,
        'return20': [math.log(closes[i] / closes[i - 20]) / sd60[i] if sd60[i] else None for i in range(n)],
        'high250': [closes[i] / max(closes[i - 249:i + 1]) if i >= 250 else None for i in range(n)],
        'calm20': [None if value is None else -value for value in sd20],
        'vix': [-vix[j][1] if j >= 0 else None for j in vix_at],
    }


def temperatures(market: str, rows: list[Row], vix: list[Row]) -> tuple[list[float | None], dict[str, list[float | None]]]:
    parts = {key: percentiles(values) for key, values in readings(market, rows, vix).items()}
    mixed = [None if any(parts[key][i] is None for key in PARTS) else sum(parts[key][i] for key in PARTS) / len(PARTS)
             for i in range(len(rows))]
    return percentiles(mixed), parts


def is_settled(market: str, day: str, now: datetime) -> bool:
    """After the regular close (13:00 on NYSE early closes) plus the feed's delay; before it the value still moves."""
    noon = datetime.fromisoformat(day).replace(hour=12, tzinfo=ZoneInfo(MARKETS[market][1]))
    close = noon.replace(hour=15, minute=30) if market == 'kr' else datetime.combine(
        noon.date(), us_equity_close_time(noon), noon.tzinfo)
    return now >= close + FEED_DELAY


def is_too_old(market: str, day: str, now: datetime) -> bool:
    today = now.astimezone(ZoneInfo(MARKETS[market][1])).date()
    return (today - datetime.fromisoformat(day).date()).days > MAX_INDEX_AGE_DAYS


def official_closes(daily: dict[str, dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """Finished sessions from Naver's daily KOSPI rows, in the shape fill_missing reads. Its Yahoo fallback adds nothing."""
    return [{'date': day, 'close': row.get('close'), 'settled': True} for day, row in daily.items()
            if row.get('source') == 'naver_index_price' and is_settled('kr', day, now)]


def fill_missing(rows: list[Row], items: Any) -> list[Row]:
    """Yahoo sometimes drops a finished KOSPI session (2026-11-04, 2026-12-22), the newest one included.

    A settled close from elsewhere takes its place: the one published at the time, or the official daily close.
    """
    known = dict(rows)
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or item.get('settled') is not True or not isinstance(item.get('date'), str):
            continue
        close = _positive(item.get('close'))
        if close is not None and rows and item['date'] > rows[0][0]:
            known.setdefault(item['date'], close)
    return sorted(known.items())


def market_block(market: str, rows: list[Row], vix: list[Row], now: datetime) -> dict[str, Any]:
    if len(rows) < MIN_SESSIONS or not vix:
        raise ValueError('not_enough_history')
    if is_too_old(market, rows[-1][0], now):
        raise ValueError('index_stale')
    # A VIX feed that stopped would quietly freeze one of the six readings.
    if (datetime.fromisoformat(rows[-1][0]) - datetime.fromisoformat(vix[-1][0])).days > 5:
        raise ValueError('vix_stale')
    scores, parts = temperatures(market, rows, vix)
    last = len(rows) - 1
    if any(scores[i] is None for i in range(last - RECENT + 1, last + 1)):
        raise ValueError('missing_reading')
    return {
        'status': 'ok',
        'sessionDate': rows[last][0],
        'settled': is_settled(market, rows[last][0], now),
        'value': round(scores[last]),
        'parts': {key: round(parts[key][last]) for key in PARTS},
        'recent': [{'date': rows[i][0], 'value': round(scores[i]), 'close': round(rows[i][1], 2),
                    'settled': is_settled(market, rows[i][0], now)} for i in range(last - RECENT + 1, last + 1)],
    }


def can_carry(market: str, previous: Any, now: datetime) -> bool:
    """A failed run keeps the last good block, except one that is too old or an in-session value whose session closed."""
    if not isinstance(previous, dict) or previous.get('status') != 'ok' or not isinstance(previous.get('sessionDate'), str):
        return False
    if is_too_old(market, previous['sessionDate'], now):
        return False
    return previous.get('settled') is True or not is_settled(market, previous['sessionDate'], now)


def apply_thermo(snapshot: dict[str, Any], previous_public: dict[str, Any] | None, now: datetime,
                 fetch: Callable[[str], Any], kospi_daily: Callable[[], dict[str, dict[str, Any]]] | None = None) -> None:
    block: dict[str, Any] = {'formulaVersion': FORMULA_VERSION,
                             'generatedAt': now.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')}
    old = (previous_public or {}).get('marketThermo')
    old = old if isinstance(old, dict) and old.get('formulaVersion') == FORMULA_VERSION else {}

    def load(symbol: str) -> list[Row]:
        return rows_from_chart(fetch(CHART_URL.format(symbol=urllib.parse.quote(symbol, safe=''))))

    try:
        vix = load('^VIX')
    except Exception:
        vix = []
    for market, (symbol, _) in MARKETS.items():
        previous = old.get(market)
        try:
            rows = fill_missing(load(symbol), previous.get('recent') if isinstance(previous, dict) else None)
            if market == 'kr' and kospi_daily:
                try:
                    rows = fill_missing(rows, official_closes(kospi_daily(), now))
                except Exception:
                    pass  # the closes only fill gaps; without them the thermometer still works
            block[market] = market_block(market, rows, vix, now)
        except Exception as error:
            reason = str(error) if type(error) is ValueError and str(error).isidentifier() else type(error).__name__
            if can_carry(market, previous, now):
                block[market] = {**previous, 'carried': True, 'reason': reason}
            else:
                block[market] = {'status': 'unavailable', 'reason': reason}
                if isinstance(previous, dict) and isinstance(previous.get('recent'), list):
                    block[market]['recent'] = previous['recent']  # fill_missing still needs the settled closes
    snapshot['marketThermo'] = block
