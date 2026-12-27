#!/usr/bin/env python3
"""Regression contract for official PolarMeter macro release rollover."""
from __future__ import annotations

from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from unittest.mock import patch

import polarmeter_cache_snapshot as snapshot
from polarmeter_github_pages_smoke import validate_cpi_rollover


SYNTHETIC_FOMC_HTML = """
<html><body>
<p>The Federal Open Market Committee approved the following statement for release by a 9 – 3 vote:</p>
<p>The Committee decided to maintain the target range for the federal funds rate at
3-1/2 to 3-3/4 percent.</p>
<p>Voting against the monetary policy action were three members, who preferred to
raise the target range for the federal funds rate by 1/4 percentage point at this meeting.</p>
</body></html>
"""

SYNTHETIC_BLS_PAYLOAD = {
    'status': 'REQUEST_SUCCEEDED',
    'message': [],
    'Results': {
        'series': [
            {
                'seriesID': 'CUSR0000SA0',
                'data': [
                    {'year': '2026', 'period': 'M07', 'value': '332.568'},
                    {'year': '2026', 'period': 'M06', 'value': '333.979'},
                ],
            },
            {
                'seriesID': 'CUUR0000SA0',
                'data': [
                    {'year': '2026', 'period': 'M07', 'value': '333.952'},
                    {'year': '2025', 'period': 'M07', 'value': '322.560'},
                ],
            },
            {
                'seriesID': 'CES0000000001',
                'data': [
                    {'year': '2026', 'period': 'M07', 'value': '159041'},
                    {'year': '2026', 'period': 'M06', 'value': '158984'},
                ],
            },
            {
                'seriesID': 'LNS14000000',
                'data': [
                    {'year': '2026', 'period': 'M07', 'value': '4.2'},
                ],
            },
        ],
    },
}


def raising_fetcher(error: BaseException):
    def fetcher(_series, _start, _end):
        raise error

    return fetcher


def assert_raises_value_error(fetcher, message: str) -> None:
    try:
        snapshot.build_macro_events(
            now=datetime(2026, 8, 12, 14, 31, tzinfo=timezone.utc),
            bls_fetcher=fetcher,
        )
    except ValueError:
        return
    raise AssertionError(message)


JULY_2026_BUNDLE = {
    'us_nonfarm_payrolls': {
        'label': '6월 고용',
        'releasedAt': '2026-07-02T12:30:00Z',
        'resultLabel': '일자리 +5.7만명 · 실업률 4.2%',
        'detail': '지난 발표에서는 일자리 증가가 둔화됐고 실업률은 4.2%였습니다. 고용 둔화가 금리 기대를 낮추는지, 경기 걱정을 키우는지 함께 봅니다.',
        'sourceLabel': 'BLS Employment Situation · 2026-07-02',
        'sourceUrl': 'https://www.bls.gov/news.release/empsit.nr0.htm',
    },
    'us_cpi': {
        'label': '6월 CPI',
        'releasedAt': '2026-07-14T12:30:00Z',
        'resultLabel': '물가 전월 대비 -0.4% · 전년 대비 +3.5%',
        'detail': '6월 물가는 에너지 가격 하락 영향으로 전월 대비 0.4% 내렸습니다. 물가 부담은 완화됐지만 전년 대비 3.5%라 금리 부담이 더 낮아지는지 이어서 봅니다.',
        'sourceLabel': 'BLS CPI · 2026-07-14',
        'sourceUrl': 'https://www.bls.gov/news.release/cpi.nr0.htm',
        'burdenScore': 46,
    },
    'fomc_rate': {
        'label': '7월 FOMC',
        'releasedAt': '2026-07-29T18:00:00Z',
        'resultLabel': '기준금리 3.50~3.75% 동결',
        'detail': '미국 중앙은행은 금리를 유지했습니다. 표결은 9대3이었고, 반대 3명은 0.25%포인트 인상을 원해 긴축 압력이 남았습니다.',
        'sourceLabel': 'Federal Reserve FOMC · 2026-07-29',
        'sourceUrl': 'https://www.federalreserve.gov/newsevents/pressreleases/monetary20260729a.htm',
    },
}


