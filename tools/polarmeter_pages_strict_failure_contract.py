#!/usr/bin/env python3
"""Regression contract: production cache generation must not hide a failed worker."""
from __future__ import annotations

import io
import json
import subprocess
import sys
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import polarmeter_cache_snapshot as cache
import polarmeter_data_freshness_audit as freshness
import polarmeter_free_cache_worker as worker
import polarmeter_github_pages_prepare as prepare
import polarmeter_github_pages_smoke as pages_smoke
import polarmeter_market_calendar as market_calendar


WORKSPACE = Path(__file__).resolve().parent.parent
WORKFLOW = WORKSPACE / '.github/workflows/polarmeter-cache-pages.yml'


def public_payload(now: datetime, age: timedelta, *, news_count: int = 10) -> dict[str, str]:
    snapshot = {
        'status': 'partial',
        'generatedAt': (now - age).isoformat().replace('+00:00', 'Z'),
        'dataQuality': {'coreCoverageRatio': 0.8, 'displayMode': 'normal'},
        'news': {'items': [{} for _ in range(news_count)]},
        'temperatureHistory': {
            'version': 'temperature-history-v1',
            'retentionDays': 7,
            'items': [],
            'dailyDelta': {'status': 'ready'},
        },
    }
    manifest = {'snapshotStatus': 'partial', 'okNewsCount': news_count}
    return {
        'market-snapshot-latest.json': json.dumps(snapshot),
        'market-snapshot-manifest.json': json.dumps(manifest),
        'health.json': json.dumps({'ok': True}),
    }


def freshness_fixture_snapshot(as_of: datetime, kr_data_as_of: datetime) -> dict[str, object]:
    signals: dict[str, dict[str, object]] = {}
    for key in freshness.CRITICAL_SIGNAL_REQUIRED_FIELDS:
        data_as_of = kr_data_as_of if key in {'kospi', 'kosdaq'} else as_of - timedelta(hours=1)
        signals[key] = {
            'status': 'ok',
            'value': 1,
            'changePct': 0,
            'dataAsOf': data_as_of.isoformat(),
        }
    return {'generatedAt': as_of.isoformat(), 'signals': signals}


