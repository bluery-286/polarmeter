#!/usr/bin/env python3
"""Probe free/delayed data-provider coverage for PolarMeter.

This tool is safe-by-default: it only calls providers when an API key is present
in the environment. Without keys, it emits a structured missing-key report so the
POC can proceed without pretending coverage is verified.
"""
from __future__ import annotations

import argparse
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from polarmeter_http_retry import map_in_order, with_retry

SECRETS_DIR = Path.home() / '.openclaw/secrets'

REQUIRED_SIGNALS = [
    {'key': 'sp500', 'label': 'S&P500/SPY', 'providerSymbol': {'yahoo_chart': 'SPY', 'twelvedata': 'SPY', 'fmp': 'SPY'}, 'category': 'us_index'},
    {'key': 'nasdaq100', 'label': 'Nasdaq100/QQQ', 'providerSymbol': {'yahoo_chart': 'QQQ', 'twelvedata': 'QQQ', 'fmp': 'QQQ'}, 'category': 'us_index'},
    {'key': 'vix', 'label': 'CBOE VIX', 'providerSymbol': {'yahoo_chart': '^VIX', 'twelvedata': 'VIX', 'fmp': '^VIX'}, 'category': 'volatility'},
    {'key': 'usd_krw', 'label': 'USD/KRW', 'providerSymbol': {'bok_ecos': '0000001', 'yahoo_chart': 'KRW=X', 'twelvedata': 'USD/KRW', 'fmp': 'USD/KRW'}, 'category': 'fx'},
    {'key': 'us10y', 'label': 'US 10Y Treasury Yield', 'providerSymbol': {'yahoo_chart': '^TNX', 'twelvedata': 'TLT', 'fmp': 'TLT'}, 'category': 'rate'},
    {'key': 'dxy', 'label': 'US Dollar Index', 'providerSymbol': {'yahoo_chart': 'DX-Y.NYB', 'twelvedata': 'UUP', 'fmp': 'UUP'}, 'category': 'dollar'},
    {'key': 'wti', 'label': 'WTI crude futures', 'providerSymbol': {'yahoo_chart': 'CL=F', 'twelvedata': 'USO', 'fmp': 'USO'}, 'category': 'commodity'},
    {'key': 'gold', 'label': 'Gold proxy/GLD', 'providerSymbol': {'yahoo_chart': 'GLD', 'twelvedata': 'GLD', 'fmp': 'GLD'}, 'category': 'commodity'},
    {'key': 'soxx', 'label': 'SOXX', 'providerSymbol': {'yahoo_chart': 'SOXX', 'twelvedata': 'SOXX', 'fmp': 'SOXX'}, 'category': 'semiconductor'},
    {'key': 'smh', 'label': 'SMH', 'providerSymbol': {'yahoo_chart': 'SMH', 'twelvedata': 'SMH', 'fmp': 'SMH'}, 'category': 'semiconductor'},
    {'key': 'iwm', 'label': 'Russell 2000/IWM', 'providerSymbol': {'yahoo_chart': 'IWM', 'twelvedata': 'IWM', 'fmp': 'IWM'}, 'category': 'us_smallcap'},
    {'key': 'eem', 'label': 'Emerging Markets/EEM', 'providerSymbol': {'yahoo_chart': 'EEM', 'twelvedata': 'EEM', 'fmp': 'EEM'}, 'category': 'global_equity'},
    {'key': 'kr_samsung', 'label': '삼성전자', 'providerSymbol': {'data_go_kr': '005930'}, 'category': 'kr_proxy'},
    {'key': 'kospi', 'label': 'KOSPI', 'providerSymbol': {'yahoo_chart': '^KS11', 'data_go_kr_index': '코스피'}, 'category': 'kr_index'},
    {'key': 'kosdaq', 'label': 'KOSDAQ', 'providerSymbol': {'yahoo_chart': '^KQ11', 'data_go_kr_index': '코스닥'}, 'category': 'kr_index'},
]


def secret_or_env(name: str) -> str | None:
    value = os.getenv(name)
    if value:
        return value.strip()
    path = SECRETS_DIR / name
    if path.exists():
        return path.read_text(encoding='utf-8').strip()
    return None


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def fetch_json(url: str, timeout: int = 12) -> dict[str, Any]:
    def once() -> dict[str, Any]:
        req = urllib.request.Request(url, headers={'User-Agent': 'PolarMeter-free-cache-poc/0.1'})
        with urllib.request.urlopen(req, timeout=timeout) as res:  # nosec - user-requested public API probe
            raw = res.read().decode('utf-8')
        return json.loads(raw)
    return with_retry(once)


def safe_network_error(error: BaseException) -> str:
    """Return useful failure metadata without URLs, query strings, or secrets."""
    if isinstance(error, urllib.error.HTTPError):
        return f'HTTPError:{error.code}'
    if isinstance(error, urllib.error.URLError):
        return f'URLError:{type(error.reason).__name__}'
    return type(error).__name__


def first_present(data: dict[str, Any], keys: list[str]) -> Any:
    for key in keys:
        value = data.get(key)
        if value not in (None, ''):
            return value
    return None


