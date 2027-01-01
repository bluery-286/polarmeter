#!/usr/bin/env python3
"""Worker-side inputs for temperature v3: daily bars, KR investor flows, link signals.

Sources are public and delayed: Yahoo chart daily bars (same endpoint as the
v2 probe) and Naver Finance's public index pages for KR investor net buying and
the official previous close. The app never calls these; it receives only the
normalised public snapshot. Failures here never block the v2 publish.
"""
from __future__ import annotations

import json
import math
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

import polarmeter_coach_brief as coach_brief
import polarmeter_move_cause as move_cause
from polarmeter_http_retry import map_in_order, with_retry
import polarmeter_evening_brief as evening_brief
import polarmeter_week_outlook as week_outlook
import polarmeter_morning_forecast as morning_forecast
import polarmeter_push_outbox as push_outbox
import polarmeter_score_core_v3 as v3
import polarmeter_thermo as thermo

KST = ZoneInfo('Asia/Seoul')
YAHOO_DAILY_URL = 'https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=1y&interval=1d'
NAVER_FLOW_URL = 'https://m.stock.naver.com/api/index/{market}/trend?bizdate={day}'
NAVER_PRICE_URL = 'https://m.stock.naver.com/api/index/{market}/price?pageSize=5&page=1'
NAVER_DAILY_PRICE_URL = 'https://m.stock.naver.com/api/index/{market}/price?pageSize={size}&page=1'
NAVER_DAILY_PAGE_SIZE = 60  # the endpoint refuses 100
NAVER_PRICE_SOURCE = 'naver_index_price'
YAHOO_PRICE_SOURCE = 'yahoo_chart_daily'
REQUEST_HEADERS = {'User-Agent': 'Mozilla/5.0 (compatible; PolarMeterCache/1.0)'}
FLOW_RETENTION_SESSIONS = 80
FLOW_BACKFILL_PER_RUN = 25
FLOW_SETTLE_TIME_KST = (15, 40)
PREVIOUS_CLOSE_TOLERANCE = 0.005  # index points: Naver rounds to 0.01, Yahoo carries float noise
FLOW_SOURCE_ID = 'public-investor-flow-delayed'

Fetch = Callable[[str], Any]


def fetch_json(url: str, timeout: int = 15) -> Any:
    def once() -> Any:
        request = urllib.request.Request(url, headers=REQUEST_HEADERS)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode('utf-8'))
    # One retry only: about 45 symbols are fetched, so a dead endpoint must not add minutes.
    return with_retry(once, delays=(1.0,))


def number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    text = str(value or '').replace(',', '').replace('+', '').strip()
    try:
        parsed = float(text)
    except ValueError:
        return None
    return parsed if math.isfinite(parsed) else None


def series_from_chart(payload: dict[str, Any]) -> v3.Series | None:
    result = (payload.get('chart', {}).get('result') or [None])[0]
    if not isinstance(result, dict):
        return None
    meta = result.get('meta') or {}
    zone = ZoneInfo(str(meta.get('exchangeTimezoneName') or 'UTC'))
    stamps = result.get('timestamp') or []
    closes = ((result.get('indicators', {}).get('quote') or [{}])[0]).get('close') or []
    # 2026-12-12: ETF(SPY·SOXX·EWY·HYG 등)는 배당락일에 비수정 종가가 분배금만큼 떨어져 하락처럼 읽혔다.
    # 일봉에 배당 수정 종가(adjclose)가 같은 길이로 있으면 그것을 쓴다. 가장 최근 봉의 수정 종가는 실제 종가와 같아
    # 아래의 지연 시세(오늘 값)와 이어 붙여도 수익률이 맞다. 지수(^KS11 등)는 두 값이 같아 바뀌는 것이 없다.
    adjusted = ((result.get('indicators', {}).get('adjclose') or [{}])[0]).get('adjclose') or []
    # 12-12 애착이 검수: 수정 종가가 일부 봉에서만 비면 비수정 값과 섞여 가짜 급등락이 생긴다. 종가가 있는 봉마다
    # 수정 종가도 다 있을 때만 바꾸고, 하나라도 비면 전체를 비수정 종가로 둔다(섞지 않음).
    if (len(adjusted) == len(closes)
            and any(number(value) is not None for value in adjusted)
            and all(number(adj) is not None for adj, raw in zip(adjusted, closes) if number(raw) is not None)):
        closes = list(adjusted)
    points = {}
    for ts, close in zip(stamps, closes):
        points[datetime.fromtimestamp(float(ts), zone).date().isoformat()] = number(close)
    # Today's bar can lag the quote; the delayed quote is today's value.
    price, quote_time = number(meta.get('regularMarketPrice')), meta.get('regularMarketTime')
    if price is not None and isinstance(quote_time, (int, float)):
        quote_day = datetime.fromtimestamp(float(quote_time), zone).date().isoformat()
        # Only the latest session: a quote never rewrites an earlier settled bar.
        if not points or quote_day >= max(points):
            points[quote_day] = price
    return v3.Series(points.items()) if points else None


