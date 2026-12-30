#!/usr/bin/env python3
"""Run the PolarMeter free/delayed data cache pipeline.

This is the local precursor to the cache-server scheduled worker. It keeps the
same safety contract as the app path:
- no paid provider enablement
- no client direct provider calls
- provider keys are read only from server/local secrets or env
- generated app fixture is derived from a normalized snapshot
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

from polarmeter_market_calendar import KR_CALENDAR_YEARS, KST_ZONE, kr_market_closed_reason, market_session_context
from polarmeter_last_close_policy import MAX_STALE_SIGNAL_AGE_HOURS, valid_last_close, session_close_reference
from polarmeter_market_source_diagnostics import emit_market_source_diagnostics, emit_market_freshness_failure
from polarmeter_news_rss_probe import safe_public_news_url
from polarmeter_data_history import restore as restore_from_history
from polarmeter_signal_tiers import AUX_SIGNAL_KEYS, PARTIAL_STREAK_LIMIT

WORKSPACE = Path(__file__).resolve().parents[1]
PROJECT = WORKSPACE
TOOLS = WORKSPACE / 'tools'
APP_TOOLS = WORKSPACE / 'tools'
DEFAULT_REPORT = PROJECT / 'testflight/free-provider-probe-report-latest.json'
DEFAULT_NEWS_REPORT = PROJECT / 'testflight/news-rss-probe-latest.json'
DEFAULT_SNAPSHOT = PROJECT / 'testflight/free-cache-snapshot-latest.json'
DEFAULT_FIXTURE = PROJECT / 'testflight/free-cache-experiment.json'
DEFAULT_LAST_KNOWN_GOOD = PROJECT / 'testflight/last-known-good-snapshot.json'
DEFAULT_TEMPERATURE_HISTORY_SEED = PROJECT / 'testflight/temperature-history-seed.json'
DEFAULT_PUBLIC_SNAPSHOT_NAME = 'market-snapshot-latest.json'
DEFAULT_PUBLIC_MANIFEST_NAME = 'market-snapshot-manifest.json'
DEFAULT_PUBLIC_HEALTH_NAME = 'health.json'
DEFAULT_PREVIOUS_PUBLIC_CACHE_URL = os.environ.get(
    'POLARMETER_PREVIOUS_PUBLIC_CACHE_URL',
    'https://polarmeter.polarbearworks.com/market-snapshot-latest.json',
)
TEMPERATURE_HISTORY_RETENTION_DAYS = 7
WEEKDAY_NEWS_TTL_MINUTES = 30
WEEKEND_NEWS_TTL_MINUTES = 60
MARKET_DATA_TTL_MINUTES = 60
NEWS_RECOMMENDED_SCHEDULE = '30min_weekdays_60min_weekends_public_headline_cache'
MARKET_DATA_RECOMMENDED_SCHEDULE = 'market_aware_60min_daily_kr_us_open_close_confirmations'
CRITICAL_MARKET_REFRESHES = [
    {
        'key': 'kr_open_plus_30',
        'market': 'KR',
        'label': '국내장 개장 후 30분 확인',
        'localTime': '09:35 KST',
        'utcCron': '35 0 * * 1-5',
        'reason': '개장 직후 왜곡을 피하고, 첫 체결 흐름이 잡힌 뒤 국내 지수·환율을 확인합니다. GitHub schedule 누락을 줄이기 위해 혼잡한 정각/30분을 살짝 피합니다.',
    },
    {
        'key': 'kr_open_plus_60',
        'market': 'KR',
        'label': '국내장 개장 후 1시간 확인',
        'localTime': '10:05 KST',
        'utcCron': '5 1 * * 1-5',
        'reason': '초반 수급이 진정된 뒤 국내 온도와 원/달러 부담을 다시 확인합니다. GitHub schedule 누락을 줄이기 위해 혼잡한 정각/30분을 살짝 피합니다.',
    },
    {
        'key': 'kr_close_plus_15',
        'market': 'KR',
        'label': '국내장 마감 직후 확인',
        'localTime': '15:50 KST',
        'utcCron': '50 6 * * 1-5',
        'reason': '마감 직후 국내 지수 방향과 환율 부담을 장중값이 아닌 마감 근처 기준으로 갱신합니다.',
    },
    {
        'key': 'kr_close_plus_60',
        'market': 'KR',
        'label': '국내장 마감 확정 확인',
        'localTime': '16:35 KST',
        'utcCron': '35 7 * * 1-5',
        'reason': '지연 제공처의 종가 반영 시간을 감안해 국내 종가 기준 스냅샷을 다시 만듭니다.',
    },
    {
        'key': 'us_open_plus_5_dst',
        'market': 'US',
        'label': '미장 개장 직후 확인',
        'localTime': '09:30 ET + 5m (US daylight)',
        'utcCron': '35 13 * * 1-5',
        'reason': '미국 서머타임 정규장 시작 직후 SPY·QQQ·IWM·VIX 기준시각 stale window를 줄이기 위한 강제 확인입니다.',
    },
    {
        'key': 'us_open_plus_30',
        'market': 'US',
        'label': '미장 개장 후 30분 확인',
        'localTime': '09:30 ET + 35m',
        'utcCron': '5 14,15 * * 1-5',
        'reason': '미국 정규장 초반 지수·VIX·금리 방향을 확인합니다. DST와 표준시간을 모두 커버하고, GitHub schedule 누락을 줄이기 위해 혼잡한 정각/30분을 살짝 피합니다.',
    },
    {
        'key': 'us_open_plus_60',
        'market': 'US',
        'label': '미장 개장 후 1시간 확인',
        'localTime': '09:30 ET + 65m',
        'utcCron': '35 14,15 * * 1-5',
        'reason': '초반 변동이 지나간 뒤 미국 온도와 한국장 연결 신호를 다시 계산합니다.',
    },
    {
        'key': 'us_close_plus_15',
        'market': 'US',
        'label': '미장 마감 직후 확인',
        'localTime': '16:00 ET + 20m',
        'utcCron': '20 20,21 * * 1-5',
        'reason': '미국 마감 방향과 VIX 반응을 가장 먼저 반영합니다. DST와 표준시간을 모두 커버합니다.',
    },
    {
        'key': 'us_close_plus_60',
        'market': 'US',
        'label': '미장 마감 확정 확인',
        'localTime': '16:00 ET + 65m',
        'utcCron': '5 21,22 * * 1-5',
        'reason': '지연 시세와 마감 데이터 반영을 감안해 미국 종가 기준 스냅샷을 다시 만듭니다.',
    },
]
BETA_MONTHLY_COST_LIMIT_USD = 50
BETA_MONTHLY_COST_WARNING_USD = 20

sys.path.insert(0, str(TOOLS))
from polarmeter_score_core import KST, build_scores, detect_session, snapshot_from_points  # noqa: E402
from polarmeter_v3_inputs import apply_v3_layers, cross_check_kr_previous_close  # noqa: E402

COST_GUARDRAILS = {
    'estimatedMonthlyCost': {
        'currency': 'USD',
        'smallBeta': '0-20',
        'initialLaunch1kTo10kMau': '0-50',
        'notes': 'Operational estimate only; paid market data, news APIs, AI summaries, OTA usage, and FX can change actual cost.',
    },
    'budgetLimit': {
        'currency': 'USD',
        'monthlyLimit': BETA_MONTHLY_COST_LIMIT_USD,
        'warningLimit': BETA_MONTHLY_COST_WARNING_USD,
        'status': 'configured_beta_hard_cap',
        'warningAction': 'review provider usage and OTA update frequency',
        'hardLimitAction': 'activate kill-switch before adding paid/restricted providers',
    },
    'budgetCapConfigured': True,
    'commercialUseChecked': False,
    'killSwitchActive': False,
    'killSwitchStatus': {
        'newsTranslationSummaryGeneration': 'ready_no_paid_ai',
        'rapidMoveBriefingGeneration': 'ready',
        'paidProviderCalls': 'disabled_by_default',
        'pushNotifications': 'not_enabled',
    },
    'killSwitchEnv': {
        'all': 'POLARMETER_KILL_SWITCH_ALL',
        'newsTranslationSummaryGeneration': 'POLARMETER_DISABLE_NEWS_TRANSLATION_SUMMARY',
        'rapidMoveBriefingGeneration': 'POLARMETER_DISABLE_RAPID_MOVE_BRIEFING',
        'paidProviderCalls': 'POLARMETER_DISABLE_PAID_PROVIDERS',
        'pushNotifications': 'POLARMETER_DISABLE_PUSH_NOTIFICATIONS',
    },
}


def run(cmd: list[str], *, stdout_path: Path | None = None) -> subprocess.CompletedProcess[str]:
    try:
        if stdout_path:
            stdout_path.parent.mkdir(parents=True, exist_ok=True)
            with stdout_path.open('w', encoding='utf-8') as out:
                return subprocess.run(cmd, cwd=WORKSPACE, text=True, stdout=out, stderr=subprocess.PIPE, check=True)
        return subprocess.run(cmd, cwd=WORKSPACE, text=True, capture_output=True, check=True)
    except subprocess.CalledProcessError as error:
        # Never print arbitrary child output: provider URLs/credentials may be
        # present. Emit only the exception class and explicitly safe reason IDs.
        stderr = str(error.stderr or '')
        classes = re.findall(r'^([A-Za-z]+(?:Error|Exception)):', stderr, re.MULTILINE)
        reason = 'child_process_failed'
        if 'official FOMC statement target range was not found' in stderr:
            reason = 'official_fomc_target_range_unrecognized'
        elif 'official FOMC statement target range is invalid' in stderr:
            reason = 'official_fomc_target_range_invalid'
        elif 'BLS API request failed:' in stderr:
            reason = 'official_bls_request_failed'
        elif re.search(r'BLS series \S+ is missing period \d{4}-\d{2}', stderr):
            reason = 'official_bls_period_missing'
        elif 'macro release label has no reference month:' in stderr:
            reason = 'official_macro_reference_month_missing'
        elif 'macro release label has invalid reference month:' in stderr:
            reason = 'official_macro_reference_month_invalid'
        # Fixed function/stage vocabulary only: never log the exception message,
        # response body, provider URL, local path or arbitrary traceback names.
        safe_stages = {
            'normalized_as_of': 'provider_timestamp',
            'normalize_signal': 'provider_signal',
            'validate_candidate': 'provider_validation',
            'build_macro_events': 'official_macro_rollover',
            '_reference_period': 'official_macro_reference_period',
            '_bls_series_points': 'official_bls_response',
            '_required_bls_value': 'official_bls_period',
            'parse_bls_cpi_release': 'official_cpi_result',
            'parse_bls_employment_release': 'official_employment_result',
            'parse_fomc_statement': 'official_fomc_result',
        }
        frames = re.findall(r'^\s*File "[^"\n]+", line \d+, in (\w+)\s*$', stderr, re.MULTILINE)
        stage = next((safe_stages[name] for name in reversed(frames) if name in safe_stages), 'unknown')
        step = Path(cmd[1]).name if len(cmd) > 1 else 'unknown'
        safe_steps = {'polarmeter_free_provider_probe.py', 'polarmeter_news_rss_probe.py',
                      'polarmeter_cache_snapshot.py', 'polarmeter_data_freshness_audit.py',
                      'polarmeter_free_cache_fixture.py'}
        safe_errors = {'ValueError', 'RuntimeError', 'TypeError', 'OverflowError', 'JSONDecodeError',
                       'HTTPError', 'URLError', 'TimeoutError', 'ConnectionError'}
        if step == 'polarmeter_data_freshness_audit.py':
            reason, stage = 'market_freshness_audit_failed', 'market_freshness'
        print(json.dumps({'workerFailure': reason, 'failureStage': stage,
                          'step': step if step in safe_steps else 'unknown', 'exitCode': error.returncode,
                          'errorType': classes[-1] if classes and classes[-1] in safe_errors else 'unknown'}), file=sys.stderr)
        raise


def apply_partial_signal_streaks(snapshot: dict[str, Any], previous_public_snapshot: dict[str, Any]) -> list[str]:
    """Record auxiliary signals that have a value but no change, counting consecutive publishes.

    The freshness audit tolerates such a signal (it is published without a change) until the streak
    reaches its limit. A previous snapshot that could not be read restarts the count at 1.
    """
    signals = snapshot.get('signals') if isinstance(snapshot.get('signals'), dict) else {}
    previous = ((previous_public_snapshot or {}).get('dataQuality') or {}).get('partialSignals') or {}
    partial: dict[str, Any] = {}
    for key in sorted(AUX_SIGNAL_KEYS):
        signal = signals.get(key)
        if not isinstance(signal, dict):
            continue
        has_value = isinstance(signal.get('value'), (int, float)) and not isinstance(signal.get('value'), bool)
        has_change = isinstance(signal.get('changePct'), (int, float)) and not isinstance(signal.get('changePct'), bool)
        if not has_value or has_change:
            continue
        before = previous.get(key) if isinstance(previous.get(key), dict) else {}
        streak = before.get('streak') if isinstance(before.get('streak'), int) and not isinstance(before.get('streak'), bool) else 0
        partial[key] = {'streak': min(streak + 1, 99), 'missing': ['changePct'], 'limit': PARTIAL_STREAK_LIMIT}
    quality = snapshot.setdefault('dataQuality', {})
    if partial:
        quality['partialSignals'] = partial
    else:
        quality.pop('partialSignals', None)
    for key, item in partial.items():
        print(f"::warning::{key} published without changePct (partial {item['streak']}/{PARTIAL_STREAK_LIMIT})", file=sys.stderr)
    return sorted(partial)


def news_index_reference(previous_public_snapshot: dict[str, Any]) -> str:
    """'kospi=5018.9,kosdaq=1102.3' from the previous public snapshot, or '' (no number check)."""
    signals = (previous_public_snapshot or {}).get('signals') or {}
    parts = []
    for key in ('kospi', 'kosdaq'):
        signal = signals.get(key) or {}
        value, pct = signal.get('value'), signal.get('changePct')
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            parts.append(f'{key}={float(value):.2f}')
        if isinstance(pct, (int, float)) and not isinstance(pct, bool):
            parts.append(f'{key}_pct={float(pct):.2f}')
    return ','.join(parts)


NEWS_FILTER_REASON_KEYS = ('SUSPICIOUS_HEADLINE', 'STALE_OVER_24H', 'DUPLICATE', 'DUPLICATE_DISPLAY_HEADLINE',
                           'NEAR_DUPLICATE_HEADLINE', 'UNTRANSLATED_ENGLISH_HEADLINE', 'TRANSLATION_CONTRADICTS_SOURCE',
                           'TONE_EXPLANATION_CONFLICT', 'MARKET_IMPACT_LOW', 'CAPPED_REFILL')


def news_quality_summary(snapshot: dict[str, Any], news_report_path: Path) -> dict[str, Any]:
    """Public news diagnostics (plan S5): card count, tone mix, sources, direct-RSS count, main filter reasons."""
    items = [item for item in ((snapshot.get('news') or {}).get('items') or []) if isinstance(item, dict)]
    tones = {tone: sum(1 for item in items if item.get('impactTone') == tone) for tone in ('positive', 'neutral', 'negative')}
    summary: dict[str, Any] = {
        'cards': len(items), 'tones': tones,
        'sources': len({item.get('sourceName') for item in items}),
        'critical': sum(1 for item in items if item.get('critical')),
        'directRss': sum(1 for item in items if not str(item.get('sourceId') or '').startswith('rss:google-news')),
    }
    try:
        report = json.loads(news_report_path.read_text(encoding='utf-8'))
    except Exception:
        return summary
    reasons = report.get('filteredReasons') if isinstance(report.get('filteredReasons'), dict) else {}
    summary['filtered'] = {key: int(reasons[key]) for key in NEWS_FILTER_REASON_KEYS if isinstance(reasons.get(key), int)}
    summary['feeds'] = {'ok': sum(1 for feed in report.get('feedResults') or [] if feed.get('status') == 'ok'),
                        'total': len(report.get('feedResults') or [])}
    return summary


def run_freshness_audit(snapshot_path: Path, report_path: Path) -> None:
    """Fail the worker before fixture/public publishing when selected data is stale."""
    try:
        run([
            sys.executable,
            str(APP_TOOLS / 'polarmeter_data_freshness_audit.py'),
            str(snapshot_path),
            str(report_path),
            '--json',
        ])
    except subprocess.CalledProcessError as error:
        # Per-source fixed-vocabulary diagnostics were emitted before this
        # check. Raw audit output can contain provider strings or credentials.
        emit_market_freshness_failure(error.stdout)
        raise RuntimeError('data freshness audit failed; see marketSourceDiagnostics') from None


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding='utf-8'))


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False) as tmp:
        json.dump(payload, tmp, ensure_ascii=False, indent=2)
        tmp.write('\n')
        tmp_path = Path(tmp.name)
    tmp_path.replace(path)


def recommended_news_ttl_minutes(now: datetime | None = None) -> int:
    current = now or datetime.now(timezone.utc)
    return WEEKEND_NEWS_TTL_MINUTES if current.weekday() >= 5 else WEEKDAY_NEWS_TTL_MINUTES


def recommended_market_ttl_minutes(now: datetime | None = None) -> int:
    return MARKET_DATA_TTL_MINUTES


def iso_add_minutes(value: Any, minutes: int) -> str | None:
    if not value:
        return None
    text = str(value)
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return (parsed.astimezone(timezone.utc) + timedelta(minutes=minutes)).isoformat().replace('+00:00', 'Z')


def public_refresh_policy() -> dict[str, Any]:
    return {
        'version': 'market-aware-cache-refresh-v1',
        'marketDataRecommendedSchedule': MARKET_DATA_RECOMMENDED_SCHEDULE,
        'newsRecommendedSchedule': NEWS_RECOMMENDED_SCHEDULE,
        'baseCadence': {
            'weekdays': '60분',
            'weekends': '60분',
        },
        'criticalMarketRefreshes': CRITICAL_MARKET_REFRESHES,
        'notes': [
            '정기 60분 주기에 더해 국내장/미장 개장 후와 마감 후 확인 스냅샷을 중요 갱신점으로 둡니다.',
            '무료/지연 제공처가 아직 새 값을 주지 않으면 추정으로 채우지 않고 dataAsOf와 freshness 상태를 표시합니다.',
        ],
    }


def parse_utc_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


# 2026-11-24/25: the first build after the Korean open still had the last session's index (KOSPI +6.32% on a -4.6%
# morning). It set a 60-minute TTL, so the GitHub hourly run skipped as "fresh" and the scheduler Worker waited for
# nextRefreshAt. While a market is open and one of its core indexes is older than this, the next build comes soon.
OPEN_INDEX_LAG_MINUTES = 45
OPEN_INDEX_RETRY_TTL_MINUTES = 10
OPEN_INDEX_KEYS = {'KR': ('kospi', 'kosdaq'), 'US': ('sp500', 'nasdaq100')}


def open_market_index_lagging(snapshot: dict[str, Any], generated_at: datetime) -> bool:
    signals = snapshot.get('signals') or {}
    for market, keys in OPEN_INDEX_KEYS.items():
        session = market_session_context(generated_at, market) or {}
        if session.get('phase') != 'open':
            continue
        for key in keys:
            observed = parse_utc_datetime((signals.get(key) or {}).get('dataAsOf'))
            if observed is None or (generated_at - observed).total_seconds() > OPEN_INDEX_LAG_MINUTES * 60:
                return True
    return False


# 2026-11-27: KOSDAQ ran from +4.08% to +5.68% in the 44 minutes after a build, and the 60-minute TTL kept the old
# number up (market watch alert). On a day a core index of an open market has moved this much, build every 15 minutes.
OPEN_BIG_MOVE_PCT = 2.0
OPEN_BIG_MOVE_TTL_MINUTES = 15


def big_move_pct(value: Any) -> float | None:
    # Codex #78: Twelve Data / FMP can pass changePct through as a numeric string ("2.31"); validate_candidate accepts it.
    if isinstance(value, bool):
        return None
    try:
        pct = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return pct if math.isfinite(pct) else None


def open_market_big_move(snapshot: dict[str, Any], generated_at: datetime) -> bool:
    signals = snapshot.get('signals') or {}
    for market, keys in OPEN_INDEX_KEYS.items():
        session = market_session_context(generated_at, market) or {}
        if session.get('phase') != 'open':
            continue
        for key in keys:
            pct = big_move_pct((signals.get(key) or {}).get('changePct'))
            if pct is not None and abs(pct) >= OPEN_BIG_MOVE_PCT:
                return True
    return False


def public_market_ttl_minutes(snapshot: dict[str, Any]) -> int:
    generated_at = parse_utc_datetime(snapshot.get('generatedAt'))
    if generated_at is not None:
        ttl = recommended_market_ttl_minutes(generated_at)
        if open_market_index_lagging(snapshot, generated_at):
            return min(ttl, OPEN_INDEX_RETRY_TTL_MINUTES)
        if open_market_big_move(snapshot, generated_at):
            return min(ttl, OPEN_BIG_MOVE_TTL_MINUTES)
        return ttl
    return int(snapshot.get('defaultTtlMinutes') or recommended_market_ttl_minutes())


def kst_date_key(value: Any) -> str | None:
    parsed = parse_utc_datetime(value)
    if not parsed:
        return None
    return parsed.astimezone(KST).date().isoformat()


def snapshot_score_point(signal: dict[str, Any] | None, key: str | None = None, *, as_of: datetime | None = None) -> dict[str, Any]:
    signal = signal or {}
    status = signal.get('status') or 'unavailable'
    scoreable = status in {'ok', 'stale', 'suspect'}
    # A valid Samsung last close remains in the calculation at low confidence,
    # however old. Age still controls stale disclosure, never quote validity.
    if (key or signal.get('key')) == 'kr_samsung':
        scoreable = scoreable and valid_last_close(signal, as_of)
    elif status in {'stale', 'suspect'}:
        signal_key = key or signal.get('key')
        max_age = MAX_STALE_SIGNAL_AGE_HOURS.get(signal_key)
        if max_age is not None:
            observed = parse_utc_datetime(signal.get('dataAsOf'))
            current = as_of or datetime.now(timezone.utc)
            age = (current - observed).total_seconds() / 3600 if observed else None
            if age is None or age < 0:
                scoreable = False
            elif age > max_age and session_close_reference(signal_key, signal, current) is None:
                scoreable = False
    return {
        'status': status,
        'close': signal.get('value') if scoreable else None,
        'pct': signal.get('changePct') if scoreable else None,
        'reason': signal.get('sourceId'),
        'date': signal.get('dataAsOf') or signal.get('fetchedAt'),
        'freshness': signal.get('freshnessStatus') or '',
    }


def _history_close_on(signal: dict[str, Any] | None, day: str) -> tuple[float | None, float | None]:
    """Close on a session date and the close before it, from the daily history."""
    points = ((signal or {}).get('history') or {}).get('points') or []
    closes: list[tuple[str, float]] = []
    for point in points:
        if not isinstance(point, dict):
            continue
        value = point.get('value')
        stamp = str(point.get('timestamp') or '')[:10]
        if isinstance(value, (int, float)) and math.isfinite(value) and stamp:
            closes.append((stamp, float(value)))
    closes.sort()
    for index, (stamp, value) in enumerate(closes):
        if stamp == day:
            return value, (closes[index - 1][1] if index > 0 else None)
    return None, None


def kr_industry_session_overrides(
    signals: dict[str, Any],
    items: dict[str, dict[str, Any]],
    generated_at: datetime | None,
) -> dict[str, float | None]:
    """Keep the KR industry input on one session.

    After the KR close the US session that opens later the same evening is
    tomorrow's information for Korea, so US semis use the session completed
    before it. A Samsung daily close older than the completed KR session is a
    different session and leaves the KR industry input (it stays disclosed).
    """
    if generated_at is None:
        return {}
    overrides: dict[str, float | None] = {}
    kr = market_session_context(generated_at, 'KR') or {}
    us = market_session_context(generated_at, 'US') or {}
    if us.get('phase') == 'open' and us.get('completedSessionDate'):
        for label, key in (('SOXX', 'soxx'), ('SMH', 'smh')):
            if items.get(label, {}).get('pct') is None:
                continue
            close, prior = _history_close_on(signals.get(key), us['completedSessionDate'])
            overrides[label] = ((close / prior - 1) * 100) if close and prior else None
    completed_kr = kr.get('completedSessionDate')
    samsung = signals.get('kr_samsung') or {}
    observed = re.sub(r'[^0-9]', '', str(samsung.get('dataAsOf') or ''))[:8]
    if completed_kr and observed and observed < completed_kr.replace('-', ''):
        overrides['삼성전자'] = None
    return overrides


def temperature_scores_from_snapshot(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    signals = snapshot.get('signals') or {}
    if not isinstance(signals, dict) or not signals:
        return None
    generated_at = parse_utc_datetime(snapshot.get('generatedAt'))
    names = {'S&P500': 'sp500', 'Nasdaq100': 'nasdaq100', 'Russell 2000': 'iwm',
             'VIX': 'vix', '미국 10년물': 'us10y', 'DXY': 'dxy', 'USD/KRW': 'usd_krw',
             'KOSPI': 'kospi', 'KOSDAQ': 'kosdaq', '삼성전자': 'kr_samsung',
             'SK하이닉스': 'kr_hynix', 'SOXX': 'soxx', 'SMH': 'smh'}
    items = {name: snapshot_score_point(signals.get(key), key, as_of=generated_at) for name, key in names.items()}
    session_type = detect_session(snapshot, now=generated_at.astimezone(KST) if generated_at else None)
    scores = build_scores(
        snapshot_from_points(items, session_type=session_type),
        session_type='normal',
        kr_industry_overrides=kr_industry_session_overrides(signals, items, generated_at),
    )
    if isinstance(scores.get('market_context'), dict):
        # Observation session is separate from the stable calculation profile.
        # Do not silently change historical temperatures at market-open boundaries.
        scores['market_context']['market_session_type'] = session_type
        scores['market_context']['calculation_profile'] = 'normal'
    return scores


def public_temperature_score_core(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    """Publish the same score calculation that the history ledger records."""
    scores = temperature_scores_from_snapshot(snapshot)
    if not scores:
        return None
    context = scores.get('market_context') or {}
    markets = {}
    for name in ('us', 'kr'):
        temperature = scores.get(f'{name}_temperature') or {}
        value = temperature.get('score')
        if not isinstance(value, (int, float)) or not 0 <= value <= 100:
            return None
        markets[name] = {
            key: temperature[key] for key in ('score', 'rawScore', 'label', 'components', 'weights') if key in temperature
        }
    return {
        'schemaVersion': 'polarmeter-score-core-v1',
        'formulaVersion': 'score_core_v2_normal_freshness',
        'inputPolicyVersion': 'last-close-session-v1',
        'generatedAt': snapshot.get('generatedAt'),
        'calculationProfile': 'normal',
        'marketSession': context.get('market_session_type'),
        **markets,
    }


def temperature_history_entry(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    generated_at = snapshot.get('generatedAt')
    date_kst = kst_date_key(generated_at)
    scores = temperature_scores_from_snapshot(snapshot)
    if not date_kst or not scores:
        return None
    us = scores.get('us_temperature') or {}
    kr = scores.get('kr_temperature') or {}
    us_score = us.get('score')
    kr_score = kr.get('score')
    if not isinstance(us_score, (int, float)) or not isinstance(kr_score, (int, float)):
        return None
    parsed = parse_utc_datetime(generated_at)
    phases = {market: ((market_session_context(parsed, market.upper()) or {}).get('phase') if parsed else None)
              for market in ('us', 'kr')}
    return {
        'dateKst': date_kst,
        'asOf': generated_at,
        'sessionType': (scores.get('market_context') or {}).get('market_session_type'),
        'usScore': int(round(us_score)),
        'krScore': int(round(kr_score)),
        'usLabel': us.get('label'),
        'krLabel': kr.get('label'),
        # A market's daily value is recorded only outside its trading hours,
        # so a day keeps the last settled session instead of opening minutes.
        'usSettled': phases['us'] != 'open',
        'krSettled': phases['kr'] != 'open',
        'usAsOf': generated_at,
        'krAsOf': generated_at,
        'source': 'score_core_v2_normal_freshness',
        'inputPolicyVersion': 'last-close-session-v1',
    }


def merge_settled_history_entry(
    entry: dict[str, Any],
    same_date: dict[str, Any] | None,
    prior: dict[str, Any] | None,
) -> dict[str, Any]:
    """Keep an open market's last settled value; settled markets take the new value."""
    merged = dict(entry)
    for market in ('us', 'kr'):
        if entry.get(f'{market}Settled', True):
            continue
        # Judge a carried value by when it was recorded, not by its flag:
        # entries written before this rule (or carried from them) have no
        # trustworthy flag and may hold opening-minutes quotes.
        carried = next(
            (item for item in (same_date, prior)
             if isinstance(item, dict) and isinstance(item.get(f'{market}Score'), (int, float))
             and recorded_outside_session(item.get(f'{market}AsOf') or item.get('asOf'), market)),
            None,
        )
        if carried is None:
            continue
        for field in ('Score', 'Label', 'AsOf'):
            merged[f'{market}{field}'] = carried.get(f'{market}{field}', carried.get('asOf') if field == 'AsOf' else None)
        merged[f'{market}Settled'] = True
    return merged