def as_float(value: Any) -> float | None:
    if value in (None, ''):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def previous_session_slot(
    meta: dict[str, Any],
    timestamps: list[Any] | None,
    size: int,
    closes: list[float | None] | None = None,
) -> int | None:
    """Index of the last daily bar dated before the quote's session, in exchange time.

    A weekend-dated bar with no close is a placeholder, not a session: Yahoo's
    DX-Y.NYB series carries an empty Sunday bar (ICE opens Sunday evening), and
    on Monday 2026-11-09 that slot left the DXY change unknown and failed the
    freshness audit for every run after 00:00 New York time. A market holiday leaves
    the same slot: ^VIX had an empty bar for Friday 2026-12-25, so its change stayed
    unknown and the app kept the 12-24 value, without a chart, for three days.
    """
    zone_name = meta.get('exchangeTimezoneName')
    quote_time = meta.get('regularMarketTime')
    if not timestamps or not zone_name or not isinstance(quote_time, (int, float)) or isinstance(quote_time, bool):
        return None
    try:
        zone = ZoneInfo(str(zone_name))
        quote_day = datetime.fromtimestamp(quote_time, zone).date()
        for index in range(min(len(timestamps), size) - 1, -1, -1):
            bar_day = datetime.fromtimestamp(float(timestamps[index]), zone).date()
            if bar_day >= quote_day:
                continue
            empty = closes is not None and index < len(closes) and closes[index] is None
            if empty and (bar_day.weekday() >= 5 or is_market_holiday(str(zone_name), bar_day)):
                continue
            return index
    except (TypeError, ValueError, OverflowError, KeyError):
        return None
    return None


def is_market_holiday(zone_name: str, day: Any) -> bool:
    """A full-day closure of the exchange's home market (Chicago is ^VIX, New York the ETFs and DXY)."""
    from polarmeter_market_calendar import kr_market_closed_reason, us_market_closed_reason
    closed = {'America/New_York': us_market_closed_reason, 'America/Chicago': us_market_closed_reason,
              'Asia/Seoul': kr_market_closed_reason}.get(zone_name)
    return closed is not None and closed(datetime(day.year, day.month, day.day, 12, tzinfo=ZoneInfo(zone_name))) is not None


def yahoo_chart_change_fields(
    meta: dict[str, Any],
    closes: list[Any],
    *,
    prefer_daily_series_previous: bool = False,
    timestamps: list[Any] | None = None,
    recover_session_close: Callable[[Any], float | None] | None = None,
) -> tuple[float | None, float | None, float | None, float | None, str]:
    """Calculate chart price/change without shifting previous close across null slots.

    With bar timestamps, the previous close is the bar of the previous session
    date. A null close there (seen for KOSPI/KOSDAQ on 2026-11-03) is recovered
    from that session's intraday bars, or the change is left unknown: comparing
    with an older session would publish a two-day move as today's.
    """
    raw_closes = [as_float(item) for item in closes]
    numeric_closes = [value for value in raw_closes if value is not None]
    meta_price = as_float(meta.get('regularMarketPrice'))
    price = meta_price if meta_price is not None else (numeric_closes[-1] if numeric_closes else None)
    previous = as_float(meta.get('regularMarketPreviousClose'))
    change = as_float(first_present(meta, ['regularMarketChange']))
    change_pct = as_float(first_present(meta, ['regularMarketChangePercent']))
    source = ('meta_previous_close' if previous not in (None, 0)
              else 'meta_change' if change is not None or change_pct is not None else 'meta_previous_close')
    slot = previous_session_slot(meta, timestamps, len(raw_closes), raw_closes) if prefer_daily_series_previous else None
    if previous in (None, 0) and slot is not None:
        previous = raw_closes[slot]
        source = 'daily_series_previous_close'
        if previous in (None, 0):
            previous = recover_session_close(timestamps[slot]) if recover_session_close else None
            source = 'intraday_previous_close_recovered'
        if previous in (None, 0):
            return price, None, None, None, 'previous_session_bar_missing'
    if previous in (None, 0) and prefer_daily_series_previous and numeric_closes:
        last_close = numeric_closes[-1]
        if price is not None and abs(last_close - price) <= max(0.01, abs(price) * 0.000001) and len(numeric_closes) >= 2:
            previous = numeric_closes[-2]
        else:
            previous = last_close
        source = 'daily_series_previous_close'
    if previous in (None, 0):
        previous = as_float(first_present(meta, ['previousClose', 'chartPreviousClose']))
        if previous not in (None, 0):
            source = 'meta_range_previous_close'
    if previous in (None, 0) and len(numeric_closes) >= 2:
        previous_candidates = [value for value in raw_closes[:-1] if value is not None]
        previous = previous_candidates[-1] if previous_candidates else numeric_closes[-2]
        source = 'close_array_fallback'
    if price is not None and previous not in (None, 0):
        # Metadata and daily bars can use different comparison sessions.
        # Once a previous close is selected, derive both fields from that
        # exact base rather than mixing one raw field with one computed field.
        change = price - previous
        change_pct = change / previous * 100
    return price, change, change_pct, previous, source