def main() -> None:
    holiday_close = datetime(2026, 9, 27, 16, 0, tzinfo=market_calendar.KST_ZONE)
    last_trade = datetime(2026, 9, 23, 15, 30, tzinfo=market_calendar.KST_ZONE)
    holiday_signal = {
        'status': 'ok',
        'dataAsOf': last_trade.isoformat(),
    }
    assert market_calendar.kr_market_closed_reason(datetime(2026, 9, 24, 12, tzinfo=market_calendar.KST_ZONE))
    assert market_calendar.kr_market_closed_reason(datetime(2026, 9, 25, 12, tzinfo=market_calendar.KST_ZONE))
    assert market_calendar.kr_market_closed_reason(datetime(2026, 9, 26, 12, tzinfo=market_calendar.KST_ZONE))
    assert market_calendar.kr_market_closed_reason(datetime(2026, 9, 27, 12, tzinfo=market_calendar.KST_ZONE))
    assert market_calendar.kr_market_closed_reason(datetime(2026, 9, 28, 12, tzinfo=market_calendar.KST_ZONE)) is None
    assert '근로자의날' in market_calendar.kr_market_closed_reason(datetime(2026, 5, 1, 12, tzinfo=market_calendar.KST_ZONE))
    assert '전국동시지방선거' in market_calendar.kr_market_closed_reason(datetime(2026, 6, 3, 12, tzinfo=market_calendar.KST_ZONE))
    # KRX was closed on 2026-07-17 (제헌절; no KOSPI daily close that date).
    assert '제헌절' in market_calendar.kr_market_closed_reason(datetime(2026, 7, 17, 12, tzinfo=market_calendar.KST_ZONE))
    assert market_calendar.kr_market_closed_reason(datetime(2026, 7, 16, 12, tzinfo=market_calendar.KST_ZONE)) is None
    assert '설날' in market_calendar.kr_market_closed_reason(datetime(2027, 2, 9, 12, tzinfo=market_calendar.KST_ZONE))
    assert market_calendar.kr_market_closed_reason(datetime(2027, 2, 10, 12, tzinfo=market_calendar.KST_ZONE)) is None
    assert market_calendar.market_session_context(datetime(2027, 3, 2, 10, tzinfo=market_calendar.KST_ZONE), 'KR')['phase'] == 'open'
    assert freshness.last_completed_kr_trading_date(holiday_close) == last_trade.date()
    for key in ('kospi', 'kosdaq'):
        assert freshness.tolerated_kr_session_gap(key, holiday_signal, holiday_close, 96.0)
        assert freshness.hard_stale_ok_error(key, holiday_signal, holiday_close, 96.0) is None

    preopen = datetime(2026, 9, 28, 7, 0, tzinfo=market_calendar.KST_ZONE)
    assert freshness.last_completed_kr_trading_date(preopen) == last_trade.date()
    for key in ('kospi', 'kosdaq'):
        assert freshness.tolerated_kr_session_gap(key, holiday_signal, preopen, 96.0)
        assert freshness.hard_stale_ok_error(key, holiday_signal, preopen, 96.0) is None
    assert freshness.audit(freshness_fixture_snapshot(preopen, last_trade), {}) == []

    reopening = datetime(2026, 9, 28, 10, 0, tzinfo=market_calendar.KST_ZONE)
    assert market_calendar.is_kr_market_active(reopening)
    for key in ('kospi', 'kosdaq'):
        # The pipeline's session-age check permits the last completed session,
        # but the separate active-market guard prevents old status=ok data.
        assert freshness.tolerated_kr_session_gap(key, holiday_signal, reopening, 96.0)
        assert freshness.hard_stale_ok_error(key, holiday_signal, reopening, 96.0) is None
        assert freshness.active_market_stale_ok_error(key, holiday_signal, reopening)
    assert any('active-market stale data' in error for error in freshness.audit(
        freshness_fixture_snapshot(reopening, last_trade), {},
    ))

    after_close_grace = datetime(2026, 9, 28, 16, 45, tzinfo=market_calendar.KST_ZONE)
    assert freshness.last_completed_kr_trading_date(after_close_grace) == after_close_grace.date()
    for key in ('kospi', 'kosdaq'):
        assert not freshness.tolerated_kr_session_gap(key, holiday_signal, after_close_grace, 96.0)
        assert freshness.hard_stale_ok_error(key, holiday_signal, after_close_grace, 96.0)
        current_day_signal = {
            'status': 'ok',
            'dataAsOf': datetime(2026, 9, 28, 15, 30, tzinfo=market_calendar.KST_ZONE).isoformat(),
        }
        assert freshness.hard_stale_ok_error(key, current_day_signal, after_close_grace, 96.0) is None
    assert freshness.audit(
        freshness_fixture_snapshot(after_close_grace, datetime(2026, 9, 28, 15, 30, tzinfo=market_calendar.KST_ZONE)),
        {},
    ) == []
    assert freshness.audit(freshness_fixture_snapshot(after_close_grace, last_trade), {})

    long_stale_signal = {'status': 'ok', 'dataAsOf': datetime(2026, 9, 22, 15, 30, tzinfo=market_calendar.KST_ZONE).isoformat()}
    for key in ('kospi', 'kosdaq'):
        assert not freshness.tolerated_kr_session_gap(key, long_stale_signal, holiday_close, 96.0)
        assert freshness.hard_stale_ok_error(key, long_stale_signal, holiday_close, 96.0)

    thanksgiving = datetime(2026, 11, 26, 18, 0, tzinfo=market_calendar.NY_ZONE)
    thanksgiving_signal = {
        'status': 'ok',
        'dataAsOf': datetime(2026, 11, 25, 16, 0, tzinfo=market_calendar.NY_ZONE).isoformat(),
    }
    assert market_calendar.us_market_closed_reason(thanksgiving)
    assert freshness.last_completed_us_trading_date(thanksgiving) == datetime(2026, 11, 25).date()
    # Use a 24h test boundary to exercise the existing session-gap allowance;
    # the production SP500 hard limit remains its configured 72 hours.
    assert freshness.tolerated_us_session_gap('sp500', thanksgiving_signal, thanksgiving, 24.0)

    friday_open = datetime(2026, 11, 27, 10, 0, tzinfo=market_calendar.NY_ZONE)
    assert market_calendar.is_us_market_active(friday_open)
    assert freshness.active_market_stale_ok_error('sp500', thanksgiving_signal, friday_open)

    christmas = datetime(2026, 12, 25, 12, 0, tzinfo=market_calendar.NY_ZONE)
    christmas_weekend = datetime(2026, 12, 27, 18, 0, tzinfo=market_calendar.NY_ZONE)
    christmas_signal = {
        'status': 'ok',
        'dataAsOf': datetime(2026, 12, 24, 13, 0, tzinfo=market_calendar.NY_ZONE).isoformat(),
    }
    assert market_calendar.us_market_closed_reason(christmas)
    assert market_calendar.us_market_closed_reason(christmas_weekend)
    assert freshness.last_completed_us_trading_date(christmas_weekend) == datetime(2026, 12, 24).date()
    assert freshness.tolerated_us_session_gap('sp500', christmas_signal, christmas_weekend, 72.0)
    assert freshness.hard_stale_ok_error('sp500', christmas_signal, christmas_weekend, 72.0) is None

    older_us_session = {
        'status': 'ok',
        'dataAsOf': datetime(2026, 12, 23, 16, 0, tzinfo=market_calendar.NY_ZONE).isoformat(),
    }
    assert not freshness.tolerated_us_session_gap('sp500', older_us_session, christmas_weekend, 72.0)
    assert freshness.hard_stale_ok_error('sp500', older_us_session, christmas_weekend, 72.0)

    # Oil: the last trade before Christmas 2026 was Thursday 13:45 New York, the next one Sunday 18:00.
    # The 72-hour limit stopped every publish from Sunday 14:25 New York, while gold (96h) passed.
    oil_limit = freshness.CRITICAL_SIGNAL_MAX_AGE_HOURS['wti']
    assert oil_limit == freshness.CRITICAL_SIGNAL_MAX_AGE_HOURS['gold'] == freshness.cache.MAX_STALE_SIGNAL_AGE_HOURS['wti']
    oil_christmas = {'status': 'ok', 'dataAsOf': '2026-12-24T18:44:59Z'}
    oil_reopen = datetime(2026, 12, 27, 18, 30, tzinfo=market_calendar.NY_ZONE)
    assert freshness.hard_stale_ok_error('wti', oil_christmas, oil_reopen, oil_limit) is None
    oil_new_year = {'status': 'ok', 'dataAsOf': datetime(2026, 12, 31, 17, 0, tzinfo=market_calendar.NY_ZONE).isoformat()}
    assert freshness.hard_stale_ok_error('wti', oil_new_year, datetime(2027, 1, 3, 18, 30, tzinfo=market_calendar.NY_ZONE), oil_limit) is None
    # A price that stays stopped after the reopen is still refused.
    assert freshness.hard_stale_ok_error('wti', oil_christmas, datetime(2026, 12, 28, 14, 0, tzinfo=market_calendar.NY_ZONE), oil_limit)

    # Only an identified US CPI event inherits the US release calendar.
    cpi_preview = 'Nasdaq 100: Tech Stocks Lead Monday’s Pre-Market Bid Ahead of US CPI'
    assert not pages_smoke.is_expired_cpi_preview(
        cpi_preview,
        '2026-08-10T10:18:00Z',
        '2026-08-10T09:18:00Z',
    )
    assert pages_smoke.is_expired_cpi_preview(
        cpi_preview,
        '2026-08-12T12:31:00Z',
        '2026-08-12T12:00:00Z',
    )
    assert not pages_smoke.is_expired_cpi_preview(
        'Nasdaq 100: Tech Stocks Lead Monday’s Pre-Market Bid Ahead of CPI',
        '2026-08-12T12:31:00Z',
        '2026-08-12T12:00:00Z',
    )
    assert not pages_smoke.is_expired_cpi_preview(
        'Nasdaq 100 rises as chip stocks rebound',
        '2026-08-12T12:31:00Z',
        '2026-08-12T12:00:00Z',
    )

    now = datetime(2026, 9, 26, 0, 0, tzinfo=timezone.utc)
    shortfall_failures = [
        {'check': 'snapshot.news.items', 'reason': 'below_minimum'},
        {'check': 'manifest.okNewsCount', 'reason': 'below_minimum'},
    ]
    recent_fallback = public_payload(now, timedelta(hours=1, minutes=59))
    with TemporaryDirectory(prefix='polarmeter-recent-news-fallback-') as tmp:
        output_dir = Path(tmp)
        assert prepare.reuse_recent_public_payload_for_news_shortfall(
            output_dir, recent_fallback, shortfall_failures, now=now,
        )
        restored = json.loads((output_dir / 'market-snapshot-latest.json').read_text())
        assert restored['generatedAt'] == json.loads(recent_fallback['market-snapshot-latest.json'])['generatedAt']
        assert prepare.recent_publishable_public_payload(
            public_payload(now, timedelta(hours=2)), now=now,
        ), 'a snapshot exactly 2 hours old must remain eligible'
        assert not prepare.recent_publishable_public_payload(
            public_payload(now, timedelta(hours=2, seconds=1)), now=now,
        ), 'snapshots older than 2 hours must be rejected'
        with patch.object(prepare, 'MIN_PUBLISHABLE_NEWS_ITEMS', 10):
            assert not prepare.recent_publishable_public_payload(
                public_payload(now, timedelta(minutes=5), news_count=9), now=now,
            ), 'fallback must still satisfy the news minimum when one is set'
        # 12-13: 공식 발표만 남아 뉴스가 0~1건이어도 발행은 계속돼야 한다.
        assert prepare.MIN_PUBLISHABLE_NEWS_ITEMS == 0
        assert prepare.recent_publishable_public_payload(
            public_payload(now, timedelta(minutes=5), news_count=0), now=now,
        ), 'an official-releases-only payload with no news must stay publishable'
        assert not prepare.reuse_recent_public_payload_for_news_shortfall(
            output_dir,
            recent_fallback,
            shortfall_failures + [{'check': 'health.ok', 'reason': 'value_mismatch'}],
            now=now,
        ), 'non-news payload failures must never use the shortfall fallback'

    live_now = datetime.now(timezone.utc)
    live_fallback = public_payload(live_now, timedelta(minutes=30))
    with TemporaryDirectory(prefix='polarmeter-main-news-fallback-') as tmp:
        output = io.StringIO()
        with (
            patch.object(prepare, 'copy_site'),
            patch.object(prepare, 'read_public_files', return_value=live_fallback),
            patch.object(prepare, 'read_remote_public_files', return_value=live_fallback),
            patch.object(prepare, 'seed_last_known_good_from_site', return_value=False),
            patch.object(
                prepare,
                'run_worker_with_publishability_retries',
                return_value=({'freshnessAudit': 'passed'}, shortfall_failures),
            ),
            patch.object(prepare, 'assert_pages_contract'),
            patch.object(sys, 'argv', [
                'polarmeter_github_pages_prepare.py', '--output', tmp, '--json',
                '--news-shortfall-retries', '1', '--news-shortfall-retry-delay-seconds', '0',
            ]),
            redirect_stdout(output),
        ):
            assert prepare.main() == 0
        result = json.loads(output.getvalue())
        assert result['ok'] is True
        assert result['usedExistingPublicSnapshot'] is True
        assert result['newsShortfallFallbackUsed'] is True
        assert result['okNewsCount'] == 10

    now = datetime.now(timezone.utc)
    signal = {
        'key': 'kospi',
        'label': 'KOSPI',
        'providerSymbol': {'yahoo_chart': '^KS11', 'data_go_kr_index': '코스피'},
        'category': 'kr_index',
    }
    providers = {
        'public-chart-delayed': [{
            'key': 'kospi',
            'symbol': '^KS11',
            'status': 'ok',
            'price': 6595.45,
            'changePct': 17.9,
            'asOf': int((now - timedelta(hours=26)).timestamp()),
        }],
        'data-go-kr-index-free': [{
            'key': 'kospi',
            'symbol': '코스피',
            'status': 'ok',
            'price': 5593.56,
            'changePct': -1.23,
            'asOf': int((now - timedelta(hours=60)).timestamp()),
        }],
    }
    # This contract isolates candidate ordering from the separate live-market
    # staleness guards. Without the isolation, the same fixed 26h/60h fixture
    # becomes stale only during Korea market hours and makes CI time-dependent.
    with (
        patch.object(cache, 'kr_intraday_stale_reason', return_value=None),
        patch.object(cache, 'active_market_stale_reason', return_value=None),
        patch.object(cache, 'hard_stale_reason', return_value=None),
    ):
        selected = cache.choose_signal(signal, providers, {})
    assert selected['provider'] == 'public-chart-delayed'
    assert selected['status'] == 'suspect'
    assert selected['valuePolicy'] == 'show'
    assert str((selected.get('reliability') or {}).get('confidencePolicy') or '').startswith('low_')

    audit_failure = subprocess.CalledProcessError(
        1,
        ['polarmeter_data_freshness_audit.py'],
        output='PolarMeter data freshness audit: FAIL\n- kospi: synthetic freshness failure',
        stderr='',
    )
    with patch.object(worker, 'run', side_effect=audit_failure):
        try:
            worker.run_freshness_audit(Path('snapshot.json'), Path('probe.json'))
        except RuntimeError as error:
            assert 'data freshness audit failed; see marketSourceDiagnostics' == str(error)
            assert 'synthetic freshness failure' not in str(error)
        else:
            raise AssertionError('freshness audit failure must remain fatal')

    fallback_files = {
        'market-snapshot-latest.json': '{}',
        'market-snapshot-manifest.json': '{}',
        'health.json': '{}',
    }
    with TemporaryDirectory(prefix='polarmeter-strict-failure-') as tmp:
        with (
            patch.object(prepare, 'copy_site'),
            patch.object(prepare, 'read_public_files', return_value=fallback_files),
            patch.object(prepare, 'read_remote_public_files', return_value=fallback_files),
            patch.object(prepare, 'restore_public_files'),
            patch.object(prepare, 'seed_last_known_good_from_site', return_value=True) as seeded,
            patch.object(prepare, 'run_worker', side_effect=RuntimeError('synthetic worker failure')),
            patch.object(sys, 'argv', ['polarmeter_github_pages_prepare.py', '--output', tmp]),
        ):
            try:
                prepare.main()
            except RuntimeError as error:
                assert 'synthetic worker failure' in str(error)
            else:
                raise AssertionError('production prepare path hid a worker failure behind stale public data')
            seeded.assert_called_once_with(Path(tmp), prepare.LAST_KNOWN_GOOD)

    workflow = WORKFLOW.read_text(encoding='utf-8')
    assert "'6,21,36,51 12,13,14 * * 1-5'" in workflow
    assert "'6,21,36,51 18,19 * * 1-5'" in workflow
    assert 'macro_watch_schedules' in workflow
    assert 'CACHE_SNAPSHOT_URL' in workflow
    assert 'python3 tools/polarmeter_github_pages_prepare.py ' in workflow
    assert '--allow-stale-fallback' not in workflow
    assert '--news-shortfall-retries 1' in workflow
    assert '--news-shortfall-retry-delay-seconds 45' in workflow
    assert '--news-shortfall-fallback-max-age-minutes 120' in workflow
    assert '"$RUNNER_TEMP/polarmeter-site"' in workflow
    assert 'x-access-token:' not in workflow
    assert workflow.count('git push --force-with-lease="refs/heads/gh-pages:$previous" origin "$commit:refs/heads/gh-pages"') == 1
    assert 'git push --force ' not in workflow
    print('PASS — worker failure is fatal and official macro release watch is scheduled')


if __name__ == '__main__':
    main()