def recorded_outside_session(value: Any, market: str) -> bool:
    parsed = parse_utc_datetime(value)
    if parsed is None:
        return False
    context = market_session_context(parsed, market.upper())
    return context is None or context.get('phase') != 'open'


def load_previous_public_snapshot(path: Path | None, public_dir: Path | None, snapshot_name: str, previous_url: str | None) -> dict[str, Any]:
    candidates: list[Path] = []
    if path:
        candidates.append(path)
    for candidate in candidates:
        if not candidate.exists():
            continue
        try:
            payload = json.loads(candidate.read_text(encoding='utf-8'))
        except Exception:
            continue
        if isinstance(payload, dict) and payload.get('generatedAt'):
            return payload
    if previous_url:
        try:
            # Cloudflare refuses the default Python-urllib name with 403, so every read of our site names itself.
            with urlopen(Request(previous_url, headers={'User-Agent': 'polarmeter-publisher'}), timeout=4) as response:
                if getattr(response, 'status', 200) >= 400:
                    raise RuntimeError(f'previous public snapshot HTTP {getattr(response, "status", 0)}')
                payload = json.loads(response.read().decode('utf-8'))
                return payload if isinstance(payload, dict) else {}
        except Exception:
            pass
    if public_dir:
        candidate = public_dir / snapshot_name
        if candidate.exists():
            try:
                payload = json.loads(candidate.read_text(encoding='utf-8'))
            except Exception:
                return {}
            if isinstance(payload, dict) and payload.get('generatedAt'):
                return payload
    return {}