def bok_key() -> str | None:
    return secret_or_env('BOK_API_KEY') or secret_or_env('ECOS_API_KEY') or secret_or_env('BANK_OF_KOREA_API_KEY')


def data_go_kr_url(endpoint: str, api_key: str, params: dict[str, str]) -> str:
    # DATA_GO_KR_SERVICE_KEY stores the portal's Encoding key. Keep it raw in the
    # query string to avoid double-encoding `%` into `%25`, which returns 401.
    return endpoint + '?serviceKey=' + api_key + '&' + urllib.parse.urlencode(params)


def data_go_kr_probe(api_key: str | None) -> dict[str, Any]:
    provider = 'data-go-kr-free'
    if not api_key:
        return {'provider': provider, 'status': 'missing_key', 'items': [], 'message': 'DATA_GO_KR_SERVICE_KEY not set'}
    endpoint = 'https://apis.data.go.kr/1160100/service/GetStockSecuritiesInfoService/getStockPriceInfo'
    items = []
    for signal in REQUIRED_SIGNALS:
        symbol = signal.get('providerSymbol', {}).get('data_go_kr')
        if not symbol:
            continue
        params = {'resultType': 'json', 'pageNo': '1', 'numOfRows': '10', 'likeSrtnCd': symbol}
        url = data_go_kr_url(endpoint, api_key, params)
        try:
            data = fetch_json(url)
            body = data.get('response', {}).get('body', {})
            raw_items = body.get('items', {}).get('item')
            rows = raw_items if isinstance(raw_items, list) else [raw_items] if isinstance(raw_items, dict) else []
            from polarmeter_last_close_policy import last_close_time, valid_last_close
            valid_rows = [candidate for candidate in rows if isinstance(candidate, dict)
                          and str(candidate.get('srtnCd') or '').removeprefix('A') == symbol
                          and valid_last_close({'status': 'ok', 'price': candidate.get('clpr'),
                                                'changePct': candidate.get('fltRt'), 'asOf': candidate.get('basDt')})]
            row = max(valid_rows, key=lambda candidate: last_close_time({'asOf': candidate.get('basDt')})) if valid_rows else {}
            status = 'ok' if row.get('clpr') is not None else 'unavailable'
            reason = None if status == 'ok' else 'no_price'
        except Exception as exc:  # pragma: no cover - network diagnostic
            row = {}
            status = 'error'
            reason = safe_network_error(exc)
        items.append({
            'key': signal['key'],
            'label': signal['label'],
            'symbol': symbol,
            'status': status,
            'price': row.get('clpr'),
            'change': row.get('vs'),
            'changePct': row.get('fltRt'),
            'asOf': row.get('basDt'),
            'reason': reason,
        })
    return {'provider': provider, 'status': summarize(items), 'items': items}


def data_go_kr_index_probe(api_key: str | None) -> dict[str, Any]:
    provider = 'data-go-kr-index-free'
    if not api_key:
        return {'provider': provider, 'status': 'missing_key', 'items': [], 'message': 'DATA_GO_KR_SERVICE_KEY not set'}
    endpoint = 'https://apis.data.go.kr/1160100/service/GetMarketIndexInfoService/getStockMarketIndex'
    items = []
    for signal in REQUIRED_SIGNALS:
        idx_name = signal.get('providerSymbol', {}).get('data_go_kr_index')
        if not idx_name:
            continue
        params = {'resultType': 'json', 'pageNo': '1', 'numOfRows': '1', 'idxNm': idx_name}
        url = data_go_kr_url(endpoint, api_key, params)
        try:
            data = fetch_json(url)
            body = data.get('response', {}).get('body', {})
            raw_items = body.get('items', {}).get('item')
            if isinstance(raw_items, list):
                row = raw_items[0] if raw_items else {}
            elif isinstance(raw_items, dict):
                row = raw_items
            else:
                row = {}
            status = 'ok' if row.get('clpr') is not None else 'unavailable'
            reason = None if status == 'ok' else 'no_price'
        except Exception as exc:  # pragma: no cover - network diagnostic
            row = {}
            status = 'blocked_unapplied'
            reason = safe_network_error(exc)
        items.append({
            'key': signal['key'],
            'label': signal['label'],
            'symbol': idx_name,
            'status': status,
            'price': row.get('clpr'),
            'change': row.get('vs'),
            'changePct': row.get('fltRt'),
            'asOf': row.get('basDt'),
            'reason': reason,
        })
    return {'provider': provider, 'status': summarize(items), 'items': items, 'message': 'data.go.kr 15094807 금융위원회_지수시세정보'}


