"""2026-12-12 알고리즘 검토(애착이 검토 + 코드 대조)에서 고친 네 가지를 묶어 지킨다.

1. 매크로 공식 조회가 유예 뒤에도 실패하면 발행 경로(fail_soft)는 그 지표만 '발표 대기'로 두고 계속 간다.
2. 선물 롤 주간에는 주간 예보 선물 칸과 월요일 푸시 선물 문구가 연결선물 변동을 쓰지 않는다.
3. 한국 장중 보호는 평일 휴장일(12/25·12/31)에 켜지지 않는다.
4. ETF 일봉은 배당 수정 종가로 읽어 배당락을 하락으로 보지 않는다.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import polarmeter_cache_snapshot as snapshot
import polarmeter_push_outbox as outbox
import polarmeter_v3_inputs as inputs
import polarmeter_week_outlook as wo

KST = timezone(timedelta(hours=9))


def macro_fail_soft() -> None:
    def broken(*_args, **_kwargs):
        raise ValueError('BLS API request failed: daily threshold')

    late = datetime(2027, 1, 8, 18, 0, tzinfo=timezone.utc)   # 12월 고용(01-08 13:30Z) 발표 4시간 반 뒤
    try:
        snapshot.build_macro_events(now=late, fomc_fetcher=broken, bls_fetcher=broken)
    except Exception:
        pass
    else:
        raise AssertionError('direct callers must still see a broken official release')
    events = snapshot.build_macro_events(now=late, fomc_fetcher=broken, bls_fetcher=broken, fail_soft=True)
    jobs = events['us_nonfarm_payrolls']
    assert jobs['status'] == 'awaiting_official', jobs
    assert jobs['officialFetchDegraded'] is True, jobs
    assert jobs['nextRelease']['label'] == '12월 고용', jobs
    assert events['us_cpi']['status'] == 'ok' and 'officialFetchDegraded' not in events['us_cpi'], events['us_cpi']


def roll_window_futures() -> None:
    assert wo.evening_brief.in_roll_window(date(2026, 12, 15))
    assert not wo.evening_brief.in_roll_window(date(2026, 12, 21))
    # 직접 kr/us 칸을 만들 장부는 무거우니, 롤 판정이 futures_move보다 먼저 막는지만 원본 소스로 확인한다.
    import inspect
    for fn in (wo.kr_entry, wo.us_entry):
        src = inspect.getsource(fn)
        assert 'in_roll_window(target)' in src and src.index('in_roll_window(target)') < src.index('futures_move('), fn

    fetched = []
    base = outbox.weekend_futures_base(date(2026, 12, 14), datetime(2026, 12, 13, 22, tzinfo=timezone.utc),
                                       lambda url: fetched.append(url) or {})
    assert base is None and not fetched, 'roll week Monday must not even fetch ES=F'
    # 셋째 금요일(12-18) 뒤 월요일(12-21): 기준인 금요일 미국장이 롤 주간이라 역시 받지 않는다(12-12 애착이 검수).
    base = outbox.weekend_futures_base(date(2026, 12, 21), datetime(2026, 12, 20, 22, tzinfo=timezone.utc),
                                       lambda url: fetched.append(url) or {})
    assert base is None and not fetched, 'Monday after the roll Friday must not fetch ES=F'
    for fn in (wo.kr_entry, wo.us_entry):
        assert 'in_roll_window(basis)' in inspect.getsource(fn), fn


def kr_holiday_guard() -> None:
    for day, expected in ((date(2026, 12, 25), False), (date(2026, 12, 31), False),
                          (date(2026, 12, 24), True), (date(2026, 12, 26), False)):
        moment = datetime(day.year, day.month, day.day, 11, 0, tzinfo=KST)
        assert snapshot.is_kr_intraday_guard_active(moment) is expected, (day, expected)
    assert snapshot.is_kr_intraday_guard_active(datetime(2026, 12, 24, 17, 0, tzinfo=KST)) is False


def dividend_adjusted_closes() -> None:
    stamps = [1765227600, 1765314000, 1765400400]   # 12-08·09·10 16:00 ET 무렵
    payload = {'chart': {'result': [{
        'meta': {'exchangeTimezoneName': 'America/New_York'},
        'timestamp': stamps,
        'indicators': {'quote': [{'close': [100.0, 101.0, 99.6]}],      # 12-10 배당락 1.4 비수정
                       'adjclose': [{'adjclose': [98.6, 99.6, 99.6]}]},
    }]}}
    series = inputs.series_from_chart(payload)
    values = series.closes
    assert values[-1] / values[-2] == 1.0, values   # 배당락일은 보합으로 읽힘
    no_adj = {'chart': {'result': [{**payload['chart']['result'][0],
                                    'indicators': {'quote': [{'close': [100.0, 101.0, 99.6]}]}}]}}
    raw = inputs.series_from_chart(no_adj)
    raw_values = raw.closes
    assert raw_values[-1] == 99.6, raw_values
    # 수정 종가가 일부 봉만 비면 섞지 않고 비수정 종가 전체를 쓴다(12-12 애착이 검수).
    holey = {'chart': {'result': [{**payload['chart']['result'][0],
                                   'indicators': {'quote': [{'close': [100.0, 101.0, 101.0]}],
                                                  'adjclose': [{'adjclose': [90.0, None, 91.0]}]}}]}}
    assert inputs.series_from_chart(holey).closes[:3] == [100.0, 101.0, 101.0], inputs.series_from_chart(holey).closes


def main() -> None:
    macro_fail_soft()
    roll_window_futures()
    kr_holiday_guard()
    dividend_adjusted_closes()
    print('polarmeter algo review 2026-12-12 contract ok')


if __name__ == '__main__':
    main()
