#!/usr/bin/env python3
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import polarmeter_cache_snapshot as cache
import polarmeter_data_freshness_audit as freshness
from polarmeter_daily_close_reference_contract import check_daily_close_reference
from polarmeter_session_close_contract import check_session_close_reference
from polarmeter_free_cache_worker import public_signal_reason, snapshot_score_point
from polarmeter_cache_snapshot import (
    MAX_STALE_SIGNAL_AGE_HOURS,
    US_ACTIVE_MARKET_STALE_KEYS,
    choose_signal,
    hard_stale_reason,
    signal_reliability,
    stale_signal_is_too_old,
    validate_candidate,
)
from polarmeter_free_provider_probe import session_closing_bar_close, yahoo_chart_change_fields
from polarmeter_news_rss_probe import cause_aware_display_headline, classify_relevance, english_market_context_translation, koreanize_english_headline, market_burden_tone, normalize_items


def check_consistent_quote_change_basis() -> None:
    # Mixed provider fields must never publish a fall alongside a positive rate.
    # Recompute both fields from the same chosen previous close, for all symbols.
    cases = (
        ({'regularMarketPrice': 100.78, 'regularMarketPreviousClose': 103.66,
          'regularMarketChangePercent': 2.274}, [], 103.66),
        ({'regularMarketPrice': 1327.56, 'regularMarketPreviousClose': 1333.43,
          'regularMarketChange': -5.87, 'regularMarketChangePercent': -0.3969}, [], 1333.43),
        ({'regularMarketPrice': 105, 'regularMarketPreviousClose': 100,
          'regularMarketChange': -2, 'regularMarketChangePercent': -2}, [], 100),
        ({'regularMarketPrice': 100, 'regularMarketPreviousClose': 100,
          'regularMarketChange': 5, 'regularMarketChangePercent': 5}, [], 100),
        ({'regularMarketPrice': 101, 'chartPreviousClose': 50,
          'regularMarketChange': -1, 'regularMarketChangePercent': -1}, [50, 100, 101], 100),
        ({'regularMarketPrice': 101, 'chartPreviousClose': 100,
          'regularMarketChangePercent': -1}, [], 100),
    )
    for meta, closes, expected_previous in cases:
        original = dict(meta)
        price, change, pct, previous, source = yahoo_chart_change_fields(
            meta, closes, prefer_daily_series_previous=True)
        assert meta == original and previous == expected_previous
        assert abs(change - (price - previous)) < 1e-10
        assert abs(pct - change / previous * 100) < 1e-10
        assert change * pct >= 0
        assert source != 'meta_change'
    # With no previous-close evidence, preserve the provider's direct pair.
    price, change, pct, previous, source = yahoo_chart_change_fields(
        {'regularMarketPrice': 101, 'regularMarketChange': 1, 'regularMarketChangePercent': 1}, [])
    assert (price, change, pct, previous, source) == (101, 1, 1, None, 'meta_change')


