"""Checks for market_news.py. No network."""
import copy
import io
import json
import tempfile
import zipfile
from datetime import datetime, timezone

import market_news as mn

NOW = datetime(2026, 12, 22, 8, 0, tzinfo=timezone.utc)
HOSTS = ['www.edaily.co.kr', 'www.newspim.com', 'www.etoday.co.kr', 'biz.chosun.com', 'www.fnnews.com']


def rows(*titles, hosts=HOSTS):
    return [{'host': hosts[i % len(hosts)], 'url': f'https://{hosts[i % len(hosts)]}/{i}', 'title': title,
             'seen': f'2026-12-22T0{i % 9}:00:00+00:00'} for i, title in enumerate(titles)]


def snapshot(pct=-2.21):
    def signal(value, change):
        return {'status': 'ok', 'value': value, 'changePct': change, 'dataAsOf': '2026-12-22T06:30:00Z'}
    return {'signals': {'kospi': signal(5173.4, pct), 'kosdaq': signal(744.3, -1.97), 'usd_krw': signal(1341.1, 0.42)},
            'macroEvents': {'us_cpi': {'nextRelease': {'scheduledAt': '2027-01-13T13:30:00Z', 'label': '12월 CPI'}}}}


def refused(result):
    try:
        mn.check(result)
    except ValueError:
        return True
    return False