def load_temperature_history_seed(path: Path | None) -> dict[str, Any]:
    if not path or not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def apply_temperature_history(
    snapshot: dict[str, Any],
    previous_public_snapshot: dict[str, Any] | None = None,
    seed_history: dict[str, Any] | None = None,
) -> dict[str, Any]:
    current = temperature_history_entry(snapshot)
    if not current:
        snapshot['temperatureHistory'] = {
            'version': 'temperature-history-v1',
            'basis': 'kst_calendar_day_latest_settled_market_session',
            'anchorTimeKst': '00:00',
            'retentionDays': TEMPERATURE_HISTORY_RETENTION_DAYS,
            'updatedAt': snapshot.get('generatedAt'),
            'items': [],
            'dailyDelta': {'status': 'pending', 'reason': 'current_temperature_score_unavailable'},
        }
        return snapshot

    previous_public_snapshot = previous_public_snapshot or {}
    previous_history = previous_public_snapshot.get('temperatureHistory') or {}
    seed_items = (seed_history or {}).get('items')
    if not isinstance(seed_items, list):
        seed_items = []
    existing_items = previous_history.get('items') if isinstance(previous_history, dict) else []
    if not isinstance(existing_items, list):
        existing_items = []
    items_by_date: dict[str, dict[str, Any]] = {}
    for item in [*seed_items, *existing_items]:
        if isinstance(item, dict) and isinstance(item.get('dateKst'), str):
            items_by_date[item['dateKst']] = item
    def upsert(entry: dict[str, Any]) -> dict[str, Any]:
        date_key = entry['dateKst']
        prior_dates = [key for key in items_by_date if key < date_key]
        merged = merge_settled_history_entry(
            entry,
            items_by_date.get(date_key),
            items_by_date[max(prior_dates)] if prior_dates else None,
        )
        items_by_date[date_key] = merged
        return merged

    previous_entry = temperature_history_entry(previous_public_snapshot)
    if previous_entry:
        upsert(previous_entry)
    live = current
    current = upsert(current)
    items = list(items_by_date.values())
    items = sorted(items, key=lambda item: str(item.get('dateKst')))[-TEMPERATURE_HISTORY_RETENTION_DAYS:]
    try:
        previous_date_kst = (datetime.fromisoformat(current['dateKst']).date() - timedelta(days=1)).isoformat()
    except ValueError:
        previous_date_kst = None
    exact_comparison = next((item for item in items if item.get('dateKst') == previous_date_kst), None)
    prior_items = [item for item in items if str(item.get('dateKst')) < current['dateKst']]
    comparison = exact_comparison or (prior_items[-1] if prior_items else None)
    comparison_basis = 'previous_kst_date' if exact_comparison else 'previous_successful_kst_date'

    def delta_for(market: str) -> dict[str, Any] | None:
        if not comparison:
            return None
        current_key = f'{market}Score'
        # The delta compares the live temperature with the previous settled day.
        current_score = live.get(current_key)
        previous_score = comparison.get(current_key)
        if not isinstance(current_score, (int, float)) or not isinstance(previous_score, (int, float)):
            return None
        return {
            'currentScore': int(round(current_score)),
            'previousScore': int(round(previous_score)),
            'delta': int(round(current_score - previous_score)),
            'basis': comparison_basis,
            'comparisonDateKst': comparison.get('dateKst'),
            'comparisonAsOf': comparison.get('asOf'),
        }

    us_delta = delta_for('us')
    kr_delta = delta_for('kr')
    snapshot['temperatureHistory'] = {
        'version': 'temperature-history-v1',
        'basis': 'kst_calendar_day_latest_settled_market_session',
        'anchorTimeKst': '00:00',
        'retentionDays': TEMPERATURE_HISTORY_RETENTION_DAYS,
        'updatedAt': snapshot.get('generatedAt'),
        'currentDateKst': current['dateKst'],
        'comparisonDateKst': comparison.get('dateKst') if comparison else None,
        'items': items,
        'dailyDelta': {
            'status': 'ready' if us_delta and kr_delta else 'pending',
            'reason': None if us_delta and kr_delta else 'previous_kst_date_snapshot_missing',
            'us': us_delta,
            'kr': kr_delta,
        },
    }
    return snapshot