def _contract_on_july_bundle() -> None:
    cleaned = snapshot._clean_official_html(
        '<p>Keep this</p><script >discard()</script ><style >.hide{}</style ><p>and that &amp; this</p>'
    )
    assert cleaned == 'Keep this and that & this'

    parsed = snapshot.parse_fomc_statement(
        SYNTHETIC_FOMC_HTML,
        label='9월 FOMC',
        released_at=datetime(2026, 9, 16, 18, 0, tzinfo=timezone.utc),
        source_url='https://www.federalreserve.gov/newsevents/pressreleases/monetary20260916a.htm',
    )
    assert parsed['resultLabel'] == '기준금리 3.50~3.75% 동결'
    assert '9대3' in parsed['detail']
    assert '0.25%포인트 인상' in parsed['detail']

    # Real release grammar: adjustment size is NOT the resulting target range.
    for action, clause, expected in (
        ('raise', 'by 1/4 percentage point to 3-3/4 to 4 percent', '3.75~4.00% 인상'),
        ('lower', 'by 1/2 percentage point to 3-1/4 to 3-1/2 percent', '3.25~3.50% 인하'),
        ('raise', 'to 4 to 4.25 percent', '4.00~4.25% 인상'),
        ('maintain', 'at 0 to 1/4 percent', '0.00~0.25% 동결'),
    ):
        statement = f'<p>The Committee decided to {action} the target range for the federal funds rate {clause}.</p>'
        result = snapshot.parse_fomc_statement(statement, label='Test FOMC', released_at=datetime(2026, 9, 16, 18, tzinfo=timezone.utc), source_url='https://www.federalreserve.gov/')
        assert result['resultLabel'] == f'기준금리 {expected}', result
    for clause in ('by 1/4 percentage point', 'at 4 to 3 percent', 'at 4 to 4 percent'):
        try:
            snapshot.parse_fomc_statement(f'The Committee decided to raise the target range for the federal funds rate {clause}.', label='Invalid', released_at=datetime(2026, 9, 16, 18, tzinfo=timezone.utc), source_url='https://www.federalreserve.gov/')
        except ValueError:
            pass
        else:
            raise AssertionError(f'invalid/partial target accepted: {clause}')

    current = snapshot.build_macro_events(now=datetime(2026, 7, 30, 0, 0, tzinfo=timezone.utc))
    assert current['fomc_rate']['lastRelease']['label'] == '7월 FOMC'
    assert current['fomc_rate']['nextRelease']['label'] == '9월 FOMC'

    with patch.dict(
        snapshot.SCHEDULED_MACRO_EVENTS,
        {'fomc_rate': snapshot.SCHEDULED_MACRO_EVENTS['fomc_rate']},
        clear=True,
    ):
        future = snapshot.build_macro_events(
            now=datetime(2026, 9, 16, 18, 10, tzinfo=timezone.utc),
            fomc_fetcher=lambda _url: SYNTHETIC_FOMC_HTML,
        )
    assert future['fomc_rate']['status'] == 'ok'
    assert future['fomc_rate']['lastRelease']['label'] == '9월 FOMC'
    assert future['fomc_rate']['nextRelease']['label'] == '10월 FOMC'

    cpi = snapshot.parse_bls_cpi_release(
        SYNTHETIC_BLS_PAYLOAD,
        label='7월 CPI',
        released_at=datetime(2026, 8, 12, 12, 30, tzinfo=timezone.utc),
        source_url='https://www.bls.gov/news.release/cpi.nr0.htm',
    )
    assert cpi['resultLabel'] == '물가 전월 대비 -0.4% · 전년 대비 +3.5%'
    assert isinstance(cpi['burdenScore'], int)

    # October 2025 CPI was never published (federal shutdown): October 2026 has no year-ago index.
    # The release still goes out with the month change only; a missing current month stays an error.
    gap_payload = {
        'status': 'REQUEST_SUCCEEDED',
        'message': [],
        'Results': {'series': [
            {'seriesID': 'CUSR0000SA0', 'data': [
                {'year': '2026', 'period': 'M10', 'value': '334.000'},
                {'year': '2026', 'period': 'M09', 'value': '333.000'},
            ]},
            {'seriesID': 'CUUR0000SA0', 'data': [
                {'year': '2026', 'period': 'M10', 'value': '334.500'},
                {'year': '2025', 'period': 'M09', 'value': '324.000'},
                {'year': '2025', 'period': 'M11', 'value': '324.100'},
            ]},
        ]},
    }
    gap = snapshot.parse_bls_cpi_release(
        gap_payload,
        label='10월 CPI',
        released_at=datetime(2026, 11, 10, 13, 30, tzinfo=timezone.utc),
        source_url='https://www.bls.gov/news.release/cpi.nr0.htm',
    )
    assert gap['resultLabel'] == '물가 전월 대비 +0.3%', gap
    assert '전년 대비' in gap['detail'] and '2025년 10월' in gap['detail'] and '발표하지 않아' in gap['detail'], gap
    assert gap['burdenScore'] == 56, gap
    with patch.dict(
        snapshot.SCHEDULED_MACRO_EVENTS,
        {'us_cpi': snapshot.SCHEDULED_MACRO_EVENTS['us_cpi']},
        clear=True,
    ):
        late = snapshot.build_macro_events(
            now=datetime(2026, 11, 10, 16, 0, tzinfo=timezone.utc),
            bls_fetcher=lambda _series, _start, _end: gap_payload,
        )
    assert late['us_cpi']['status'] == 'ok' and late['us_cpi']['lastRelease']['label'] == '10월 CPI', late
    no_current = {'status': 'REQUEST_SUCCEEDED', 'message': [], 'Results': {'series': [
        {**series, 'data': [row for row in series['data'] if not (row['year'] == '2026' and row['period'] == 'M10')]}
        for series in gap_payload['Results']['series']
    ]}}
    try:
        snapshot.parse_bls_cpi_release(no_current, label='10월 CPI',
                                       released_at=datetime(2026, 11, 10, 13, 30, tzinfo=timezone.utc),
                                       source_url='https://www.bls.gov/news.release/cpi.nr0.htm')
    except ValueError as error:
        assert 'missing period 2026-10' in str(error)
    else:
        raise AssertionError('a CPI release without its own month passed')

    # Review on #60: only a month BLS never published may be missing. A gap anywhere else stays an error.
    other_gap = {'status': 'REQUEST_SUCCEEDED', 'message': [], 'Results': {'series': [
        {'seriesID': 'CUSR0000SA0', 'data': [
            {'year': '2026', 'period': 'M09', 'value': '333.000'},
            {'year': '2026', 'period': 'M08', 'value': '332.000'},
        ]},
        {'seriesID': 'CUUR0000SA0', 'data': [
            {'year': '2026', 'period': 'M09', 'value': '334.000'},
        ]},
    ]}}
    try:
        snapshot.parse_bls_cpi_release(other_gap, label='9월 CPI',
                                       released_at=datetime(2026, 10, 14, 12, 30, tzinfo=timezone.utc),
                                       source_url='https://www.bls.gov/news.release/cpi.nr0.htm')
    except ValueError as error:
        assert 'missing period 2025-09' in str(error)
    else:
        raise AssertionError('an unexpected year-ago gap was published without YoY')

    jobs = snapshot.parse_bls_employment_release(
        SYNTHETIC_BLS_PAYLOAD,
        label='7월 고용',
        released_at=datetime(2026, 8, 7, 12, 30, tzinfo=timezone.utc),
        source_url='https://www.bls.gov/news.release/empsit.nr0.htm',
    )
    assert jobs['resultLabel'] == '일자리 +5.7만명 · 실업률 4.2%'

    for key, now, expected_label in [
        ('us_nonfarm_payrolls', datetime(2026, 8, 7, 12, 40, tzinfo=timezone.utc), '7월 고용'),
        ('us_cpi', datetime(2026, 8, 12, 12, 40, tzinfo=timezone.utc), '7월 CPI'),
    ]:
        with patch.dict(
            snapshot.SCHEDULED_MACRO_EVENTS,
            {key: snapshot.SCHEDULED_MACRO_EVENTS[key]},
            clear=True,
        ):
            rolled = snapshot.build_macro_events(
                now=now,
                bls_fetcher=lambda _series, _start, _end: SYNTHETIC_BLS_PAYLOAD,
            )
        assert rolled[key]['status'] == 'ok'
        assert rolled[key]['lastRelease']['label'] == expected_label

    with patch.dict(
        snapshot.SCHEDULED_MACRO_EVENTS,
        {'us_cpi': snapshot.SCHEDULED_MACRO_EVENTS['us_cpi']},
        clear=True,
    ):
        awaiting = snapshot.build_macro_events(
            now=datetime(2026, 8, 12, 12, 40, tzinfo=timezone.utc),
            bls_fetcher=lambda _series, _start, _end: {
                'status': 'REQUEST_SUCCEEDED',
                'message': [],
                'Results': {'series': []},
            },
        )
        assert awaiting['us_cpi']['status'] == 'awaiting_official'
        assert_raises_value_error(
            lambda _series, _start, _end: {
                'status': 'REQUEST_SUCCEEDED',
                'message': [],
                'Results': {'series': []},
            },
            'missing official CPI result remained silently successful after two hours',
        )
        assert_raises_value_error(
            raising_fetcher(ValueError('invalid official BLS response')),
            'invalid official BLS response remained silently successful after two hours',
        )

        for transient_error in [
            HTTPError(snapshot.BLS_API_URL, 429, 'Too Many Requests', None, None),
            HTTPError(snapshot.BLS_API_URL, 503, 'Service Unavailable', None, None),
            URLError('planned maintenance'),
            TimeoutError('official BLS request timed out'),
        ]:
            delayed = snapshot.build_macro_events(
                now=datetime(2026, 8, 12, 14, 31, tzinfo=timezone.utc),
                bls_fetcher=raising_fetcher(transient_error),
            )
            assert delayed['us_cpi']['status'] == 'awaiting_official'
            assert delayed['us_cpi']['lastRelease']['label'] == '6월 CPI'
            assert delayed['us_cpi']['nextRelease']['label'] == '7월 CPI'
            validate_cpi_rollover({
                'generatedAt': '2026-08-12T14:31:00Z',
                'macroEvents': delayed,
            })

        # 12-04: BLS blanks a series minutes before its next release. Inside that window an old unresolved release
        # waits; outside it the same blank still stops the publish (checked above).
        empty = lambda _series, _start, _end: {'status': 'REQUEST_SUCCEEDED', 'message': [], 'Results': {'series': []}}
        window = snapshot.build_macro_events(now=datetime(2026, 9, 11, 12, 15, tzinfo=timezone.utc), bls_fetcher=empty)
        assert window['us_cpi']['status'] == 'awaiting_official', window['us_cpi']
        try:
            snapshot.build_macro_events(now=datetime(2026, 9, 11, 11, 30, tzinfo=timezone.utc), bls_fetcher=empty)
        except ValueError:
            pass
        else:
            raise AssertionError('an empty BLS series outside the release window remained silently successful')

        try:
            snapshot.build_macro_events(
                now=datetime(2026, 8, 12, 14, 31, tzinfo=timezone.utc),
                bls_fetcher=raising_fetcher(
                    HTTPError(snapshot.BLS_API_URL, 404, 'Not Found', None, None),
                ),
            )
        except HTTPError as error:
            assert error.code == 404
        else:
            raise AssertionError('HTTP 404 remained silently successful after two hours')

    # 12-10: 15 minutes before the CPI release the jobs series also lost its month. Any BLS release window
    # (not only the series' own) keeps the jobs event waiting instead of stopping the publish.
    with patch.dict(
        snapshot.SCHEDULED_MACRO_EVENTS,
        {key: snapshot.SCHEDULED_MACRO_EVENTS[key] for key in ('us_cpi', 'us_nonfarm_payrolls')},
        clear=True,
    ):
        empty = lambda _series, _start, _end: {'status': 'REQUEST_SUCCEEDED', 'message': [], 'Results': {'series': []}}
        cpi_window = snapshot.build_macro_events(now=datetime(2026, 12, 10, 13, 15, tzinfo=timezone.utc), bls_fetcher=empty)
        assert cpi_window['us_nonfarm_payrolls']['status'] == 'awaiting_official', cpi_window['us_nonfarm_payrolls']
        assert cpi_window['us_cpi']['status'] == 'awaiting_official', cpi_window['us_cpi']
        try:
            snapshot.build_macro_events(now=datetime(2026, 12, 10, 12, 30, tzinfo=timezone.utc), bls_fetcher=empty)
        except ValueError:
            pass
        else:
            raise AssertionError('an empty jobs series an hour before the CPI release remained silently successful')

    assert snapshot.SCHEDULED_MACRO_EVENTS['fomc_rate'][-1] == (
        '2027-12-08T19:00:00Z',
        '12월 FOMC',
    )
    print('PASS — official FOMC, CPI, and employment release rollover')