def fetch_daily_series(symbols: tuple[str, ...] = v3.SYMBOLS, fetch: Fetch = fetch_json,
                       pause: float = 0.15) -> tuple[dict[str, v3.Series], list[str]]:
    def one(symbol: str) -> v3.Series | None:
        try:
            return series_from_chart(fetch(YAHOO_DAILY_URL.format(symbol=urllib.parse.quote(symbol, safe=''))))
        except Exception:  # pragma: no cover - network diagnostic
            return None
        finally:
            if pause:
                time.sleep(pause)

    parsed = list(zip(symbols, map_in_order(one, symbols)))
    return {symbol: row for symbol, row in parsed if row}, [symbol for symbol, row in parsed if not row]


def flow_row_settled(day: str, fetched_at: datetime) -> bool:
    close = datetime.fromisoformat(day).replace(hour=FLOW_SETTLE_TIME_KST[0], minute=FLOW_SETTLE_TIME_KST[1], tzinfo=KST)
    return fetched_at >= close


def fetch_flow_day(day: str, fetch: Fetch) -> dict[str, dict[str, float]] | None:
    row = {}
    for market in ('KOSPI', 'KOSDAQ'):
        payload = fetch(NAVER_FLOW_URL.format(market=market, day=day.replace('-', '')))
        if not isinstance(payload, dict) or payload.get('bizdate') != day.replace('-', ''):
            return None
        values = {actor: number(payload.get(field)) for actor, field in (
            ('foreign', 'foreignValue'), ('institution', 'institutionalValue'), ('personal', 'personalValue'))}
        if any(v is None for v in values.values()):
            return None
        row[market.lower()] = values
    return row