def data_go_kr_etf_probe(api_key: str | None) -> dict[str, Any]:
    provider = 'data-go-kr-etf-free'
    if not api_key:
        return {'provider': provider, 'status': 'missing_key', 'items': [], 'message': 'DATA_GO_KR_SERVICE_KEY not set'}
    endpoint = 'https://apis.data.go.kr/1160100/service/GetSecuritiesProductInfoService/getETFPriceInfo'
    items = []
    for signal in REQUIRED_SIGNALS:
        symbol = signal.get('providerSymbol', {}).get('data_go_kr_etf')
        if not symbol:
            continue
        params = {'resultType': 'json', 'pageNo': '1', 'numOfRows': '1', 'likeSrtnCd': symbol}
        url = data_go_kr_url(endpoint, api_key, params)
        try:
            data = fetch_json(url)
            body = data.get('response', {}).get('body', {})
            raw_items = body.get('items', {}).get('item')
            if isinstance(raw_items, list):
                row = raw_items[0] if raw_items else {}
            elif isinstance(raw_items, dict):
                row = raw_items
            else:
                row = {}
            status = 'ok' if row.get('clpr') is not None else 'unavailable'
            reason = None if status == 'ok' else 'no_price'
        except Exception as exc:  # pragma: no cover - network diagnostic
            row = {}
            status = 'blocked_unapplied'
            reason = safe_network_error(exc)
        items.append({
            'key': signal['key'],
            'label': signal['label'],
            'symbol': symbol,
            'status': status,
            'price': row.get('clpr'),
            'change': row.get('vs'),
            'changePct': row.get('fltRt'),
            'asOf': row.get('basDt'),
            'nav': row.get('nav'),
            'basisIndexName': row.get('bssIdxIdxNm'),
            'basisIndexClose': row.get('bssIdxClpr'),
            'reason': reason,
        })
    return {'provider': provider, 'status': summarize(items), 'items': items, 'message': 'data.go.kr 15094806 금융위원회_증권상품시세정보'}


def parse_series_timestamp_ms(value: Any) -> int | None:
    """Parse a chart timestamp to UTC epoch milliseconds. Reject unparseable/invalid values."""
    if value in (None, ''):
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if value != value or value in (float('inf'), float('-inf')) or value <= 0:
            return None
        ts = int(value)
    else:
        raw = str(value).strip()
        if not raw:
            return None
        if raw.isdigit() or (raw.startswith('-') and raw[1:].isdigit()):
            try:
                ts = int(raw)
            except (TypeError, ValueError):
                return None
            if ts <= 0:
                return None
        else:
            # ISO / date-like strings → UTC ms
            try:
                normalized = raw.replace('Z', '+00:00') if raw.endswith('Z') else raw
                dt = datetime.fromisoformat(normalized)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                ms = int(dt.timestamp() * 1000)
                if ms <= 0:
                    return None
                # Round-trip check: must be a real calendar instant
                datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
                return ms
            except (TypeError, ValueError, OSError, OverflowError):
                return None
    # Yahoo returns unix seconds; large values are millis
    ms = ts if ts >= 1_000_000_000_000 else ts * 1000
    if ms <= 0:
        return None
    try:
        datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None
    return ms