def assert_temperature_history_contract(snapshot: dict[str, Any]) -> None:
    history = snapshot.get('temperatureHistory') or {}
    if history.get('version') != 'temperature-history-v1':
        raise AssertionError('snapshot must include temperatureHistory v1')
    if history.get('retentionDays') != TEMPERATURE_HISTORY_RETENTION_DAYS:
        raise AssertionError('temperatureHistory retention must be 7 KST dates')
    if len(history.get('items') or []) > TEMPERATURE_HISTORY_RETENTION_DAYS:
        raise AssertionError('temperatureHistory must retain at most 7 KST dates')
    status = (history.get('dailyDelta') or {}).get('status')
    if status != 'ready':
        raise AssertionError(f'temperatureHistory dailyDelta must be ready before publish: {status}')


def assert_contract(report: dict[str, Any], snapshot: dict[str, Any], fixture: dict[str, Any]) -> None:
    if report.get('paidProviderEnabled') is not False:
        raise AssertionError('provider report must keep paidProviderEnabled=false')
    if report.get('clientDirectProviderCalls') is not False:
        raise AssertionError('provider report must keep clientDirectProviderCalls=false')
    if snapshot.get('paidProviderEnabled') is not False:
        raise AssertionError('snapshot must keep paidProviderEnabled=false')
    if snapshot.get('clientDirectProviderCalls') is not False:
        raise AssertionError('snapshot must keep clientDirectProviderCalls=false')
    if snapshot.get('status') not in {'ok', 'partial', 'needs_keys'}:
        raise AssertionError(f"unexpected snapshot status: {snapshot.get('status')}")
    quality = snapshot.get('dataQuality') or {}
    if quality.get('policy') != 'core_signal_fallback_chain_v1':
        raise AssertionError('snapshot must include core signal fallback dataQuality policy')
    if not isinstance(quality.get('coreCoverageRatio'), (int, float)):
        raise AssertionError('snapshot dataQuality must include coreCoverageRatio')

    required = {'sp500', 'nasdaq100', 'vix', 'usd_krw', 'wti', 'soxx', 'smh', 'kospi', 'kosdaq'}
    missing = required - set(snapshot.get('signals', {}).keys())
    if missing:
        raise AssertionError(f'missing required snapshot signals: {sorted(missing)}')
    assert_temperature_history_contract(snapshot)

    for screen_key, screen in fixture.items():
        if not isinstance(screen, dict):
            continue
        if screen_key == 'archive':
            if screen.get('source') != 'runtime':
                raise AssertionError('archive source must be runtime for local-only records')
            if screen.get('badge') != '복기 준비 중':
                raise AssertionError('archive badge must keep local-record collecting state')
        else:
            if screen.get('source') != 'cached':
                raise AssertionError(f'{screen_key} source must be cached')
            if screen.get('badge') != 'delayed':
                raise AssertionError(f'{screen_key} badge must be delayed')
        policy = screen.get('_cachePolicy') or {}
        if policy.get('paidProviderEnabled') is not False:
            raise AssertionError(f'{screen_key} paid provider policy must be false')
        if policy.get('clientDirectProviderCalls') is not False:
            raise AssertionError(f'{screen_key} client direct provider calls must be false')
        refs = list((screen.get('_meta') or {}).get('sourceRefs') or []) + list((screen.get('sources') or {}).keys())
        bad_refs = [ref for ref in refs if isinstance(ref, str) and ref.startswith(('yahoo:', 'naver:'))]
        if bad_refs:
            raise AssertionError(f'{screen_key} has unlicensed refs in free-cache mode: {bad_refs[:3]}')

    news = snapshot.get('news') or {}
    if news.get('paidProviderEnabled') is not False or news.get('clientDirectProviderCalls') is not False:
        raise AssertionError('cached news must keep paid/client-direct policies false')
    if news.get('bodyScrapingEnabled') is not False or news.get('imageScrapingEnabled') is not False:
        raise AssertionError('cached news must not include body/image scraping')
    for item in news.get('items') or []:
        if item.get('body') or item.get('imageUrl'):
            raise AssertionError('cached news item must not contain article body or imageUrl')
        if item.get('displayHeadline') and re_has_english_only(item.get('displayHeadline')):
            raise AssertionError('cached news displayHeadline must be Korean-first for user-facing cards')
        if not item.get('categoryLabel') or not item.get('whyImportant') or item.get('scoreAnchor') != 'market_temperature_context':
            raise AssertionError('cached news item must explain category/market-temperature evidence anchor')
        if not item.get('relatedFactors'):
            raise AssertionError('cached news item must expose related score factors')