def check_missing_previous_session_bar() -> None:
    # 2026-11-04 live: Yahoo's ^KS11 daily bar for 11/03 had a null close, so the
    # 11/02 close was used and a flat open published as KOSPI -3.54%.
    seoul = ZoneInfo('Asia/Seoul')
    days = ('2026-10-30', '2026-11-02', '2026-11-03', '2026-11-04')
    stamps = [int(datetime.fromisoformat(f'{day}T09:00:00').replace(tzinfo=seoul).timestamp()) for day in days]
    meta = {'regularMarketPrice': 5651.85, 'exchangeTimezoneName': 'Asia/Seoul',
            'chartPreviousClose': 6012.44, 'regularMarketTime': stamps[-1] + 3600}
    gap = [5730.74, 5859.08, None, 5651.85]
    recovered_for = []

    def recover(timestamp):
        recovered_for.append(datetime.fromtimestamp(timestamp, seoul).date().isoformat())
        return 5649.43

    price, change, pct, previous, source = yahoo_chart_change_fields(
        meta, gap, prefer_daily_series_previous=True, timestamps=stamps, recover_session_close=recover)
    assert recovered_for == ['2026-11-03'] and previous == 5649.43
    assert source == 'intraday_previous_close_recovered' and abs(pct - (5651.85 / 5649.43 - 1) * 100) < 1e-9
    # Without a recovered close the move is unknown, never measured from 11/02 or the range start.
    price, change, pct, previous, source = yahoo_chart_change_fields(
        meta, gap, prefer_daily_series_previous=True, timestamps=stamps, recover_session_close=lambda _: None)
    assert (price, change, pct, previous, source) == (5651.85, None, None, None, 'previous_session_bar_missing')
    assert validate_candidate('kospi', {'status': 'ok', 'price': price, 'changePct': pct})[0] == 'partial'
    # Complete bars: the previous session's bar, also before today's bar exists.
    price, change, pct, previous, source = yahoo_chart_change_fields(
        meta, [5730.74, 5859.08, 5648.79, 5651.85], prefer_daily_series_previous=True, timestamps=stamps)
    assert previous == 5648.79 and source == 'daily_series_previous_close'
    price, change, pct, previous, source = yahoo_chart_change_fields(
        meta, [5730.74, 5859.08, 5648.79], prefer_daily_series_previous=True, timestamps=stamps[:3])
    assert previous == 5648.79 and source == 'daily_series_previous_close'
    # Recovery takes only the bar that ends the session (Yahoo KR period 09:00-15:00).
    start, end = stamps[2], stamps[2] + 6 * 3600
    bars = [start + 1800 * index for index in range(12)]

    def intraday(closes):
        return {'meta': {'tradingPeriods': [[{'start': start, 'end': end}]]}, 'timestamp': bars,
                'indicators': {'quote': [{'close': closes}]}}
    full = [5700.0 + index for index in range(11)] + [5649.43]
    assert session_closing_bar_close(intraday(full), stamps[2], seoul) == 5649.43
    assert session_closing_bar_close(intraday([5700.0] + [None] * 11), stamps[2], seoul) is None
    assert session_closing_bar_close({**intraday(full), 'meta': {}}, stamps[2], seoul) is None


def check_weekend_placeholder_bar() -> None:
    # 2026-11-09 live: Yahoo DX-Y.NYB daily bars carry an empty Sunday 11/08 bar.
    # On Monday the change must come from Friday 11/06, not be left unknown.
    new_york = ZoneInfo('America/New_York')
    days = ('2026-11-05', '2026-11-06', '2026-11-08', '2026-11-09')
    stamps = [int(datetime.fromisoformat(f'{day}T00:00:00').replace(tzinfo=new_york).timestamp()) for day in days]
    meta = {'regularMarketPrice': 102.048, 'exchangeTimezoneName': 'America/New_York',
            'regularMarketTime': stamps[-1] + 2 * 3600}
    price, change, pct, previous, source = yahoo_chart_change_fields(
        meta, [101.55, 102.30, None, 102.048], prefer_daily_series_previous=True, timestamps=stamps,
        recover_session_close=lambda _: None)
    assert previous == 102.30 and source == 'daily_series_previous_close'
    assert abs(pct - (102.048 / 102.30 - 1) * 100) < 1e-9
    # A weekday null bar is still a real session gap: change stays unknown.
    weekday = ('2026-11-04', '2026-11-05', '2026-11-06', '2026-11-09')
    stamps = [int(datetime.fromisoformat(f'{day}T00:00:00').replace(tzinfo=new_york).timestamp()) for day in weekday]
    meta = {**meta, 'regularMarketTime': stamps[-1] + 2 * 3600}
    result = yahoo_chart_change_fields(
        meta, [101.51, 101.55, None, 102.048], prefer_daily_series_previous=True, timestamps=stamps,
        recover_session_close=lambda _: None)
    assert result[4] == 'previous_session_bar_missing'