def to_iso_utc(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def sanitize_chart_series_points(timestamps: list[Any], closes: list[Any]) -> list[dict[str, Any]]:
    """Keep only real daily points: positive finite close + parseable UTC timestamp.

    Sorted ascending; duplicate timestamps keep the last close. ISO UTC stamps only.
    """
    points: list[tuple[int, float]] = []
    length = min(len(timestamps or []), len(closes or []))
    for idx in range(length):
        ts_raw = timestamps[idx]
        close_raw = closes[idx]
        close = as_float(close_raw)
        if close is None or close <= 0 or close != close:  # NaN check
            continue
        if close == float('inf') or close == float('-inf'):
            continue
        ms = parse_series_timestamp_ms(ts_raw)
        if ms is None:
            continue
        points.append((ms, close))
    points.sort(key=lambda item: item[0])
    dedup: dict[str, float] = {}
    for ms, close in points:
        stamp = to_iso_utc(ms)
        dedup[stamp] = close
    return [{'timestamp': stamp, 'value': value} for stamp, value in sorted(dedup.items())]


def build_market_series_v1(
    *,
    timestamps: list[Any] | None,
    closes: list[Any] | None,
    source_id: str,
    data_as_of: str | None,
    provider_status: str,
    reason: str | None = None,
) -> dict[str, Any]:
    """B3.24 display-only series contract from public-chart-delayed bars."""
    # Explicit unavailable/error — never promote points even if arrays look valid.
    if provider_status in {'error', 'blocked_unapplied', 'unavailable'}:
        return {
            'version': 'market-series-v1',
            'status': 'unavailable',
            'interval': '1d',
            'sourceId': source_id,
            'dataAsOf': None,
            'points': [],
            'reason': reason or 'provider_error',
        }
    points = sanitize_chart_series_points(timestamps or [], closes or [])
    if len(points) >= 2:
        status = 'ok'
    elif len(points) == 1:
        status = 'partial'
    else:
        status = 'unavailable'
    as_of = data_as_of or (points[-1]['timestamp'] if points else None)
    if as_of is not None:
        as_ms = parse_series_timestamp_ms(as_of)
        as_of = to_iso_utc(as_ms) if as_ms is not None else None
    return {
        'version': 'market-series-v1',
        'status': status,
        'interval': '1d',
        'sourceId': source_id,
        'dataAsOf': as_of,
        'points': points,
        'reason': reason if status != 'ok' else None,
    }


def normalized_as_of_time(value: Any) -> str | None:
    if value in (None, ''):
        return None
    try:
        ts = int(value)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    ms = ts if ts >= 1_000_000_000_000 else ts * 1000
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


INTRADAY_RECOVERY_INTERVAL_SECONDS = 30 * 60


def session_closing_bar_close(result: dict[str, Any], session_timestamp: Any, zone: ZoneInfo) -> float | None:
    """Close of the bar that ends the session; an earlier bar is not a session close."""
    day = datetime.fromtimestamp(float(session_timestamp), zone).date()
    ends = [period.get('end') for row in ((result.get('meta') or {}).get('tradingPeriods') or [])
            for period in (row if isinstance(row, list) else [row])
            if isinstance(period, dict) and isinstance(period.get('end'), (int, float))
            and isinstance(period.get('start'), (int, float))
            and datetime.fromtimestamp(period['start'], zone).date() == day]
    if not ends:
        return None
    end = max(ends)
    closes = ((result.get('indicators', {}).get('quote') or [{}])[0]).get('close') or []
    for ts, close in zip(result.get('timestamp') or [], closes):
        if end - INTRADAY_RECOVERY_INTERVAL_SECONDS <= float(ts) < end:
            return as_float(close)
    return None


def yahoo_intraday_session_close(symbol: str, session_timestamp: Any, meta: dict[str, Any]) -> float | None:
    """Closing 30-minute bar of a session whose daily bar came back without a close."""
    try:
        zone = ZoneInfo(str(meta.get('exchangeTimezoneName')))
        url = f'https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol, safe="")}?range=5d&interval=30m'
        result = (fetch_json(url).get('chart', {}).get('result') or [{}])[0]
        return session_closing_bar_close(result, session_timestamp, zone)
    except Exception:  # pragma: no cover - network diagnostic; caller leaves the change unknown
        return None


# Plan S6 (2026-11-10): 24-hour instruments change their daily bar at midnight (KRW=X London, DXY/CL New
# York), so "previous close" used to jump mid-day and the change restarted from zero at 09:00 / 14:00 KST.
# Each now has a fixed basis taken from 30-minute bars:
#   seoul_notice KRW=X  Naver's last Hana Bank notice of the day before today (the Naver/bank convention);
#   seoul_1530   KRW=X  fallback: the 15:30 KST Yahoo bar of the last Seoul trading day before today
#   ny_1700     DXY, WTI  17:00 New York (end of the futures trading day) of the weekday before the US
#               regular session that is open now or closed most recently
# Stocks, ETFs, indexes, ^VIX and ^TNX keep the regular-session close (regular_close).
# If the fixed basis cannot be read the old daily-bar result stays, labelled midnight_bar.
FIXED_CHANGE_BASIS = {'KRW=X': 'seoul_1530', 'DX-Y.NYB': 'ny_1700', 'CL=F': 'ny_1700'}
SEOUL = ZoneInfo('Asia/Seoul')
NEW_YORK = ZoneInfo('America/New_York')
FIXED_BASIS_BAR_SECONDS = 30 * 60


def kr_trading_day(day: Any) -> bool:
    from polarmeter_market_calendar import KR_MARKET_HOLIDAYS
    return day.weekday() < 5 and day not in KR_MARKET_HOLIDAYS


def us_trading_day(day: Any) -> bool:
    from datetime import time as day_time
    from polarmeter_market_calendar import us_market_closed_reason
    return us_market_closed_reason(datetime.combine(day, day_time(12, 0), NEW_YORK)) is None


def basis_clock(now: datetime, quote_time: Any) -> datetime:
    """The moment the basis is chosen for: the quote's own time when it is older than the clock, so a stale quote is
    never compared with a reference that came after it."""
    if isinstance(quote_time, (int, float)) and quote_time > 0:
        quoted = datetime.fromtimestamp(float(quote_time), timezone.utc)
        if quoted < now:
            return quoted
    return now


def fixed_basis_time(basis: str, now: datetime) -> datetime | None:
    """The moment whose value is the previous reference for `basis` at `now` (aware UTC result)."""
    from datetime import time as day_time, timedelta
    if basis == 'seoul_1530':
        day = now.astimezone(SEOUL).date() - timedelta(days=1)
        for _ in range(15):
            if kr_trading_day(day):
                return datetime.combine(day, day_time(15, 30), SEOUL).astimezone(timezone.utc)
            day -= timedelta(days=1)
        return None
    if basis == 'ny_1700':
        # Anchor: the US regular session that is open now or closed most recently (latest weekday 09:30 ET
        # at or before now). Reference: 17:00 ET of the weekday before it. Through the whole Korean day the
        # change therefore covers the last US session plus the overnight move, like SPY's regular_close,
        # and the basis moves only when the next US session opens (23:30 / 22:30 KST).
        # US holidays count as closed days on both ends (a Thanksgiving reference has no 17:00 bar).
        local = now.astimezone(NEW_YORK)
        anchor = local.date() if local.time() >= day_time(9, 30) else local.date() - timedelta(days=1)
        for _ in range(15):
            if us_trading_day(anchor):
                break
            anchor -= timedelta(days=1)
        day = anchor - timedelta(days=1)
        for _ in range(15):
            if us_trading_day(day):
                return datetime.combine(day, day_time(17, 0), NEW_YORK).astimezone(timezone.utc)
            day -= timedelta(days=1)
        return None
    return None


def value_at(result: dict[str, Any], moment: datetime, bar_seconds: int = FIXED_BASIS_BAR_SECONDS) -> float | None:
    """Close of the intraday bar that ends at `moment` (starts bar_seconds before it); else the last close
    of a bar that ended within the hour before it (a thin market may skip a bar). Never a later bar."""
    target = moment.timestamp()
    closes = ((result.get('indicators', {}).get('quote') or [{}])[0]).get('close') or []
    best = None
    for ts, close in zip(result.get('timestamp') or [], closes):
        value = as_float(close)
        if value in (None, 0) or not isinstance(ts, (int, float)):
            continue
        end = float(ts) + bar_seconds
        if end == target:
            return value
        if target - 3600 <= end < target and (best is None or end > best[0]):
            best = (end, value)
    return best[1] if best else None


NAVER_USDKRW_DAILY_URL = ('https://m.stock.naver.com/front-api/marketIndex/prices'
                          '?category=exchange&reutersCode=FX_USDKRW&page=1&pageSize=10')


def naver_previous_usdkrw(now: datetime, fetch: Callable[[str], dict[str, Any]] | None = None) -> float | None:
    """The last Hana Bank notice of the most recent day before today (KST): the base Naver and banks quote."""
    today = now.astimezone(SEOUL).date().isoformat()
    try:
        rows = ((fetch or fetch_json)(NAVER_USDKRW_DAILY_URL) or {}).get('result') or []
    except Exception:  # pragma: no cover - network diagnostic; Yahoo's 15:30 bar is the fallback
        return None
    for row in rows:
        day = str((row or {}).get('localTradedAt') or '')[:10]
        if day and day < today:
            return as_float(str(row.get('closePrice') or '').replace(',', ''))
    return None


def fixed_basis_change(symbol: str, price: float | None, now: datetime,
                       fetch: Callable[[str], dict[str, Any]] | None = None) -> tuple[float | None, str, float | None] | None:
    """(previous, basis, reference time as epoch) for a fixed-basis symbol, or None when it cannot be read.

    USD/KRW: Naver's previous-day closing notice first (basis seoul_notice), Yahoo's 15:30 KST bar second.
    """
    basis = FIXED_CHANGE_BASIS.get(symbol)
    moment = fixed_basis_time(basis, now) if basis else None
    if not basis or moment is None or price is None:
        return None
    if symbol == 'KRW=X':
        notice = naver_previous_usdkrw(now, fetch)
        # A notice more than 3% away from the live quote is a parsing or source error, not a base.
        if notice and abs(price / notice - 1) <= 0.03:
            return notice, 'seoul_notice', None
    url = f'https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol, safe="")}?range=5d&interval=30m'
    try:
        result = ((fetch or fetch_json)(url).get('chart', {}).get('result') or [{}])[0]
    except Exception:  # pragma: no cover - network diagnostic; the daily-bar result stays
        return None
    previous = value_at(result, moment)
    if previous in (None, 0):
        return None
    return previous, basis, moment.timestamp()


INTRADAY_CATCH_UP_LAG_SECONDS = 20 * 60


def intraday_catch_up(symbol: str, meta: dict[str, Any], fetch: Callable[[str], dict[str, Any]] | None = None
                      ) -> tuple[float, int] | None:
    """Today's quote when the 1y daily series still ends at the last session after the open.

    2026-11-24/25: at 09:16 KST the daily endpoint still said 11-24 15:30 (KOSPI +6.32%) while the 5-minute
    endpoint already had today's 09:14 quote (-4.6%); the app showed yesterday's move for the first 35-50
    minutes of a reversal day. The 5-minute quote counts only when its own trading period says the regular
    session that started after the daily quote is open, so a closed market or a holiday changes nothing."""
    quote_time = meta.get('regularMarketTime')
    if not isinstance(quote_time, (int, float)) or isinstance(quote_time, bool):
        return None
    now = datetime.now(timezone.utc).timestamp()
    if now - float(quote_time) < INTRADAY_CATCH_UP_LAG_SECONDS:
        return None
    url = f'https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol, safe="")}?range=1d&interval=5m'
    try:
        fresh = (((fetch or fetch_json)(url).get('chart', {}).get('result') or [{}])[0]).get('meta') or {}
    except Exception:  # pragma: no cover - network diagnostic; the daily result stays
        return None
    price = as_float(fresh.get('regularMarketPrice'))
    fresh_time = fresh.get('regularMarketTime')
    regular = (fresh.get('currentTradingPeriod') or {}).get('regular') or {}
    start, end = regular.get('start'), regular.get('end')
    if price in (None, 0) or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (fresh_time, start, end)):
        return None
    if not (float(quote_time) < start <= fresh_time <= now + 300 and start <= now < end):
        return None
    return price, int(fresh_time)