def re_has_english_only(value: Any) -> bool:
    text = str(value or '')
    return bool(text.strip()) and not any('\uac00' <= ch <= '\ud7a3' for ch in text) and any(('a' <= ch.lower() <= 'z') for ch in text)


def env_enabled(name: str) -> bool:
    value = os.environ.get(name, '').strip().lower()
    return value in {'1', 'true', 'yes', 'on'}


def public_cost_guardrails() -> dict[str, Any]:
    guardrails = json.loads(json.dumps(COST_GUARDRAILS))
    env = guardrails['killSwitchEnv']
    all_off = env_enabled(env['all'])
    switch_map = {
        'newsTranslationSummaryGeneration': env['newsTranslationSummaryGeneration'],
        'rapidMoveBriefingGeneration': env['rapidMoveBriefingGeneration'],
        'paidProviderCalls': env['paidProviderCalls'],
        'pushNotifications': env['pushNotifications'],
    }
    active_switches = []
    for key, env_name in switch_map.items():
        if all_off or env_enabled(env_name):
            guardrails['killSwitchStatus'][key] = 'off_by_kill_switch'
            active_switches.append(key)
    guardrails['killSwitchActive'] = bool(active_switches)
    guardrails['activeKillSwitches'] = active_switches
    return guardrails


def budget_cap_configured() -> bool:
    return bool(public_cost_guardrails().get('budgetCapConfigured'))


def commercial_use_checked() -> bool:
    return bool(public_cost_guardrails().get('commercialUseChecked'))


def data_serving_mode(snapshot: dict[str, Any]) -> str:
    if snapshot.get('status') not in {'ok', 'partial'}:
        return 'fallback'
    display_mode = (snapshot.get('dataQuality') or {}).get('displayMode')
    if display_mode == 'normal':
        return 'normal'
    if display_mode in {'limited', 'collecting'}:
        return 'limited'
    return 'limited'


def public_manifest(snapshot: dict[str, Any], snapshot_name: str) -> dict[str, Any]:
    signals = snapshot.get('signals', {})
    ok_signals = sorted(k for k, v in signals.items() if isinstance(v, dict) and v.get('status') == 'ok')
    blocked_signals = sorted(k for k, v in signals.items() if isinstance(v, dict) and v.get('status') not in {'ok', None})
    news = snapshot.get('news') or {}
    provider_metrics = snapshot.get('providerMetrics') or {}
    cost_guardrails = public_cost_guardrails()
    data_quality = sanitize_public_data_quality(snapshot.get('dataQuality') or {})
    refresh_policy = public_refresh_policy()
    market_ttl_minutes = public_market_ttl_minutes(snapshot)
    market_next_refresh_at = iso_add_minutes(snapshot.get('generatedAt'), int(market_ttl_minutes))
    return {
        'mode': snapshot.get('mode') or 'free_cache_experiment',
        'generatedAt': snapshot.get('generatedAt'),
        'snapshotPath': snapshot_name,
        'snapshotStatus': snapshot.get('status'),
        'paidProviderEnabled': False,
        'clientDirectProviderCalls': False,
        'cacheControl': 'public, max-age=300, stale-while-revalidate=1800',
        'okSignals': ok_signals,
        'okNewsCount': len(news.get('items') or []),
        'newsStatus': news.get('status') or 'unavailable',
        'newsTtlMinutes': news.get('ttlMinutes') or recommended_news_ttl_minutes(),
        'newsNextRefreshAt': news.get('nextRefreshAt'),
        'newsRecommendedSchedule': news.get('recommendedSchedule') or NEWS_RECOMMENDED_SCHEDULE,
        'marketDataTtlMinutes': market_ttl_minutes,
        'marketDataNextRefreshAt': market_next_refresh_at,
        'nextRefreshAt': market_next_refresh_at,
        'marketDataRecommendedSchedule': MARKET_DATA_RECOMMENDED_SCHEDULE,
        'criticalMarketRefreshes': CRITICAL_MARKET_REFRESHES,
        'refreshPolicy': refresh_policy,
        'dataQuality': data_quality,
        'dataServingMode': data_serving_mode(snapshot),
        'temperatureHistoryStatus': ((snapshot.get('temperatureHistory') or {}).get('dailyDelta') or {}).get('status') or 'pending',
        'temperatureHistoryCurrentDateKst': (snapshot.get('temperatureHistory') or {}).get('currentDateKst'),
        'temperatureHistoryComparisonDateKst': (snapshot.get('temperatureHistory') or {}).get('comparisonDateKst'),
        'morningForecastStatus': (snapshot.get('morningForecast') or {}).get('status') or 'unavailable',
        'lastSuccessfulSnapshotAt': snapshot.get('generatedAt') if snapshot.get('status') in {'ok', 'partial'} else None,
        'providerCallCount': provider_metrics.get('providerCallCount', 0),
        'providerFailureCount': provider_metrics.get('providerFailureCount', 0),
        'providerStatusByName': sanitize_public_provider_status_by_name(provider_metrics.get('providerStatusByName') or {}),
        'estimatedMonthlyCost': cost_guardrails['estimatedMonthlyCost'],
        'budgetLimit': cost_guardrails['budgetLimit'],
        'budgetCapConfigured': cost_guardrails['budgetCapConfigured'],
        'commercialUseChecked': cost_guardrails['commercialUseChecked'],
        'killSwitchActive': cost_guardrails['killSwitchActive'],
        'killSwitchStatus': cost_guardrails['killSwitchStatus'],
        'costGuardrails': cost_guardrails,
        'blockedOrUnavailableSignals': blocked_signals,
        'notes': [
            'Public artifact contains normalized delayed/free data only.',
            'Provider API keys and raw provider URLs must never be published.',
        ],
    }


OLD_APP_MIN_NEWS_ITEMS = 3
OFFICIAL_RELEASE_PROVIDER = 'official-release'


def pad_official_news_for_old_apps(snapshot: dict[str, Any], previous: dict[str, Any] | None) -> int:
    """2.0.6 이하 앱은 뉴스 3건 미만이면 공개 캐시 전체를 버린다. 이번 수집이 모자라면 지난 공개판의 공식 발표로 채운다."""
    news = snapshot.get('news')
    if not isinstance(news, dict) or not isinstance(news.get('items'), list):
        return 0
    items = news['items']
    if len(items) >= OLD_APP_MIN_NEWS_ITEMS or not isinstance(previous, dict):
        return 0
    old = ((previous.get('news') or {}).get('items') or []) if isinstance(previous.get('news'), dict) else []
    taken = {item.get('url') for item in items if isinstance(item, dict)}
    candidates = [item for item in old if isinstance(item, dict) and item.get('provider') == OFFICIAL_RELEASE_PROVIDER
                  and item.get('headline') and str(item.get('url') or '').startswith('https://') and item.get('url') not in taken]
    added = 0
    for item in sorted(candidates, key=lambda c: str(c.get('publishedAt') or ''), reverse=True):
        if len(items) >= OLD_APP_MIN_NEWS_ITEMS:
            break
        items.append(dict(item))
        taken.add(item.get('url'))
        added += 1
    return added