def check_holiday_placeholder_bar() -> None:
    # 2026-12-28 live: ^VIX carried an empty bar for Friday 12-25 (US holiday); the change is from 12-24.
    def change(zone_name: str, days: tuple, closes: list, price: float) -> tuple:
        zone = ZoneInfo(zone_name)
        stamps = [int(datetime.fromisoformat(f'{day}T08:00:00').replace(tzinfo=zone).timestamp()) for day in days]
        return yahoo_chart_change_fields({'regularMarketPrice': price, 'regularMarketTime': stamps[-1] + 3600,
                                          'exchangeTimezoneName': zone_name}, closes,
                                         prefer_daily_series_previous=True, timestamps=stamps)

    days = ('2026-12-23', '2026-12-24', '2026-12-25', '2026-12-28')
    result = change('America/Chicago', days, [15.68, 14.82, None, 17.15], 17.15)
    assert result[3] == 14.82 and abs(result[2] - 15.7220) < 0.001 and result[4] == 'daily_series_previous_close', result
    assert change('Asia/Seoul', days, [5223.44, 5246.43, None, 5139.09], 5139.09)[3] == 5246.43
    # A holiday bar that does carry a close is used, and an empty trading day is still a gap.
    assert change('America/Chicago', days, [15.68, 14.82, 14.9, 17.15], 17.15)[3] == 14.9
    assert change('America/Chicago', days, [15.68, None, None, 17.15], 17.15)[4] == 'previous_session_bar_missing'
    # A day that is a holiday elsewhere is a trading day here (Seoul was closed on 2026-10-09, New York was open).
    october = ('2026-10-07', '2026-10-08', '2026-10-09', '2026-10-12')
    assert change('America/New_York', october, [1.0, 2.0, None, 3.0], 3.0)[4] == 'previous_session_bar_missing'
    assert change('Asia/Seoul', october, [1.0, 2.0, None, 3.0], 3.0)[3] == 2.0