def yahoo_chart_probe() -> dict[str, Any]:
    """Worker-side public delayed Yahoo chart probe for non-keyed macro/index gaps.

    The mobile app never receives direct provider URLs; it only receives the
    normalized cache snapshot produced by this worker.

    B3.24: fetch 1y daily bars once — reuse for current value + history series
    (no second range call; never stitch single snapshot values into a fake chart).
    """
    provider = 'public-chart-delayed'

    def one(signal: dict[str, Any]) -> dict[str, Any]:
        symbol = signal['providerSymbol']['yahoo_chart']
        source_id = f'{provider}:{symbol}'
        # Single 1y daily fetch serves both current fields and history series.
        url = f'https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol, safe="")}?range=1y&interval=1d'
        history: dict[str, Any]
        try:
            data = fetch_json(url)
            result = (data.get('chart', {}).get('result') or [{}])[0]
            meta = result.get('meta') or {}
            quote = (result.get('indicators', {}).get('quote') or [{}])[0]
            closes = quote.get('close') or []
            timestamps = result.get('timestamp') or []
            price, change, change_pct, previous, change_source = yahoo_chart_change_fields(
                meta,
                closes,
                prefer_daily_series_previous=True,
                timestamps=timestamps,
                recover_session_close=lambda ts, symbol=symbol, meta=meta: yahoo_intraday_session_close(symbol, ts, meta),
            )
            change_basis = 'regular_close'
            if symbol in FIXED_CHANGE_BASIS:
                fixed = fixed_basis_change(symbol, price, basis_clock(datetime.now(timezone.utc), meta.get('regularMarketTime')))
                if fixed:
                    previous, change_basis, _ = fixed
                    change = price - previous
                    change_pct = change / previous * 100
                    change_source = f'fixed_basis_{change_basis}'
                else:
                    change_basis = 'midnight_bar'
            elif price not in (None, 0):
                caught = intraday_catch_up(symbol, meta)
                # The stale daily price is the last session's close: today's change is measured from it.
                if caught and abs(caught[0] / price - 1) <= 0.35:
                    previous, price = price, caught[0]
                    change = price - previous
                    change_pct = change / previous * 100
                    change_source = 'intraday_catch_up_previous_session_close'
                    meta = {**meta, 'regularMarketTime': caught[1]}
            status = 'ok' if price is not None else 'unavailable'
            reason = None if status == 'ok' else 'no_price'
            data_as_of = normalized_as_of_time(meta.get('regularMarketTime'))
            history = build_market_series_v1(
                timestamps=timestamps,
                closes=closes,
                source_id=source_id,
                data_as_of=data_as_of,
                provider_status=status,
                reason=reason,
            )
        except Exception as exc:  # pragma: no cover - network diagnostic
            price = change = change_pct = previous = None
            change_source = 'error'
            change_basis = None
            meta = {}
            status = 'error'
            reason = safe_network_error(exc)
            # Provider failure: empty series only — never promote last-known-good history.
            history = build_market_series_v1(
                timestamps=[],
                closes=[],
                source_id=source_id,
                data_as_of=None,
                provider_status='error',
                reason=reason,
            )
        return {
            'key': signal['key'],
            'label': signal['label'],
            'symbol': symbol,
            'status': status,
            'price': price,
            'change': change,
            'changePct': change_pct,
            'previousClose': previous,
            'changeSource': change_source,
            'changeBasis': change_basis,
            'asOf': meta.get('regularMarketTime'),
            'reason': reason,
            'history': history,
        }

    items = map_in_order(one, [signal for signal in REQUIRED_SIGNALS if signal.get('providerSymbol', {}).get('yahoo_chart')])
    return {'provider': provider, 'status': summarize(items), 'items': items, 'message': 'Public delayed chart worker-side fetch (1y daily series); app receives normalized snapshot only'}