def public_health(manifest: dict[str, Any]) -> dict[str, Any]:
    quality = manifest.get('dataQuality') or {}
    core_coverage = quality.get('coreCoverageRatio')
    has_servable_core_coverage = isinstance(core_coverage, (int, float)) and core_coverage >= 0.6
    has_renderable_mode = quality.get('displayMode') != 'collecting'
    # 2.0.7: 뉴스는 공식 발표라 0건일 수 있다. 뉴스 개수로 health를 실패시키지 않는다(시장 숫자·예보·푸시 발행 유지).
    return {
        'ok': manifest.get('snapshotStatus') in {'ok', 'partial'} and has_servable_core_coverage and has_renderable_mode,
        'generatedAt': manifest.get('generatedAt'),
        'snapshotStatus': manifest.get('snapshotStatus'),
        'okSignalCount': len(manifest.get('okSignals') or []),
        'okNewsCount': manifest.get('okNewsCount') or 0,
        'newsStatus': manifest.get('newsStatus') or 'unavailable',
        'dataQuality': manifest.get('dataQuality') or {},
        'dataServingMode': manifest.get('dataServingMode') or 'limited',
        'temperatureHistoryStatus': manifest.get('temperatureHistoryStatus') or 'pending',
        'temperatureHistoryCurrentDateKst': manifest.get('temperatureHistoryCurrentDateKst'),
        'temperatureHistoryComparisonDateKst': manifest.get('temperatureHistoryComparisonDateKst'),
        'lastSuccessfulSnapshotAt': manifest.get('lastSuccessfulSnapshotAt'),
        'marketDataTtlMinutes': manifest.get('marketDataTtlMinutes'),
        'marketDataNextRefreshAt': manifest.get('marketDataNextRefreshAt'),
        'nextRefreshAt': manifest.get('nextRefreshAt'),
        'providerCallCount': manifest.get('providerCallCount') or 0,
        'providerFailureCount': manifest.get('providerFailureCount') or 0,
        'providerStatusByName': sanitize_public_provider_status_by_name(manifest.get('providerStatusByName') or {}),
        'estimatedMonthlyCost': manifest.get('estimatedMonthlyCost') or {},
        'budgetLimit': manifest.get('budgetLimit') or {},
        'budgetCapConfigured': manifest.get('budgetCapConfigured') is True,
        'commercialUseChecked': manifest.get('commercialUseChecked') is True,
        'killSwitchActive': manifest.get('killSwitchActive') is True,
        'killSwitchStatus': manifest.get('killSwitchStatus') or {},
        'marketDataRecommendedSchedule': manifest.get('marketDataRecommendedSchedule'),
        'criticalMarketRefreshes': manifest.get('criticalMarketRefreshes') or [],
        'refreshPolicy': manifest.get('refreshPolicy') or {},
        'paidProviderEnabled': False,
        'clientDirectProviderCalls': False,
    }


def daily_close_reference(signal: dict[str, Any], as_of: datetime | None = None) -> dict[str, Any] | None:
    """Display-only disclosure; never change quote time, quality or scoring.

    FSC daily prices open after 13:00 on the following business day. The next
    newer observation therefore needs two business-day steps from basDt.
    Exact windows use only the years covered by our local KR calendar.
    """
    if signal.get('key') != 'kr_samsung' or signal.get('provider') != 'data-go-kr-free':
        return None
    if signal.get('status') not in {'ok', 'stale', 'suspect'} or signal.get('valuePolicy') != 'show':
        return None
    current = (as_of or datetime.now(timezone.utc)).astimezone(KST_ZONE)
    raw_date = signal.get('dataAsOf')
    observed = None
    if isinstance(raw_date, str):
        for pattern, fmt in ((r'\d{8}', '%Y%m%d'), (r'\d{4}-\d{2}-\d{2}', '%Y-%m-%d')):
            if re.fullmatch(pattern, raw_date):
                try:
                    observed = datetime.strptime(raw_date, fmt).date()
                except ValueError:
                    pass
                break
    if observed is not None and observed > current.date():
        observed = None
    out = {
        'kind': 'delayed_daily_close',
        'label': '종가 참고자료 · 실시간 아님',
        'calculationLabel': '마지막 확인 종가로 계산' if valid_last_close(signal, current) else '값·기준일 확인 전 계산 미반영',
        'observedDate': observed.isoformat() if observed else None,
        'observedDateLabel': f'기준일 {observed.isoformat()}' if observed else '기준일 확인 필요',
        'expectedUpdateAt': None,
        'updateLabel': '다음 갱신 시각 확인 필요',
        'scheduleStatus': 'calendar_unavailable' if observed else 'date_unavailable',
    }
    if observed is not None and observed.year in KR_CALENDAR_YEARS and current.year in KR_CALENDAR_YEARS:
        candidate = observed
        for _ in range(2):
            candidate += timedelta(days=1)
            while candidate.year in KR_CALENDAR_YEARS and kr_market_closed_reason(
                datetime(candidate.year, candidate.month, candidate.day, 13, tzinfo=KST_ZONE)
            ):
                candidate += timedelta(days=1)
        if candidate.year in KR_CALENDAR_YEARS:
            expected = datetime(candidate.year, candidate.month, candidate.day, 13, tzinfo=KST_ZONE)
            out['expectedUpdateAt'] = expected.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')
            out['scheduleStatus'] = 'awaiting_window' if current < expected else 'check_provider_update'
            prefix = '새 자료 확인' if current >= expected else '다음 갱신'
            out['updateLabel'] = f'{prefix} {candidate.month}/{candidate.day} 오후 1시 이후 예상'
    return out


def sanitize_public_signal(signal: dict[str, Any], *, as_of: datetime | None = None) -> dict[str, Any]:
    """Return the app-facing subset of a normalized signal.

    Public cache artifacts must be enough for the app to render source/freshness
    state, but must not expose worker internals such as fallback chains, missing
    secret names, raw provider diagnostics, or probe errors.
    """
    allowed = {
        'key', 'label', 'value', 'change', 'changePct', 'previousClose', 'changeBasis', 'status', 'freshnessStatus',
        'provider', 'sourceId', 'fetchedAt', 'dataAsOf', 'ttlMinutes', 'valuePolicy',
        'licenseNote', 'coreSignal', 'qualityStatus', 'dataAgeHours', 'freshnessRank',
        'reliability', 'lastSuccessfulAt',
        'staleSource',
        # B3.24P display-only market-series-v1 (timestamp/value points only; no raw provider payloads)
        'history',
    }
    out = {key: value for key, value in signal.items() if key in allowed}
    if 'history' in out:
        sanitized_history = sanitize_public_history(out.get('history'))
        if sanitized_history is None:
            out.pop('history', None)
        else:
            out['history'] = sanitized_history
    public_reason = public_signal_reason(signal)
    if public_reason:
        out.update(public_reason)
    max_age = MAX_STALE_SIGNAL_AGE_HOURS.get(signal.get('key'))
    if max_age is not None:
        out['maxStaleAgeHours'] = max_age
    session = session_close_reference(signal.get('key'), signal, as_of)
    if session:
        out['sessionCloseReference'] = session
        if signal.get('status') == 'suspect':
            out['publicReasonLabel'] = f'{out["publicReasonLabel"]} · {session["label"]}'
        else:
            out.update(publicReasonCode='last_completed_session_reference', publicReasonLabel=session['label'])
    reference = daily_close_reference(signal, as_of)
    if reference:
        # Generate this allowlisted object ourselves; never pass provider copy
        # or untrusted nested metadata through to the public cache.
        out['dailyCloseReference'] = reference
        copy = ' · '.join(reference[name] for name in ('label', 'calculationLabel', 'observedDateLabel', 'updateLabel'))
        if signal.get('status') == 'suspect':
            out['publicReasonLabel'] = f'{out["publicReasonLabel"]} · {copy}'
        else:
            out['publicReasonCode'] = 'daily_close_reference'
            out['publicReasonLabel'] = copy
    return out


def _parse_public_history_timestamp_ms(value: Any) -> int | None:
    """Require a real UTC-parseable timestamp (not merely a non-empty string)."""
    if value in (None, ''):
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if value != value or value in (float('inf'), float('-inf')) or value <= 0:
            return None
        ts = int(value)
        ms = ts if ts >= 1_000_000_000_000 else ts * 1000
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
            ms = ts if ts >= 1_000_000_000_000 else ts * 1000
        else:
            try:
                normalized = raw.replace('Z', '+00:00') if raw.endswith('Z') else raw
                dt = datetime.fromisoformat(normalized)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                ms = int(dt.timestamp() * 1000)
            except (TypeError, ValueError, OSError, OverflowError):
                return None
    if ms <= 0:
        return None
    try:
        datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None
    return ms