def check_same_close_keeps_chart() -> None:
    from unittest.mock import patch
    import polarmeter_cache_snapshot as snap
    now = datetime(2026, 12, 28, 8, 0, tzinfo=timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz else now.replace(tzinfo=None)

    def candidate(value: float, as_of: str, points: int, quality: int = 1) -> dict:
        history = {'status': 'ok' if points else 'unavailable', 'points': [{}] * points}
        return {'signal': {'key': 'sp500', 'value': value, 'changePct': 0.79, 'dataAsOf': as_of, 'status': 'stale', 'history': history},
                'quality': 'stale', 'qualityRank': quality, 'freshnessRank': 2,
                'ageHours': (now - datetime.fromisoformat(as_of.replace('Z', '+00:00'))).total_seconds() / 3600}

    late = candidate(740.23, '2026-12-24T21:59:55Z', 0)
    chart = candidate(740.23, '2026-12-24T18:00:00Z', 251)
    with patch.object(snap, 'datetime', Clock):
        assert snap.same_close_with_chart('sp500', late, [late, chart]) is chart
        for other in (candidate(740.24, '2026-12-24T18:00:00Z', 251),     # another price, by a cent
                      candidate(740.23, '2026-12-23T21:00:00Z', 251),     # another session
                      candidate(740.23, '2026-12-24T18:00:00Z', 0),       # no chart either
                      candidate(740.23, '2026-12-24T18:00:00Z', 251, 0)):  # lower quality
            assert snap.same_close_with_chart('sp500', late, [late, other]) is late, other
        assert snap.same_close_with_chart('sp500', chart, [late, chart]) is chart
        live = candidate(740.23, '2026-12-28T07:59:00Z', 0)   # a quote after that session is never swapped for its close
        assert snap.same_close_with_chart('sp500', live, [live, chart]) is live


def check_vix_stress_preservation() -> None:
    now = datetime.now(timezone.utc)
    observed_at = now.isoformat().replace('+00:00', 'Z')
    signal = {'key': 'vix', 'label': 'CBOE VIX'}
    item = {'key': 'vix', 'symbol': '^VIX', 'status': 'ok', 'price': 24.69,
            'changePct': 50.0, 'asOf': observed_at}

    def select(**changes):
        return choose_signal(signal, {'public-chart-delayed': [{**item, **changes}]}, {})

    def audit_errors(selected):
        signals = {
            key: {'status': 'ok', 'value': 1, 'changePct': 0, 'dataAsOf': observed_at}
            for key in freshness.CRITICAL_SIGNAL_REQUIRED_FIELDS
        }
        signals['vix'] = selected
        return freshness.audit({'generatedAt': observed_at, 'signals': signals}, {})

    # Boundary, stress and rapid relief remain observations, never normal/hidden.
    for change_pct in (12.01, 20.0, 20.01, 50.0, 100.0, -20.01, -50.0):
        selected = select(changePct=change_pct)
        assert selected['status'] == 'suspect', (change_pct, selected)
        assert selected['valuePolicy'] == 'show'
        assert selected['value'] == item['price']
        assert selected['changePct'] == change_pct
        assert selected['dataAsOf'] == observed_at
        assert selected['reliability']['confidencePolicy'] == 'low_large_move_until_corroborated'
        assert public_signal_reason(selected)['publicReasonCode'] == 'large_move_review'
        point = snapshot_score_point(selected, 'vix')
        assert point['status'] == 'suspect' and point['close'] == item['price']
        assert point['pct'] == change_pct
        assert audit_errors(selected) == []
    assert select(changePct=12.0)['status'] == 'ok'

    # Do not weaken value validity or the existing freshness/coverage gate.
    for price in (None, '', 'bad', 0, -1, True, float('nan'), float('inf'), float('-inf')):
        selected = select(price=price)
        assert selected['status'] not in {'ok', 'suspect', 'stale'}
        assert selected['valuePolicy'] != 'show'
        assert audit_errors(selected)
    for change_pct in (None, '', 'bad', True, float('nan'), float('inf'), -100, -101):
        selected = select(changePct=change_pct)
        assert selected['status'] not in {'ok', 'suspect', 'stale'}
        assert audit_errors(selected)
    for timestamp in (None, '', 'bad', True, float('nan'), float('inf'), 10**30):
        selected = select(asOf=timestamp)
        assert selected['status'] not in {'ok', 'suspect', 'stale'}
        assert selected['dataAsOf'] is None
        assert audit_errors(selected)
    # Ten days: after a Friday holiday, 96 hours ago is still the last US session, which the audit accepts.
    stale_at = (now - timedelta(days=10)).isoformat().replace('+00:00', 'Z')
    old = select(asOf=stale_at)
    assert old['status'] == 'stale' and old['dataAsOf'] == stale_at
    assert any('too old' in error for error in audit_errors(old))
    missing_time = {**select(), 'dataAsOf': None}
    assert any('missing dataAsOf' in error for error in audit_errors(missing_time))
    # Stress data must not silently lose to an older normal last-known-good value.
    previous = {'vix': {'value': 16.46, 'changePct': 1, 'status': 'ok',
                        'dataAsOf': (now - timedelta(hours=1)).isoformat()}}
    selected = choose_signal(signal, {'public-chart-delayed': [item]}, previous)
    assert selected['status'] == 'suspect' and selected['value'] == item['price']
    assert selected['dataAsOf'] == observed_at
    selected = choose_signal(signal, {}, previous)
    assert selected['status'] == 'stale' and selected['value'] == 16.46
    assert selected['dataAsOf'] == previous['vix']['dataAsOf']
    # The change is VIX-specific, not a blanket removal of anomaly rejection.
    assert validate_candidate('sp500', {'status': 'ok', 'price': 100, 'changePct': 30})[0] == 'invalid'
    # 2026-11-24: an 8% Nasdaq day (Jensen Huang's return) is the market, not a bad quote.
    assert validate_candidate('nasdaq100', {'status': 'ok', 'price': 657, 'changePct': 8.0})[0] == 'suspect'
    assert validate_candidate('sp500', {'status': 'ok', 'price': 100, 'changePct': 20})[0] == 'suspect'


def check_large_move_corroboration() -> None:
    from polarmeter_cache_snapshot import corroborate_large_moves

    def sig(pct, status='suspect', at='2026-11-23T15:15:30Z', reason='changePct_suspect>5.0', provider='public-chart-delayed'):
        return {'status': status, 'qualityStatus': status, 'qualityReason': reason if status == 'suspect' else None,
                'changePct': pct, 'dataAsOf': at, 'provider': provider,
                'reliability': {'displayBadge': '변동 큼 · 보조 확인'}}
    signals = {'sp500': sig(4.76, 'ok'), 'nasdaq100': sig(8.03), 'soxx': sig(13.6, reason='changePct_suspect>6.0'),
               'smh': sig(15.5, reason='changePct_suspect>6.0'), 'vix': sig(-22.9, reason='changePct_out_of_range>20.0'),
               'iwm': sig(3.0, 'ok'), 'eem': sig(8.0, reason='changePct_suspect>6.0'), 'kospi': sig(1.0, 'ok')}
    corroborate_large_moves(signals)
    for key in ('nasdaq100', 'soxx', 'smh', 'vix', 'eem'):
        assert signals[key]['status'] == 'ok' and signals[key]['qualityStatus'] == 'ok', (key, signals[key])
        assert signals[key]['qualityReason'].startswith('large_move_corroborated_by:'), key
        assert '확인' not in signals[key]['reliability']['displayBadge'], key
    # A lone jump with calm peers stays flagged.
    lone = {'sp500': sig(0.3, 'ok'), 'nasdaq100': sig(9.0), 'soxx': sig(0.5, 'ok'), 'smh': sig(0.4, 'ok'), 'iwm': sig(0.2, 'ok')}
    corroborate_large_moves(lone)
    assert lone['nasdaq100']['status'] == 'suspect'
    # Opposite-direction peers do not confirm, and neither does a peer quote from hours earlier.
    split = {'sp500': sig(-4.0, 'ok'), 'nasdaq100': sig(8.0), 'soxx': sig(9.0, 'ok', at='2026-11-23T10:00:00Z')}
    corroborate_large_moves(split)
    assert split['nasdaq100']['status'] == 'suspect'
    # Range/price problems are not move-size questions: never promoted.
    odd = {'kospi': sig(7.0, reason='price_out_of_range'), 'kosdaq': sig(7.0, 'ok')}
    corroborate_large_moves(odd)
    assert odd['kospi']['status'] == 'suspect'


def check_news_contradicted_by_live() -> None:
    from datetime import datetime, timezone
    from polarmeter_cache_snapshot import drop_news_contradicted_by_live
    now = datetime(2026, 11, 23, 15, 45, tzinfo=timezone.utc)
    def item(head, at):
        return {'headline': head, 'displayHeadline': head, 'publishedAt': at}
    news = {'items': [
        item('S&P500·다우 약세 흐름은 미국장 부담을 키울 수 있음', '2026-11-23T11:59:00Z'),
        item('VIX 급등은 미국장 불안이 커진 신호', '2026-11-23T12:10:00Z'),
        item('젠슨 황 복귀에 엔비디아 28% 폭등…나스닥 5.9% 급등', '2026-11-23T15:08:00Z'),
        item('나스닥 하락 전환', '2026-11-23T15:20:00Z'),          # fresh: kept, may be a real intraday turn
        item('금리 상승은 미국 주식 부담 신호', '2026-11-23T10:18:00Z'),  # rates, not an index direction
        item('코스피 3.3% 하락', '2026-11-23T11:11:00Z'),
        {**item('젠슨 황 CEO 복귀에 나스닥 선물 급락', '2026-11-23T15:40:00Z'),
         'originalHeadline': 'Nasdaq futures tripped a circuit breaker built for market crashes'},  # fresh but our misreading
    ]}
    live = {'sp500': {'status': 'ok', 'changePct': 5.03}, 'nasdaq100': {'status': 'ok', 'changePct': 7.44},
            'vix': {'status': 'ok', 'changePct': -27.0}}
    assert drop_news_contradicted_by_live(news, live, now) == 3
    heads = [entry['headline'] for entry in news['items']]
    assert not any('약세 흐름' in head or 'VIX 급등' in head for head in heads), heads
    assert '나스닥 하락 전환' in heads and '코스피 3.3% 하락' in heads and '금리 상승은 미국 주식 부담 신호' in heads
    # A quiet day, a split S&P/Nasdaq, or a suspect quote never drops news.
    for quiet in ({'sp500': {'status': 'ok', 'changePct': 0.4}, 'nasdaq100': {'status': 'ok', 'changePct': 0.6}},
                  {'sp500': {'status': 'ok', 'changePct': -2.0}, 'nasdaq100': {'status': 'ok', 'changePct': 2.0}},
                  {'sp500': {'status': 'suspect', 'changePct': 5.0}}):
        again = {'items': [item('S&P500·다우 약세 흐름은 미국장 부담을 키울 수 있음', '2026-11-23T11:59:00Z')] * 5}
        assert drop_news_contradicted_by_live(again, quiet, now) == 0


def main() -> int:
    check_large_move_corroboration()
    check_news_contradicted_by_live()
    check_consistent_quote_change_basis()
    check_missing_previous_session_bar()
    check_weekend_placeholder_bar()
    check_holiday_placeholder_bar()
    check_same_close_keeps_chart()
    check_daily_close_reference()
    check_session_close_reference()
    check_vix_stress_preservation()
    price, change, change_pct, previous, source = yahoo_chart_change_fields(
        {"regularMarketPrice": 7187.91, "regularMarketPreviousClose": 7475.94},
        [8051.33, 7291.91, 7475.94, 7187.91],
        prefer_daily_series_previous=True,
    )
    assert round(price or 0, 2) == 7187.91
    assert round(previous or 0, 2) == 7475.94
    assert round(change or 0, 2) == -288.03
    assert round(change_pct or 0, 2) == -3.85
    assert source == "meta_previous_close"

    price, change, change_pct, previous, source = yahoo_chart_change_fields(
        {
            "regularMarketPrice": 7187.91,
            "previousClose": 8051.33,
            "chartPreviousClose": 8051.33,
        },
        [8051.33, 7291.91, 7475.94, 7187.91],
        prefer_daily_series_previous=True,
    )
    assert round(price or 0, 2) == 7187.91
    assert round(previous or 0, 2) == 7475.94
    assert round(change or 0, 2) == -288.03
    assert round(change_pct or 0, 2) == -3.85
    assert source == "daily_series_previous_close"

    status, reason = validate_candidate(
        "kospi",
        {"status": "ok", "price": 7200, "changePct": -6.01},
    )
    assert status == "suspect"
    assert reason == "changePct_suspect>6.0"

    status, reason = validate_candidate(
        "vix",
        {"status": "ok", "price": 20.66, "changePct": 13.45},
    )
    assert status == "suspect"
    assert reason == "changePct_suspect>12.0"
    assert {'us10y', 'dxy', 'wti', 'gold'}.issubset(US_ACTIVE_MARKET_STALE_KEYS)
    vix_reliability = signal_reliability('vix', 'public-chart-delayed', status, reason)
    assert vix_reliability['displayBadge'] == '변동 큼 · 확인 전'
    assert vix_reliability['confidencePolicy'] == 'low_large_move_until_corroborated'

    with (
        patch('polarmeter_cache_snapshot.kr_intraday_stale_reason', return_value='kr_intraday_prior_day_data provider=public-chart-delayed'),
        patch('polarmeter_cache_snapshot.active_market_stale_reason', return_value=None),
        patch('polarmeter_cache_snapshot.hard_stale_reason', return_value=None),
    ):
        delayed_kosdaq = choose_signal(
            {'key': 'kosdaq', 'label': 'KOSDAQ'},
            {'public-chart-delayed': [{
                'key': 'kosdaq',
                'symbol': 'KOSDAQ',
                'status': 'ok',
                'price': 791.84,
                'change': -37.59,
                'changePct': -4.53,
                'asOf': '2026-07-16T09:05:40Z',
            }]},
            {'kosdaq': {
                'key': 'kosdaq',
                'value': 790.0,
                'changePct': -4.0,
                'status': 'ok',
                'dataAsOf': '2026-07-16T08:00:00Z',
            }},
        )
    assert delayed_kosdaq['status'] == 'stale'
    assert delayed_kosdaq['valuePolicy'] == 'show'
    assert delayed_kosdaq['value'] == 791.84
    assert delayed_kosdaq['provider'] == 'public-chart-delayed'
    assert delayed_kosdaq['reliability']['confidencePolicy'] == 'low_stale_last_known_good'
    assert delayed_kosdaq['staleSource'] == 'provider_delayed'

    now = datetime.now(timezone.utc)
    old_samsung_at = (now - timedelta(hours=120)).isoformat().replace('+00:00', 'Z')
    recent_samsung_at = (now - timedelta(hours=48)).isoformat().replace('+00:00', 'Z')
    assert MAX_STALE_SIGNAL_AGE_HOURS['kr_samsung'] == 96
    assert hard_stale_reason('kr_samsung', 'data-go-kr-free', {'asOf': old_samsung_at}) is not None
    assert hard_stale_reason('kr_samsung', 'data-go-kr-free', {'asOf': recent_samsung_at}) is None
    assert stale_signal_is_too_old('kr_samsung', {'dataAsOf': old_samsung_at})
    assert not stale_signal_is_too_old('kr_samsung', {'dataAsOf': recent_samsung_at})

    cpi_relief_headline = (
        "Today’s Market Recap: CPI Cooling Ignites AI Tech Stock Rally, "
        "Nvidia, Micron, AMD Rise Together"
    )
    translated = english_market_context_translation(cpi_relief_headline)
    assert translated == "CPI 둔화에 AI·반도체주 동반 상승"
    assert market_burden_tone(cpi_relief_headline, "neutral") == "positive"
    assert market_burden_tone(translated, "neutral") == "positive"

    wti_relief_headline = "국제유가, 중동 긴장에도 숨고르기…WTI 0.8%↓"
    wti_display = cause_aware_display_headline(wti_relief_headline, wti_relief_headline)
    # Keep source evidence separate from the independently checked verdict.
    assert wti_display == wti_relief_headline
    assert market_burden_tone(wti_display, "negative") == "positive"
    normalized_wti, _ = normalize_items([{
        "label": "Smoke QA",
        "items": [{
            "headline": wti_relief_headline,
            "sourceName": "Smoke QA",
            "publishedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "url": "https://example.com/wti-down",
        }],
    }], 1)
    assert normalized_wti[0]["headline"] == wti_display
    assert normalized_wti[0]["originalHeadline"] is None

    ai_oil_burden = "AI stocks slump again, while oil prices keep climbing"
    assert market_burden_tone(ai_oil_burden, "neutral") == "negative"
    assert koreanize_english_headline("SPX: S&P 500 Drops 0.2% as AI Worries Strike Again. But Not for Meta.") == "AI 우려 재부각에 S&P500 0.2% 하락, 메타는 예외"
    assert koreanize_english_headline("S&P 500, Nasdaq Futures Climb While Dow Futures Fall Ahead Of Key Jobs Report") == "고용지표 앞두고 S&P500·나스닥 선물 상승, 다우 선물 하락"
    earnings_calendar = "다음주 S&P500 기업중 80개 실적 발표…알파벳·테슬라·인텔 예정"
    assert cause_aware_display_headline(earnings_calendar, earnings_calendar) == "다음주 S&P500 기업 80개 실적 발표 예정"

    published_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    relevance, reason = classify_relevance("연준·아이들, 한터차트로 증명한 '글로벌 존재감'", "연예뉴스", published_at)
    assert relevance is None
    assert reason == "ENTERTAINMENT_HOMONYM_NOT_MARKET_TEMPERATURE"
    relevance, reason = classify_relevance("삼성전자(005930)", "매일경제 마켓", published_at)
    assert relevance is None
    assert reason == "LOW_INFORMATION_QUOTE_HEADLINE"
    relevance, reason = classify_relevance(
        "The VIX Futures Curve Signal That Could Cut SVOL's Yield in Half",
        "Yahoo Finance RSS",
        published_at,
    )
    assert relevance is None
    assert reason == "PERSONAL_FINANCE_NOT_MARKET_TEMPERATURE"
    relevance, reason = classify_relevance(
        "[고래사냥]'한미반도체·케이뱅크! 내일장 고래 종목은?! - 머니투데이",
        "머니투데이",
        published_at,
    )
    assert relevance is None
    assert reason == "INVESTMENT_ACTION_OR_SINGLE_STOCK_NOISE"
    relevance, reason = classify_relevance("연준 로건, 7월 회의 앞두고 금리 인상 촉구", "연합뉴스", published_at)
    assert relevance is not None
    assert reason == "PASS"
    print("PolarMeter provider change smoke: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