def bok_ecos_fx_probe(api_key: str | None) -> dict[str, Any]:
    """Probe Bank of Korea ECOS daily USD/KRW reference rate.

    The cache worker may use a BOK key, but the app never receives that key or a
    direct ECOS URL. If no BOK key exists, this remains a clean missing-key item.
    """
    provider = 'bok-ecos-free'
    if not api_key:
        return {'provider': provider, 'status': 'missing_key', 'items': [], 'message': 'BOK_API_KEY/ECOS_API_KEY not set'}
    from datetime import timedelta

    items = []
    end = datetime.now(timezone.utc).date()
    start = end - timedelta(days=14)
    for signal in REQUIRED_SIGNALS:
        item_code = signal.get('providerSymbol', {}).get('bok_ecos')
        if not item_code:
            continue
        # 731Y001: daily major exchange rates; 0000001 is USD/KRW in ECOS.
        url = (
            f'https://ecos.bok.or.kr/api/StatisticSearch/{urllib.parse.quote(api_key)}/json/kr/1/20/'
            f'731Y001/D/{start:%Y%m%d}/{end:%Y%m%d}/{item_code}'
        )
        try:
            data = fetch_json(url)
            rows = data.get('StatisticSearch', {}).get('row') or []
            rows = rows if isinstance(rows, list) else [rows]
            row = rows[-1] if rows else {}
            prev = rows[-2] if len(rows) >= 2 else {}
            price = row.get('DATA_VALUE')
            prev_price = prev.get('DATA_VALUE')
            change = None
            change_pct = None
            try:
                if price not in (None, '') and prev_price not in (None, ''):
                    change = float(price) - float(prev_price)
                    change_pct = change / float(prev_price) * 100 if float(prev_price) else None
            except (TypeError, ValueError, ZeroDivisionError):
                change = None
                change_pct = None
            status = 'ok' if price is not None else 'unavailable'
            reason = None if status == 'ok' else 'no_price'
        except Exception as exc:  # pragma: no cover - network diagnostic
            row = {}
            price = change = change_pct = None
            status = 'error'
            reason = safe_network_error(exc)
        items.append({
            'key': signal['key'],
            'label': signal['label'],
            'symbol': 'BOK_ECOS:731Y001:0000001',
            'status': status,
            'price': price,
            'change': change,
            'changePct': change_pct,
            'asOf': row.get('TIME'),
            'reason': reason,
        })
    return {'provider': provider, 'status': summarize(items), 'items': items, 'message': 'Bank of Korea ECOS daily USD/KRW reference rate'}