def main():
    day = rows('코스피, 美 반도체 수출규제에 2% 하락', '美 반도체 수출통제 우려에…코스피 하락 마감', '반도체 수출 통제 쇼크, 코스피 급락')
    found = mn.cause(day, 'KR', -1)
    assert found['kind'] == 'reason' and found['causes'][0]['label'] == '미국의 반도체 수출통제', found
    assert found['causes'][0]['outlets'] == 3 and len(found['causes'][0]['links']) == 3

    # Two outlets are not enough, and one outlet repeating itself is one vote.
    assert mn.cause(day[:2], 'KR', -1)['kind'] is None
    assert mn.cause(rows(*[row['title'] for row in day], hosts=HOSTS[:1]), 'KR', -1)['kind'] is None
    # The other direction does not vote.
    assert mn.cause(day, 'KR', 1)['kind'] is None
    # "despite X" is not a reason.
    despite = rows('美 반도체 훈풍에도 코스피 급락', '美 기술주 강세에도 코스피 하락', '美 증시 상승에도 코스피 약세', '美 반도체 반등에도 코스피 급락')
    assert mn.cause(despite, 'KR', -1)['kind'] is None, mn.cause(despite, 'KR', -1)
    # 크리스 12-22: a shrinking loss argues the other way; a turn names its own side; one company is not the index.
    shrink = rows(*['코스피 급락…금리 인하 기대에 낙폭 축소'] * 3)
    assert mn.cause(shrink, 'KR', -1)['kind'] is None, mn.cause(shrink, 'KR', -1)
    assert mn.direction('코스피 하락 전환…유가 급등 탓') == -1 and mn.direction('코스피, 급락 딛고 상승 전환') == 1
    assert mn.cause(rows(*['삼성전자 급등…자사주 소각 호재'] * 3), 'KR', 1)['kind'] is None
    assert mn.cause(rows(*['코스닥 급등…바이오 훈풍'] * 3), 'KR', 1)['kind'] is None
    tariff = mn.cause(rows(*['관세 우려에 코스피 하락'] * 3), 'KR', -1)['causes']
    assert [item['label'] for item in tariff] == ['관세 우려'], tariff
    # Review of PR 121: company reports do not add votes; a driver's own move is not the index's; date-only quotes count.
    mixed = rows('코스피, 자사주 소각 호재에 상승', '삼성전자, 자사주 소각 호재에 상승', '삼성전자, 자사주 소각 호재에 상승')
    assert mn.cause(mixed, 'KR', 1)['kind'] is None, mn.cause(mixed, 'KR', 1)
    for title, sign in (('금리 상승 부담에 코스피 하락', -1), ('유가 급등 충격에 코스피 하락', -1), ('금리 하락에 뉴욕증시 상승', 1),
                        ('환율 부담에 코스피 급락', -1), ('유가 급등', 0)):
        assert mn.direction(title) == sign, (title, mn.direction(title))
    rate = mn.cause(rows(*['금리 상승 부담에 코스피 하락'] * 3), 'KR', -1)
    assert rate['kind'] == 'reason' and rate['causes'][0]['outlets'] == 3, rate
    assert mn._parse('20261222') == mn._parse('2026-12-22') == datetime(2026, 12, 22, 6, 30, tzinfo=mn.UTC)
    assert mn._parse('20261399') is None and mn._parse('2026-12-22T06:30:00') is None
    # Who sold is said as such, never as a reason.
    flow = mn.cause(rows('코스피, 외국인 매도에 2% 하락', '외국인 팔자에 코스피 급락', '코스피, 외국인·기관 매도에 약세'), 'KR', -1)
    assert flow['kind'] == 'flow' and flow['causes'][0]['label'] == '외국인·기관 매도', flow
    # A named event, and no cut-off label.
    event = mn.cause(rows('젠슨 황 복귀에 코스피 급등', '코스피, 젠슨 황 복귀에 6% 상승', '젠슨 황 복귀 훈풍에 코스피 강세'), 'KR', 1)
    assert event['causes'][0]['label'].startswith('젠슨 황 복귀'), event
    assert mn._label(['엔비디아발 반도체주'], '엔비디아') == '엔비디아 관련 소식'
    assert mn.outlet('evil-edaily.co.kr') is None and mn.outlet('www.edaily.co.kr:443') is None

    # File reading: only Korean rows with a title; broken or missing files are None.
    cells = [''] * 27
    cells[3], cells[4], cells[25], cells[26] = 'edaily.co.kr', 'https://www.edaily.co.kr/1', 'srclc:kor;eng:x', '<PAGE_TITLE>코스피 &amp; 반도체</PAGE_TITLE>'
    blob = io.BytesIO()
    with zipfile.ZipFile(blob, 'w') as archive:
        archive.writestr('a.csv', '\t'.join(cells) + '\n' + 'short\tline')
    assert mn._fetch(datetime(2026, 12, 22), lambda *a, **k: io.BytesIO(blob.getvalue()))[0]['title'] == '코스피 & 반도체'
    assert mn._fetch(datetime(2026, 12, 22), lambda *a, **k: io.BytesIO(b'no zip')) is None
    empty = io.BytesIO()
    with zipfile.ZipFile(empty, 'w') as archive:
        archive.writestr('a.csv', '')
    assert mn._fetch(datetime(2026, 12, 22), lambda *a, **k: io.BytesIO(empty.getvalue())) is None

    def fetch(stamp):
        return day if stamp.hour == 1 and stamp.minute == 0 else []
    with tempfile.TemporaryDirectory() as cache:
        result = mn.build(snapshot(), NOW, cache, fetch)
        block = result['markets'][0]
        assert len(result['markets']) == 1 and block['session'] == '2026-12-22' and result['next'][0]['label'] == '미국 12월 CPI'
        assert block['facts'][1] == {'label': '원/달러', 'text': '1,341원 (+0.42%)'}
        public = json.dumps(result, ensure_ascii=False)
        assert all(row['title'] not in public for row in day), 'headlines must stay private'
        assert mn.build(snapshot(), NOW, cache, lambda stamp: 1 / 0)['markets'][0]['causes'] == block['causes'], 'cache reused'
        for change in (lambda r: r['markets'][0].update(headline='x'), lambda r: r['markets'][0]['causes'][0].update(outlets=2),
                       lambda r: r['markets'][0]['causes'][0]['links'][0].update(url='http://www.edaily.co.kr/1'),
                       lambda r: r['markets'][0]['causes'][0]['links'][0].update(url='https://evil.example/1')):
            broken = copy.deepcopy(result)
            change(broken)
            assert refused(broken)
    late = snapshot()
    late['signals'] = {'sp500': {'status': 'ok', 'value': 1, 'changePct': 1.0, 'dataAsOf': '2026-12-22T00:30:00Z'}}
    with tempfile.TemporaryDirectory() as cache:
        us = mn.build(late, NOW, cache, lambda stamp: rows('뉴욕증시 상승'))['markets'][0]
        assert us['session'] == '2026-12-21' and us['kind'] is None, us
    with tempfile.TemporaryDirectory() as cache:
        quiet = mn.build(snapshot(0.2), NOW, cache, fetch)['markets'][0]
        assert quiet['kind'] is None and quiet['summary'] == '크게 움직이지 않은 날이에요.'
    with tempfile.TemporaryDirectory() as cache:
        try:
            mn.build(snapshot(), NOW, cache, lambda stamp: None)
            raise AssertionError('a missing index must not publish "no reason"')
        except ValueError:
            pass
    print('PASS market news: votes, despite, flow, labels, private headlines, refusal, cache, missing index')


if __name__ == '__main__':
    main()