def _public_history_iso_utc(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def sanitize_public_history(history: Any) -> dict[str, Any] | None:
    """Expose display-only series; parseable UTC timestamps only; sort/dedupe at public edge.

    B3.24P2 public safety filter:
    - timestamps must parse as real UTC instants (not mere non-empty strings)
    - valid stamps normalized to YYYY-MM-DDTHH:MM:SSZ
    - ascending sort + duplicate timestamps keep last value
    - dataAsOf only when parseable ISO UTC; else null
    - empty/non-string sourceId → unavailable empty points
    - explicit unavailable always empties points
    - interval fixed to 1d
    """
    if not isinstance(history, dict):
        return None
    status = history.get('status')
    if status not in {'ok', 'partial', 'unavailable'}:
        status = 'unavailable'
    source_id = history.get('sourceId')
    # Empty or non-string sourceId cannot be published as a usable series.
    if not isinstance(source_id, str) or not source_id.strip():
        return {
            'version': 'market-series-v1',
            'status': 'unavailable',
            'interval': '1d',
            'sourceId': source_id if isinstance(source_id, str) else None,
            'dataAsOf': None,
            'points': [],
            'reason': history.get('reason') or 'missing_source_id',
        }
    source_id = source_id.strip()

    points_out: list[dict[str, Any]] = []
    # Explicit unavailable always empties points even if arrays look valid.
    if status != 'unavailable':
        seen: dict[str, float] = {}
        order: list[tuple[int, str]] = []
        for point in history.get('points') or []:
            if not isinstance(point, dict):
                continue
            stamp = point.get('timestamp')
            value = point.get('value')
            ms = _parse_public_history_timestamp_ms(stamp)
            if ms is None:
                continue
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                continue
            if numeric != numeric or numeric in (float('inf'), float('-inf')) or numeric <= 0:
                continue
            iso = _public_history_iso_utc(ms)
            if iso not in seen:
                order.append((ms, iso))
            seen[iso] = numeric  # duplicate timestamps keep last
        order.sort(key=lambda item: item[0])
        used: set[str] = set()
        for _ms, iso in order:
            if iso in used:
                continue
            used.add(iso)
            points_out.append({'timestamp': iso, 'value': seen[iso]})

    if status == 'unavailable':
        points_out = []
    elif len(points_out) >= 2:
        status = 'ok' if status == 'ok' else status
    elif len(points_out) == 1:
        status = 'partial'
    else:
        status = 'unavailable'

    data_as_of = history.get('dataAsOf')
    as_ms = _parse_public_history_timestamp_ms(data_as_of)
    data_as_of_out = _public_history_iso_utc(as_ms) if as_ms is not None else None

    return {
        'version': 'market-series-v1',
        'status': status,
        'interval': '1d',
        'sourceId': source_id,
        'dataAsOf': data_as_of_out,
        'points': points_out,
        'reason': history.get('reason') if status != 'ok' else None,
    }


def public_signal_reason(signal: dict[str, Any]) -> dict[str, str] | None:
    """Map internal quality diagnostics to safe public reason copy.

    Public JSON intentionally omits qualityReason/fallbackChain because those can
    leak worker internals. The app and ops checks still need to explain why a
    showable value is low-confidence, so expose a small stable reason vocabulary.
    """
    status = str(signal.get('status') or '')
    reason = str(signal.get('qualityReason') or '')
    reliability = signal.get('reliability') if isinstance(signal.get('reliability'), dict) else {}
    reliability_text = ' '.join(str(reliability.get(key) or '') for key in ('sourceClass', 'displayBadge', 'confidencePolicy'))

    if status == 'suspect':
        if 'changePct_suspect' in reason or 'large_move' in reliability_text:
            return {
                'publicReasonCode': 'large_move_review',
                'publicReasonLabel': '변동폭이 커서 확인 전',
            }
        if 'price_' in reason or 'out_of_range' in reason:
            return {
                'publicReasonCode': 'range_review',
                'publicReasonLabel': '값 범위 확인 전',
            }
        return {
            'publicReasonCode': 'low_confidence_review',
            'publicReasonLabel': '확인 전 낮은 신뢰도',
        }
    if status == 'stale':
        return {
            'publicReasonCode': 'delayed_or_last_successful',
            'publicReasonLabel': '지연 또는 마지막 성공값',
        }
    if status in {'invalid', 'unavailable'}:
        return {
            'publicReasonCode': 'unavailable_or_hidden',
            'publicReasonLabel': '표시 가능한 값 없음',
        }
    return None


def sanitize_public_news(news: dict[str, Any]) -> dict[str, Any]:
    allowed_news = {
        'status', 'generatedAt', 'ttlMinutes', 'nextRefreshAt', 'recommendedSchedule',
        'sourcePolicy', 'bodyScrapingEnabled', 'imageScrapingEnabled',
        'paidProviderEnabled', 'clientDirectProviderCalls', 'items',
    }
    allowed_item = {
        'headline', 'displayHeadline', 'originalHeadline', 'sourceName', 'publishedAt',
        'language', 'translationNote',
        'url', 'impactTarget', 'impactTone', 'category', 'categoryLabel', 'tags',
        'relatedFactors', 'whyImportant', 'scoreAnchor', 'qualityScore', 'priorityTier',
        'critical', 'criticalReason', 'marketImpactScore', 'issueClusterKey',
        'sourceId', 'region', 'provider', 'licenseNote',
        'relatedReports', 'relatedReportCount', 'issueGrouping',
    }
    out = {key: value for key, value in news.items() if key in allowed_news and key != 'items'}
    out['paidProviderEnabled'] = False
    out['clientDirectProviderCalls'] = False
    out['bodyScrapingEnabled'] = False
    out['imageScrapingEnabled'] = False
    out['items'] = []
    for item in news.get('items') or []:
        if not isinstance(item, dict):
            continue
        public_item = {key: value for key, value in item.items() if key in allowed_item}
        for title_key in ('headline', 'displayHeadline'):
            if public_item.get(title_key):
                public_item[title_key] = sanitize_public_news_title(public_item[title_key])
        related_reports = []
        source_reports = item.get('relatedReports')
        if isinstance(source_reports, list):
            for report in source_reports[:30]:
                if not isinstance(report, dict):
                    continue
                raw_url = report.get('url')
                if not isinstance(raw_url, str):
                    continue
                safe_url = safe_public_news_url(raw_url)
                if not safe_url or len(safe_url) > 2048 or urllib.parse.urlparse(safe_url).fragment or any(
                    re.search(r'(?:api[_-]?key|access[_-]?token|auth(?:orization)?|token|secret|password|passwd|signature|credential|(?:^|[_-])key(?:$|[_-])|(?:^|[_-])sig(?:$|[_-]))', key, re.I)
                    for key, _ in urllib.parse.parse_qsl(urllib.parse.urlparse(safe_url).query, keep_blank_values=True)
                ):
                    continue
                raw_headline = report.get('headline')
                if not isinstance(raw_headline, str) or not raw_headline.strip() or len(raw_headline) > 600:
                    continue
                if any(ord(char) < 32 or ord(char) == 127 for char in raw_headline):
                    continue
                public_report = {
                    'headline': sanitize_public_news_title(raw_headline),
                    'url': safe_url,
                }
                for field, limit in (('originalHeadline', 600), ('sourceName', 160), ('publishedAt', 80)):
                    value = report.get(field)
                    if isinstance(value, str) and value.strip() and len(value) <= limit and not any(
                        ord(char) < 32 or ord(char) == 127 for char in value
                    ):
                        public_report[field] = sanitize_public_news_title(value) if field == 'originalHeadline' else re.sub(r'\s+', ' ', value).strip()
                related_reports.append(public_report)
        if related_reports:
            public_item['relatedReports'] = related_reports
            public_item['relatedReportCount'] = len(related_reports)
            if item.get('issueGrouping') == 'related_topic_not_confirmed_same_event':
                public_item['issueGrouping'] = 'related_topic_not_confirmed_same_event'
            else:
                public_item.pop('issueGrouping', None)
        else:
            public_item.pop('relatedReports', None)
            public_item.pop('relatedReportCount', None)
            public_item.pop('issueGrouping', None)
        out['items'].append(public_item)
    return out


def sanitize_public_news_title(value: Any) -> str:
    text = re.sub(r'\s+', ' ', str(value or '')).strip()
    text = re.sub(r'인플레이션', '물가', text)
    text = re.sub(r'\s+By\s+[A-Za-z0-9가-힣][A-Za-z0-9가-힣 ._&/+()-]{1,63}\s*$', '', text)
    return re.sub(r'\s*[|｜·・:：;,\-–—]+\s*$', '', text).strip()


def sanitize_public_data_quality(data_quality: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        'policy', 'coreSignals', 'coreGroups', 'coreOkSignals', 'coreCoverageRatio',
        'normalTemperatureAllowed', 'displayMode', 'groupStatus', 'displayBadge', 'partialSignals', 'news',
    }
    return {key: value for key, value in data_quality.items() if key in allowed}


def sanitize_public_macro_events(macro_events: dict[str, Any]) -> dict[str, Any]:
    allowed_release = {'label', 'releasedAt', 'resultLabel', 'detail', 'sourceLabel', 'sourceUrl', 'burdenScore'}
    allowed_next = {'scheduledAt', 'label'}
    result: dict[str, Any] = {}
    for key, event in macro_events.items():
        if not isinstance(event, dict):
            continue
        last_release = event.get('lastRelease') if isinstance(event.get('lastRelease'), dict) else {}
        next_release = event.get('nextRelease') if isinstance(event.get('nextRelease'), dict) else None
        result[str(key)] = {
            'status': event.get('status') or 'unavailable',
            'sourcePolicy': 'official_release_registry_with_expiry_gate',
            'lastRelease': {name: value for name, value in last_release.items() if name in allowed_release} or None,
            'nextRelease': {name: value for name, value in next_release.items() if name in allowed_next} if next_release else None,
        }
    return result


def sanitize_public_provider_status_by_name(status_by_name: dict[str, Any]) -> dict[str, str]:
    safe: dict[str, str] = {}
    for key, value in status_by_name.items():
        status = str(value or 'unavailable')
        if status in {'missing_key', 'missing_secret', 'needs_key'}:
            status = 'unavailable'
        elif status not in {'ok', 'partial', 'unavailable'}:
            status = 'unavailable'
        safe[str(key)] = status
    return safe


def sanitize_public_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    market_ttl_minutes = public_market_ttl_minutes(snapshot)
    as_of = parse_utc_datetime(snapshot.get('generatedAt'))
    return {
        'mode': snapshot.get('mode') or 'free_cache_experiment',
        'generatedAt': snapshot.get('generatedAt'),
        'marketSessions': {market: market_session_context(as_of, market) for market in ('KR', 'US')} if as_of else {},
        'status': snapshot.get('status'),
        'paidProviderEnabled': False,
        'clientDirectProviderCalls': False,
        'costGuardrails': public_cost_guardrails(),
        'refreshPolicy': public_refresh_policy(),
        'defaultTtlMinutes': market_ttl_minutes,
        'nextRefreshAt': iso_add_minutes(snapshot.get('generatedAt'), int(market_ttl_minutes)),
        'dataQuality': sanitize_public_data_quality(snapshot.get('dataQuality') or {}),
        'scoreCore': public_temperature_score_core(snapshot),
        'scoreCoreV3': snapshot.get('scoreCoreV3'),
        'marketThermo': snapshot.get('marketThermo'),
        'investorFlows': snapshot.get('investorFlows'),
        'linkSignals': snapshot.get('linkSignals') or [],
        'morningForecast': snapshot.get('morningForecast'),
        'eveningBrief': snapshot.get('eveningBrief'),
        'weekOutlook': snapshot.get('weekOutlook'),
        'coachBrief': snapshot.get('coachBrief'),
        'moveCause': snapshot.get('moveCause'),
        'pushOutbox': snapshot.get('pushOutbox'),
        'temperatureHistory': snapshot.get('temperatureHistory') or {
            'version': 'temperature-history-v1',
            'basis': 'kst_calendar_day_latest_settled_market_session',
            'anchorTimeKst': '00:00',
            'retentionDays': TEMPERATURE_HISTORY_RETENTION_DAYS,
            'updatedAt': snapshot.get('generatedAt'),
            'items': [],
            'dailyDelta': {'status': 'pending', 'reason': 'temperature_history_unavailable'},
        },
        'signals': {
            key: sanitize_public_signal(value, as_of=parse_utc_datetime(snapshot.get('generatedAt')))
            for key, value in (snapshot.get('signals') or {}).items()
            if isinstance(value, dict)
        },
        'macroEvents': sanitize_public_macro_events(snapshot.get('macroEvents') or {}),
        'news': sanitize_public_news(snapshot.get('news') or {}),
    }


def assert_public_payload_safe(*payloads: dict[str, Any]) -> None:
    raw = '\n'.join(json.dumps(payload, ensure_ascii=False).lower() for payload in payloads)
    # Inspect JSON keys for secret/internal fields. Do not scan ordinary news
    # text for the bare word "secret": valid words such as "Secretary" would
    # otherwise stop the entire cache refresh even though no credential leaked.
    forbidden_key_fragments = {
        'apikey', 'servicekey', 'secret', 'password', 'privatekey',
        'accesstoken', 'refreshtoken',
    }
    forbidden_internal_keys = {
        'feedresults', 'fallbackchain', 'qualityreason',
        'marketimpactcomponents',
    }
    leaked_keys: list[str] = []

    def inspect_keys(value: Any) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                normalized = re.sub(r'[^a-z0-9]', '', str(key).lower())
                if normalized in forbidden_internal_keys or any(fragment in normalized for fragment in forbidden_key_fragments):
                    leaked_keys.append(str(key))
                inspect_keys(child)
        elif isinstance(value, list):
            for child in value:
                inspect_keys(child)

    for payload in payloads:
        inspect_keys(payload)

    forbidden_value_tokens = [
        'apikey=', 'servicekey=', 'service_key=',
        'twelve_data_api_key', 'fmp_api_key', 'data_go_kr_service_key',
        'bok_api_key', 'ecos_api_key', 'missing_key', 'missing_secret',
    ]
    leaked = sorted(set(leaked_keys + [token for token in forbidden_value_tokens if token in raw]))
    if leaked:
        raise AssertionError(f'public snapshot leaked internal token(s): {leaked}')
    for payload in payloads:
        news = payload.get('news') or {}
        for item in news.get('items') or []:
            if item.get('body') or item.get('imageUrl') or item.get('description'):
                raise AssertionError('public news item must not expose body/image/description fields')
            for title_key in ('headline', 'displayHeadline'):
                title = str(item.get(title_key) or '')
                if re.search(r'\s+By\s+[A-Za-z0-9가-힣][A-Za-z0-9가-힣 ._&/+()-]{1,63}\s*$', title):
                    raise AssertionError(f'public news {title_key} must not expose a publisher suffix')
                if '물가이션' in title:
                    raise AssertionError(f'public news {title_key} must not expose a partial inflation replacement')


def publish_public_artifacts(public_dir: Path, snapshot: dict[str, Any], snapshot_name: str) -> dict[str, str]:
    snapshot_path = public_dir / snapshot_name
    manifest_path = public_dir / DEFAULT_PUBLIC_MANIFEST_NAME
    health_path = public_dir / DEFAULT_PUBLIC_HEALTH_NAME
    public_snapshot = sanitize_public_snapshot(snapshot)
    manifest = public_manifest(snapshot, snapshot_name)
    health = public_health(manifest)
    assert_temperature_history_contract(public_snapshot)
    assert_public_payload_safe(public_snapshot, manifest, health)
    atomic_write_json(snapshot_path, public_snapshot)
    atomic_write_json(manifest_path, manifest)
    atomic_write_json(health_path, health)
    return {
        'snapshot': str(snapshot_path),
        'manifest': str(manifest_path),
        'health': str(health_path),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--report', type=Path, default=DEFAULT_REPORT)
    parser.add_argument('--news-report', type=Path, default=DEFAULT_NEWS_REPORT)
    parser.add_argument('--snapshot', type=Path, default=DEFAULT_SNAPSHOT)
    parser.add_argument('--fixture', type=Path, default=DEFAULT_FIXTURE)
    parser.add_argument('--last-known-good', type=Path, default=DEFAULT_LAST_KNOWN_GOOD)
    parser.add_argument('--temperature-history-seed', type=Path, default=DEFAULT_TEMPERATURE_HISTORY_SEED)
    parser.add_argument('--skip-fixture', action='store_true', help='Only update provider report and normalized snapshot')
    parser.add_argument('--public-dir', type=Path, help='Write deployable public JSON artifacts into this directory')
    parser.add_argument('--public-snapshot-name', default=DEFAULT_PUBLIC_SNAPSHOT_NAME)
    parser.add_argument('--previous-public-snapshot', type=Path, help='Optional previous public snapshot JSON for temperature history continuity')
    parser.add_argument('--previous-public-url', default=DEFAULT_PREVIOUS_PUBLIC_CACHE_URL, help='Optional previous deployed public snapshot URL for temperature history continuity')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()

    run([sys.executable, str(TOOLS / 'polarmeter_free_provider_probe.py'), '--json'], stdout_path=args.report)
    # Loaded before the news probe: its KOSPI/KOSDAQ levels bound implausible index numbers in headlines.
    previous_public_snapshot = load_previous_public_snapshot(args.previous_public_snapshot, args.public_dir, args.public_snapshot_name, args.previous_public_url)
    os.environ['POLARMETER_NEWS_INDEX_REFERENCE'] = news_index_reference(previous_public_snapshot)
    news_ttl_minutes = recommended_news_ttl_minutes()
    run([sys.executable, str(TOOLS / 'polarmeter_news_rss_probe.py'), '--output', str(args.news_report), '--ttl-minutes', str(news_ttl_minutes)])
    run([sys.executable, str(TOOLS / 'polarmeter_cache_snapshot.py'), '--probe', str(args.report), '--news-probe', str(args.news_report), '--output', str(args.snapshot), '--last-known-good', str(args.last_known_good)])
    emit_market_source_diagnostics(args.snapshot, args.report)
    history_dir = os.environ.get('POLARMETER_HISTORY_DIR')
    previous_public_snapshot, restored = restore_from_history(previous_public_snapshot, Path(history_dir) if history_dir else None)
    for key in restored:
        print(f'::warning::previous public snapshot had no {key}; restored it from data-history', file=sys.stderr)
    temperature_history_seed = load_temperature_history_seed(args.temperature_history_seed)
    snapshot_for_history = load_json(args.snapshot)
    try:
        # Before history: the ledger and v2 score must use the official KR base.
        corrected = cross_check_kr_previous_close(snapshot_for_history.get('signals') or {}, datetime.now(timezone.utc))
    except Exception:  # pragma: no cover - the cross-check never blocks a publish
        corrected = []
    snapshot_for_history['previousCloseChecks'] = corrected
    apply_temperature_history(snapshot_for_history, previous_public_snapshot, temperature_history_seed)
    apply_v3_layers(snapshot_for_history, previous_public_snapshot)
    apply_partial_signal_streaks(snapshot_for_history, previous_public_snapshot)
    padded = pad_official_news_for_old_apps(snapshot_for_history, previous_public_snapshot)
    if padded:
        print(f'::warning::news below old-app minimum; padded {padded} official release(s) from the previous public snapshot', file=sys.stderr)
    snapshot_for_history.setdefault('dataQuality', {})['news'] = news_quality_summary(snapshot_for_history, args.news_report)
    atomic_write_json(args.snapshot, snapshot_for_history)
    run_freshness_audit(args.snapshot, args.report)
    if not args.skip_fixture:
        run([sys.executable, str(TOOLS / 'polarmeter_free_cache_fixture.py'), '--snapshot', str(args.snapshot), '--output', str(args.fixture)])

    report = load_json(args.report)
    snapshot = load_json(args.snapshot)
    fixture = load_json(args.fixture) if args.fixture.exists() and not args.skip_fixture else {}
    if not args.skip_fixture:
        assert_contract(report, snapshot, fixture)
    public_artifacts = None
    if args.public_dir:
        public_artifacts = publish_public_artifacts(args.public_dir, snapshot, args.public_snapshot_name)

    summary = {
        'ok': True,
        'report': str(args.report),
        'newsReport': str(args.news_report),
        'snapshot': str(args.snapshot),
        'fixture': None if args.skip_fixture else str(args.fixture),
        'reportStatus': report.get('status'),
        'snapshotStatus': snapshot.get('status'),
        'okSignals': sorted(k for k, v in snapshot.get('signals', {}).items() if v.get('status') == 'ok'),
        'coreCoverageRatio': (snapshot.get('dataQuality') or {}).get('coreCoverageRatio'),
        'displayMode': (snapshot.get('dataQuality') or {}).get('displayMode'),
        'temperatureHistoryStatus': ((snapshot.get('temperatureHistory') or {}).get('dailyDelta') or {}).get('status') or 'pending',
        'temperatureHistoryCurrentDateKst': (snapshot.get('temperatureHistory') or {}).get('currentDateKst'),
        'temperatureHistoryComparisonDateKst': (snapshot.get('temperatureHistory') or {}).get('comparisonDateKst'),
        'okNewsCount': len((snapshot.get('news') or {}).get('items') or []),
        'freshnessAudit': 'passed',
        'publicArtifacts': public_artifacts,
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(f"PolarMeter free-cache worker: PASS report={summary['reportStatus']} snapshot={summary['snapshotStatus']} okSignals={len(summary['okSignals'])}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