def twelve_probe(api_key: str | None) -> dict[str, Any]:
    provider = 'twelvedata-free'
    if not api_key:
        return {'provider': provider, 'status': 'missing_key', 'items': [], 'message': 'TWELVE_DATA_API_KEY not set'}
    items = []
    for signal in REQUIRED_SIGNALS:
        symbol = signal.get('providerSymbol', {}).get('twelvedata')
        if not symbol:
            continue
        qs = urllib.parse.urlencode({'symbol': symbol, 'apikey': api_key})
        url = f'https://api.twelvedata.com/quote?{qs}'
        try:
            data = fetch_json(url)
            price = first_present(data, ['close', 'price'])
            status = 'ok' if price is not None else 'unavailable'
            reason = None if status == 'ok' else 'provider_unavailable'
        except Exception as exc:  # pragma: no cover - network diagnostic
            data = {}
            price = None
            status = 'error'
            reason = safe_network_error(exc)
        items.append({
            'key': signal['key'],
            'label': signal['label'],
            'symbol': symbol,
            'status': status,
            'price': price,
            'change': data.get('change'),
            'changePct': data.get('percent_change'),
            'asOf': data.get('timestamp') or data.get('datetime'),
            'reason': reason,
        })
    return {'provider': provider, 'status': summarize(items), 'items': items}


def fmp_probe(api_key: str | None) -> dict[str, Any]:
    provider = 'fmp-free'
    if not api_key:
        return {'provider': provider, 'status': 'missing_key', 'items': [], 'message': 'FMP_API_KEY not set'}
    items = []
    for signal in REQUIRED_SIGNALS:
        symbol = signal.get('providerSymbol', {}).get('fmp')
        if not symbol:
            continue
        qs = urllib.parse.urlencode({'apikey': api_key})
        url = f'https://financialmodelingprep.com/stable/quote?symbol={urllib.parse.quote(symbol)}&{qs}'
        try:
            data = fetch_json(url)
            row = data[0] if isinstance(data, list) and data else {}
            status = 'ok' if row.get('price') is not None else 'unavailable'
            reason = None if status == 'ok' else 'no_price'
        except Exception as exc:  # pragma: no cover - network diagnostic
            row = {}
            status = 'error'
            reason = safe_network_error(exc)
        items.append({
            'key': signal['key'],
            'label': signal['label'],
            'symbol': symbol,
            'status': status,
            'price': row.get('price'),
            'change': row.get('change'),
            'changePct': row.get('changePercentage'),
            'asOf': row.get('timestamp'),
            'reason': reason,
        })
    return {'provider': provider, 'status': summarize(items), 'items': items}


def summarize(items: list[dict[str, Any]]) -> str:
    if not items:
        return 'unavailable'
    ok = sum(1 for item in items if item.get('status') == 'ok')
    if ok == len(items):
        return 'ok'
    if ok:
        return 'partial'
    return 'unavailable'


def build_report() -> dict[str, Any]:
    providers = [
        bok_ecos_fx_probe(bok_key()),
        yahoo_chart_probe(),
        twelve_probe(secret_or_env('TWELVE_DATA_API_KEY')),
        fmp_probe(secret_or_env('FMP_API_KEY')),
        data_go_kr_probe(secret_or_env('DATA_GO_KR_SERVICE_KEY')),
        data_go_kr_index_probe(secret_or_env('DATA_GO_KR_SERVICE_KEY')),
    ]
    return {
        'mode': 'free_provider_probe',
        'generatedAt': utc_now(),
        'paidProviderEnabled': False,
        'clientDirectProviderCalls': False,
        'requiredSignals': REQUIRED_SIGNALS,
        'providers': providers,
        'status': 'needs_keys' if all(p['status'] == 'missing_key' for p in providers) else summarize_provider_status(providers),
    }


def summarize_provider_status(providers: list[dict[str, Any]]) -> str:
    statuses = [p.get('status') for p in providers]
    if any(status == 'ok' for status in statuses):
        return 'ok'
    if any(status == 'partial' for status in statuses):
        return 'partial'
    return 'unavailable'


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    report = build_report()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"PolarMeter free provider probe: {report['status']}")
        for provider in report['providers']:
            print(f"- {provider['provider']}: {provider['status']}")
            if provider.get('message'):
                print(f"  {provider['message']}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