def update_investor_flows(previous: dict[str, Any] | None, kr_sessions: list[str], now: datetime,
                          fetch: Fetch = fetch_json, pause: float = 0.2) -> dict[str, Any]:
    """Keep a per-session ledger; refetch only today and rows stored before their close."""
    items = {item['date']: item for item in ((previous or {}).get('items') or [])
             if isinstance(item, dict) and isinstance(item.get('date'), str)}
    if not kr_sessions:
        # No session calendar (index fetch failed) is not a retention decision: keep every row.
        kept = [items[d] for d in sorted(items)]
        return {**(previous or {}), 'version': 'investor-flows-v1', 'sourceId': FLOW_SOURCE_ID,
                'sourceLabel': '네이버 증권 (지연)', 'unit': 'KRW_100M',
                'status': 'unavailable', 'reason': 'session_calendar_unavailable', 'items': kept}
    wanted = kr_sessions[-FLOW_RETENTION_SESSIONS:]
    today = wanted[-1] if wanted else None
    stale = [d for d in wanted if d not in items or not items[d].get('settled')]
    # Newest first so the score has today and recent history before old backfill.
    targets = ([today] if today else []) + [d for d in reversed(stale) if d != today][:FLOW_BACKFILL_PER_RUN]
    fetched_at = now.astimezone(KST)
    errors = 0
    for day in targets:
        try:
            row = fetch_flow_day(day, fetch)
        except Exception:  # pragma: no cover - network diagnostic
            row, errors = None, errors + 1
        if pause:
            time.sleep(pause)
        if row:
            items[day] = {'date': day, **row, 'settled': flow_row_settled(day, fetched_at),
                          'fetchedAt': now.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')}
    kept = [items[d] for d in sorted(items) if d in set(wanted)]
    return {
        'version': 'investor-flows-v1',
        'sourceId': FLOW_SOURCE_ID,
        'sourceLabel': '네이버 증권 (지연)',
        'unit': 'KRW_100M',
        'updatedAt': now.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z'),
        'status': 'ok' if today in items else 'unavailable',
        'fetchErrors': errors,
        'items': kept,
    }


def flows_by_date(ledger: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item['date']: item for item in ledger.get('items') or []}


def naver_previous_close(market: str, session_day: str, fetch: Fetch = fetch_json) -> float | None:
    """Official close of the session before `session_day`, from Naver's daily rows."""
    rows = fetch(NAVER_PRICE_URL.format(market=market))
    if not isinstance(rows, list):
        return None
    # Newest first. The day need not be the first row: just after 09:00 Naver already lists today
    # while the delayed quote is still yesterday's, and the change must not fall back to Yahoo's base.
    for row, before in zip(rows, rows[1:]):
        if row.get('localTradedAt') == session_day:
            close = number(before.get('closePrice'))
            return close if close and close > 0 and str(before.get('localTradedAt') or '9') < session_day else None
    return None


def naver_kospi_prices(rows: Any) -> dict[str, dict[str, Any]]:
    """Naver daily index rows -> {day: {open, close, source}}. A zero or unreadable price is None."""
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(rows, list):
        return out
    for row in rows:
        day = row.get('localTradedAt') if isinstance(row, dict) else None
        if not isinstance(day, str) or len(day) != 10:
            continue
        values = {key: number(row.get(field)) for key, field in (('open', 'openPrice'), ('close', 'closePrice'))}
        out[day] = {key: (value if value and value > 0 else None) for key, value in values.items()}
        out[day]['source'] = NAVER_PRICE_SOURCE
    return out


def yahoo_kospi_prices(payload: Any) -> dict[str, dict[str, Any]]:
    """Fallback only: Yahoo ^KS11 daily open/close. An open equal to the previous close is a known bad value, so None."""
    result = ((payload or {}).get('chart', {}).get('result') or [None])[0] if isinstance(payload, dict) else None
    if not isinstance(result, dict):
        return {}
    zone = ZoneInfo(str((result.get('meta') or {}).get('exchangeTimezoneName') or 'Asia/Seoul'))
    quote = ((result.get('indicators', {}).get('quote') or [{}])[0])
    out: dict[str, dict[str, Any]] = {}
    previous_close = None
    for stamp, open_price, close_price in zip(result.get('timestamp') or [], quote.get('open') or [], quote.get('close') or []):
        day = datetime.fromtimestamp(float(stamp), zone).date().isoformat()
        o, c = number(open_price), number(close_price)
        if o is not None and previous_close is not None and abs(o - previous_close) < 1e-9:
            o = None
        out[day] = {'open': o if o and o > 0 else None, 'close': c if c and c > 0 else None, 'source': YAHOO_PRICE_SOURCE}
        if c:
            previous_close = c
    return out


def fetch_kospi_daily(fetch: Fetch = fetch_json, market: str = 'KOSPI') -> dict[str, dict[str, Any]]:
    """KOSPI official daily open/close by day for the morning forecast (inputs and scoring).

    Naver first; Yahoo only when Naver returns nothing, and then each row says so in `source`. Never raises.
    """
    try:
        rows = naver_kospi_prices(fetch(NAVER_DAILY_PRICE_URL.format(market=market, size=NAVER_DAILY_PAGE_SIZE)))
    except Exception:  # pragma: no cover - network diagnostic
        rows = {}
    if rows:
        return rows
    try:
        symbol = '^KS11' if market == 'KOSPI' else '^KQ11'
        return yahoo_kospi_prices(fetch(YAHOO_DAILY_URL.format(symbol=urllib.parse.quote(symbol, safe=''))))
    except Exception:  # pragma: no cover - network diagnostic
        return {}


def cross_check_kr_previous_close(signals: dict[str, Any], now: datetime, fetch: Fetch = fetch_json) -> list[dict[str, Any]]:
    """Recompute KOSPI/KOSDAQ change from the official previous close whenever the quote's base differs.

    2026-11-04: a missing Yahoo bar made the base the 11/02 close and published a
    flat open as -3.54%. 2026-12-23: Yahoo's 12/22 close was 6.2 points low, so +0.97% was
    published as +1.09%. The base is the session before the quote's own KST date.
    """
    applied = []
    for key, market in (('kospi', 'KOSPI'), ('kosdaq', 'KOSDAQ')):
        signal = signals.get(key)
        if not isinstance(signal, dict):
            continue
        value, base = number(signal.get('value')), number(signal.get('previousClose'))
        observed = signal.get('dataAsOf')
        try:
            day = datetime.fromisoformat(str(observed).replace('Z', '+00:00')).astimezone(KST).date().isoformat()
            official = naver_previous_close(market, day, fetch)
        except Exception:
            continue
        if value is None or official is None:
            continue
        if base is not None and abs(base - official) <= PREVIOUS_CLOSE_TOLERANCE:
            continue
        signal['previousClose'] = official
        signal['change'] = value - official
        signal['changePct'] = (value / official - 1) * 100
        signal['previousCloseCheck'] = {'source': 'naver-finance-public', 'corrected': True,
                                        'replacedPreviousClose': base}
        applied.append({'key': key, 'from': base, 'to': official})
    return applied


def _pct_text(value: float | None) -> str:
    return '확인 중' if value is None else f'{value:+.1f}%'


def link_signals(series: dict[str, v3.Series], flows: dict[str, dict[str, Any]], kr_day: str | None,
                 fx_signal: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Four numbers that carry the US session into the KR session, each with a plain reading.

    The won uses the published usd_krw quote when it is usable, so every screen shows one rate.
    """
    if not kr_day:
        return []
    rows: list[dict[str, Any]] = []

    def last(symbol: str, before: bool = False) -> tuple[str | None, float | None, float | None]:
        s = series.get(symbol)
        if not s:
            return None, None, None
        i = s.index_before(kr_day) if before else s.index_on_or_before(kr_day)
        if i < 1:
            return None, None, None
        return s.dates[i], s.closes[i], s.ret(i)

    fx_day, fx_value, fx_pct = last('KRW=X')
    if fx_signal and fx_signal.get('status') in {'ok', 'suspect'} and number(fx_signal.get('value')) is not None:
        fx_value, fx_pct = number(fx_signal.get('value')), number(fx_signal.get('changePct'))
        observed = str(fx_signal.get('dataAsOf') or '')
        fx_day = observed[:10] or fx_day
    if fx_value is not None:
        tone = 'minus' if (fx_pct or 0) >= 0.4 else 'plus' if (fx_pct or 0) <= -0.4 else 'neutral'
        read = {'minus': ('원화 약세: 외국인 자금에 부담', 'Weaker won: a headwind for foreign money'),
                'plus': ('원화 강세: 외국인 자금에 우호', 'Stronger won: supportive for foreign money'),
                'neutral': ('환율 변화 작음', 'Little change in the won')}[tone]
        rows.append({'key': 'usd_krw', 'nameKo': '원/달러 환율', 'nameEn': 'USD/KRW', 'value': f'{fx_value:,.1f}원',
                     'changePct': fx_pct, 'tone': tone, 'readKo': f'{_pct_text(fx_pct)} · {read[0]}',
                     'readEn': f'{_pct_text(fx_pct)} · {read[1]}', 'asOf': fx_day})
    ewy_day, ewy_value, ewy_pct = last('EWY', before=True)
    if ewy_pct is not None:
        tone = 'plus' if ewy_pct >= 0.5 else 'minus' if ewy_pct <= -0.5 else 'neutral'
        read = {'plus': ('미국 투자자가 한국 주식을 더 샀어요', 'US investors bid up Korean stocks'),
                'minus': ('미국 투자자가 한국 주식을 팔았어요', 'US investors sold Korean stocks'),
                'neutral': ('밤사이 큰 변화 없음', 'Little overnight change')}[tone]
        rows.append({'key': 'ewy', 'nameKo': '밤사이 미국 상장 한국 ETF', 'nameEn': 'Korea ETF in New York overnight',
                     'value': _pct_text(ewy_pct), 'changePct': ewy_pct, 'tone': tone,
                     'readKo': f'{ewy_day} 미국장 · {read[0]}', 'readEn': f'{ewy_day} US session · {read[1]}', 'asOf': ewy_day})
    today = flows.get(kr_day)
    if today:
        net = sum(float((today.get(m) or {}).get('foreign') or 0) for m in ('kospi', 'kosdaq'))
        history = [sum(float((flows[d].get(m) or {}).get('foreign') or 0) for m in ('kospi', 'kosdaq'))
                   for d in sorted(flows) if d < kr_day][-v3.FLOW_HISTORY_DAYS:]
        typical = math.sqrt(sum(v * v for v in history) / len(history)) if history else None
        tone = 'plus' if net > 0 else 'minus' if net < 0 else 'neutral'
        size = '' if not typical else f' · 평소 규모의 {abs(net) / typical:.1f}배'
        size_en = '' if not typical else f' · {abs(net) / typical:.1f}x a typical day'
        action = ('순매수', 'net buying') if net > 0 else ('순매도', 'net selling') if net < 0 else ('보합', 'flat')
        rows.append({'key': 'foreign_flow', 'nameKo': '외국인 순매수 (코스피+코스닥)', 'nameEn': 'Foreign net buying (KOSPI+KOSDAQ)',
                     'value': f'{net:+,.0f}억', 'changePct': None, 'tone': tone,
                     'readKo': f'외국인 {action[0]}{size}' + ('' if today.get('settled') else ' · 장중 누적'),
                     'readEn': f'Foreign {action[1]}{size_en}' + ('' if today.get('settled') else ' · intraday'),
                     'asOf': kr_day})
    us_day, _, soxx_pct = last('SOXX', before=True)
    kr_semi_day, _, kr_semi_pct = last('091160.KS')
    if soxx_pct is not None and kr_semi_pct is not None and kr_semi_day == kr_day:
        same = (soxx_pct >= 0) == (kr_semi_pct >= 0)
        tone = ('plus' if kr_semi_pct >= 0 else 'minus') if same else 'neutral'
        read = ('같은 방향으로 움직임' if same else '한국으로 이어지지 않음',
                'moved the same way' if same else 'did not carry into Korea')
        rows.append({'key': 'semis_link', 'nameKo': '반도체 미국 → 한국', 'nameEn': 'Chips: US → Korea',
                     'value': f'한국 {_pct_text(kr_semi_pct)}', 'changePct': kr_semi_pct, 'usChangePct': soxx_pct,
                     'tone': tone, 'readKo': f'미국 {_pct_text(soxx_pct)} 뒤 · {read[0]}',
                     'readEn': f'After US {_pct_text(soxx_pct)} · {read[1]}', 'asOf': kr_day})
    return rows


def apply_v3_layers(snapshot: dict[str, Any], previous_public: dict[str, Any] | None, now: datetime | None = None,
                    fetch: Fetch = fetch_json, pause: float = 0.15) -> dict[str, Any]:
    """Attach scoreCoreV3, investorFlows, linkSignals, morningForecast, coachBrief and pushOutbox. Never raises."""
    now = now or datetime.now(timezone.utc)
    series: dict[str, v3.Series] = {}
    try:
        series, failed = fetch_daily_series(fetch=fetch, pause=pause)
        kr_sessions = v3.session_dates(series, '^KS11')
        ledger = update_investor_flows((previous_public or {}).get('investorFlows'), kr_sessions, now, fetch, pause)
        flows = flows_by_date(ledger)
        signals = snapshot.get('signals') or {}
        index_pct = {symbol: number((signals.get(key) or {}).get('changePct'))
                     for symbol, key in (('^KS11', 'kospi'), ('^KQ11', 'kosdaq'), ('SPY', 'sp500'),
                                         ('QQQ', 'nasdaq100'), ('IWM', 'iwm'))
                     if (signals.get(key) or {}).get('status') in {'ok', 'suspect'}}
        core = v3.build_score_core_v3(series, flows, snapshot.get('generatedAt'), index_pct)
        core['missingInputs'] = failed
        snapshot['scoreCoreV3'] = core
        snapshot['investorFlows'] = ledger
        snapshot['linkSignals'] = link_signals(series, flows, kr_sessions[-1] if kr_sessions else None, signals.get('usd_krw'))
    except Exception as error:  # pragma: no cover - keep v2 publishing
        snapshot['scoreCoreV3'] = {'schemaVersion': v3.SCHEMA_VERSION, 'formulaVersion': v3.FORMULA_VERSION,
                                   'generatedAt': snapshot.get('generatedAt'), 'status': 'unavailable',
                                   'reason': type(error).__name__}
        snapshot.setdefault('investorFlows', (previous_public or {}).get('investorFlows'))
        snapshot.setdefault('linkSignals', [])
    # The home thermometer (three-year position, not a forecast) fetches its own ten-year bars; never raises.
    thermo.apply_thermo(snapshot, previous_public, now, fetch, lambda: fetch_kospi_daily(fetch))
    # The morning forecast reuses the daily series above (Yahoo is not called twice) and never raises.
    morning_forecast.apply_morning_forecast(snapshot, previous_public, series, now, fetch)
    # The evening brief (tonight's US start and how often such a start held) fetches its own futures data; never raises.
    evening_brief.apply_evening_brief(snapshot, previous_public, now, fetch)
    # The week outlook (7 calendar days, reissued at fixed slots) fetches its own bars only when a slot changes; never raises.
    week_outlook.apply_week_outlook(snapshot, previous_public, now, fetch)
    # The coach brief reads everything attached above (forecast, scores, flows, links) and never raises.
    coach_brief.apply_coach_brief(snapshot, now)
    # On a big-move day, the same-direction reports of the session and the cause their headlines name; never raises.
    move_cause.apply_move_cause(snapshot, now)
    # The push outbox lists what the sender Worker may deliver, from the forecast block alone, and never raises.
    push_outbox.apply_push_outbox(snapshot, now, fetch)   # fetch: Monday futures for a weekend-issued forecast
    return snapshot