def main() -> None:
    # 아래 시나리오들은 7~9월 시점으로 짜여 있어, 번들을 7월 값으로 고정해 돌린다(2026-12-12 번들 갱신 뒤에도 같은 뜻).
    with patch.dict(snapshot.LAST_MACRO_RELEASES, JULY_2026_BUNDLE, clear=True):
        _contract_on_july_bundle()

    # 2026-12-12: 번들이 최신 발표까지 올라가 있으면 다음 발표 전에는 공식 조회를 하지 않아야 한다(BLS 공용 한도 사고).
    def no_fetch(*_args, **_kwargs):
        raise AssertionError('official fetch must not run while the bundle covers the latest release')

    settled = snapshot.build_macro_events(
        now=datetime(2026, 12, 12, 1, 25, tzinfo=timezone.utc), fomc_fetcher=no_fetch, bls_fetcher=no_fetch,
    )
    assert settled['us_cpi']['lastRelease']['label'] == '11월 CPI', settled['us_cpi']
    assert settled['us_nonfarm_payrolls']['lastRelease']['label'] == '11월 고용', settled['us_nonfarm_payrolls']
    assert settled['fomc_rate']['lastRelease']['label'] == '12월 FOMC', settled['fomc_rate']
    assert all(item['status'] == 'ok' for item in settled.values()), settled


if __name__ == '__main__':
    main()
