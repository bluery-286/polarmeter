"""Checks for market_news.py. No network."""
import copy
import http.client
import io
import json
import tempfile
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import market_news as mn

NOW = datetime(2026, 12, 22, 8, 0, tzinfo=timezone.utc)
HOSTS = ['www.edaily.co.kr', 'www.newspim.com', 'www.etoday.co.kr', 'biz.chosun.com', 'www.fnnews.com']


def rows(*titles, hosts=HOSTS):
    return [{'host': hosts[i % len(hosts)], 'url': f'https://{hosts[i % len(hosts)]}/{i}', 'title': title,
             'seen': f'2026-12-22T0{i % 9}:00:00+00:00'} for i, title in enumerate(titles)]


def prices_contract(mn):
    """The number and the direction of a Korean stock come from the regular session, never from a title."""
    mp = mn.price

    def quotes(naver, yahoo):   # naver: day -> (price, change, low, high); yahoo: day -> close
        stamp = lambda day: datetime.fromisoformat(day + 'T00:00:00+00:00').timestamp()
        return ([{'localTradedAt': day, 'closePrice': f'{p:,}', 'compareToPreviousClosePrice': f'{c:,}', 'lowPrice': f'{lo:,}', 'highPrice': f'{hi:,}'}
                 for day, (p, c, lo, hi) in naver.items()],
                {'chart': {'result': [{'timestamp': [stamp(day) for day in yahoo], 'indicators': {'quote': [{'close': list(yahoo.values())}]}}]}})
    # SK hynix, 2026-12-23: +0.42% with after-hours trading, -0.42% at the close.
    found = mp.moves(*quotes({'2026-12-23': (1187000, 5000, 1172000, 1215000), '2026-12-22': (1170000, -77000, 1170000, 1242000)},
                             {'2026-12-22': 1182000.0, '2026-12-23': 1177000.0}))
    assert round(found['2026-12-23'], 2) == -0.42 and round(found['2026-12-22'], 2) == -5.21, found
    assert mp.moves(*quotes({'2026-12-23': (100, 5, 90, 110)}, {})) == {'2026-12-23': None}, 'a day without the regular price has no number'
    assert mp.moves(*quotes({'2026-12-23': (100, 5, 90, 110)}, {'2026-12-23': 120.0}))['2026-12-23'] is None, 'a price outside the day is refused'
    assert mp.moves(*quotes({'2026-12-23': (100, 5, 90, 110)}, {'2026-12-23': None}))['2026-12-23'] is None
    assert mp.official_moves(['삼성전자', '모르는 회사'], lambda url: 1 / 0) == {}, 'unreadable quotes never raise'
    assert set(mp.CODES) == {name for name, market, _ in mn.COMPANIES if market == 'KR'} and mp.KOSDAQ < set(mp.CODES)
    days = ['2026-12-21', '2026-12-22']
    assert mp.session_of('2026-12-21T23:59:00+00:00', days) == '2026-12-21' and mp.session_of('2026-12-22T00:00:00+00:00', days) == '2026-12-22'
    assert mp.session_of('2026-12-20T00:00:00+00:00', days) is None
    assert mp.session_of('2026-12-22T00:00:00+00:00', days[:1]) is None and mp.session_of('2026-12-21T23:59:00+00:00', days[:1]) == '2026-12-21', 'late quotes'
    assert mp.session_of('2026-12-19T03:00:00+00:00', ['2026-12-18']) == '2026-12-18', 'a Saturday report is about Friday'
    twice = quotes({'2026-12-23': (100, 5, 90, 110)}, {'2026-12-23': 100.0})
    twice[1]['chart']['result'][0]['timestamp'] *= 2
    twice[1]['chart']['result'][0]['indicators']['quote'][0]['close'].append(None)
    assert mp.moves(*twice)['2026-12-23'] is not None

    def lines(moves, *titles):
        return [item['headline'] for item in mn.stocks_today(rows(*titles), official=moves)]
    hynix = '[특징주] SK하이닉스, 메모리 업황 개선 기대에 2%대 상승'
    assert lines({}, hynix) == [], 'no official price, no line'
    assert lines({'SK하이닉스': {'2026-12-22': None}}, hynix) == []
    assert lines({'SK하이닉스': {'2026-12-22': -0.42}}, hynix) == [] and lines({'SK하이닉스': {'2026-12-22': -2.0}}, hynix) == [], 'the title went the other way'
    assert lines({'SK하이닉스': {'2026-12-22': 0.3}}, hynix) == [], 'hardly moved'
    assert lines({'SK하이닉스': {'2026-12-22': 1.26}}, hynix) == ['SK하이닉스 1.3% 상승, 메모리 업황 개선 기대']
    assert lines({'SK하이닉스': {'2026-12-21': 5.0}}, hynix) == [], 'after the open yesterday\'s number is not today\'s'
    early = [{**row, 'seen': '2026-12-21T23:59:00+00:00'} for row in rows(hynix)]
    assert [item['headline'] for item in mn.stocks_today(early, official={'SK하이닉스': {'2026-12-21': 5.0}})] == ['SK하이닉스 5.0% 상승, 메모리 업황 개선 기대']
    late = early + [{**row, 'seen': '2026-12-22T00:30:00+00:00', 'url': row['url'] + '9'} for row in rows(hynix)]
    assert mn.stocks_today(late, official={'SK하이닉스': {'2026-12-21': 5.0}}) == [], 'a newer report without its quote does not fall back to yesterday'
    rally = "현대차 주가, 20% '불기둥'"
    assert lines({'현대차': {'2026-12-22': 0.64}}, rally) == [], 'yesterday and today added up by a title'
    assert lines({'현대차': {'2026-12-22': 8.55}}, rally) == ['현대차 8.6% 상승'] and lines({'현대차': {'2026-12-22': 2.9}}, rally) == [], 'without a reason only a large move'


def big_contract(mn):
    """The one big event: done, new, told by three newsrooms, in our own words."""
    big, day = mn.big, datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc)
    event = lambda title: (big.event_of(title) or (None,))[0]
    for title, expected in {
        '美, 쿠바 전격 공습...트럼프 "아바나항 군사시설·해군 조선소 파괴"': (('strike', '쿠바'), '미국'),
        '이란, 美 쿠바 공습 강력 규탄…"유엔헌장 명백히 위반"': (('strike', '쿠바'), '미국'),
        '트럼프 "미군, 쿠바 정밀 타격 개시… 드론·미사일 겨냥, 완전히 성공적"': (('strike', '쿠바'), '미국'),
        '[긴급] 트럼프, SNS에 "쿠바 아바나 항 군사시설 정밀 타격"': (('strike', '쿠바'), '미국'),
        '한 밤 중 레바논 베이루트 아파트 폭격한 이스라엘': (('strike', '레바논'), '이스라엘'),
        '美, 쿠바 2차 공습…해군기지 파괴': (('strike_more', '쿠바'), '미국'),
        '[속보]美재무 "미중 무역휴전 내년 7월 10일까지 6개월 연장"': (('trade_truce', '미국·중국'), None),
        '美 쿠바 공습에 유가 급등': (('strike', '쿠바'), '미국'), '이스라엘, 이란 핵시설 공습': (('strike', '이란'), '이스라엘'), '트럼프 "이스라엘의 이란 공습, 알고 있었다"': (('strike', '이란'), '이스라엘'),
        '이란, 이스라엘에 미사일 공격…텔아비브 폭발': (('strike', '이스라엘'), '이란'), '북한, 이란 공습한 미국 맹비난': (('strike', '이란'), '미국'), '트럼프, 쿠바 공습…"성공적"': (('strike', '쿠바'), '미국'),
        '미국 신용등급 강등에 엔비디아 급락': (('downgrade', '미국'), None), '트럼프, 중국에 100% 관세 부과': (('tariff', '중국'), None),
        '[속보] 李대통령, 비상계엄 선포': (('martial_law', '한국'), None),
        '이스라엘·이란, 휴전 합의': (('truce', '이란·이스라엘'), None),
        '美 하원도 반도체 수출통제법 만장일치 통과': (('chip_bill', '미국'), None),
        '美 연준, 긴급 금리 인하 단행': (('rate_cut', '미국 연준'), None),
        '트럼프, 한국산 자동차에 25% 관세 부과': (('tariff', '자동차'), None),
        'S&P, 엔비디아 신용등급 강등': (('downgrade', '엔비디아'), None),
        '코스피 급락에 서킷브레이커 발동': (('halt', '코스피'), None),
    }.items():
        assert big.event_of(title) == expected, (title, big.event_of(title))
    # Not done, not now, not that, or not clear who did it to whom.
    for title in ('트럼프, 쿠바 공습카드 만지작…지도부 암살작전도 검토', '트럼프 "쿠바 군사행동, 2주 안에 판단"…계속되는 공습 저울질', '네타냐후 "美 없이도 이란 공습 준비했다"',
                  '이란공습 당장은 없어', '진주만 공습 85주년… 트럼프 "우리는 절대 잊지 않겠다"', '테슬라 제친 중국차…한국 프리미엄 시장까지 공습', '이란 공습에 사우디 유전 파괴',
                  '유럽 정상들 러 침공 규탄한 날', '이스라엘이 공습', "비상계엄 2년 되는 날 김건희 징역 5년", '트럼프, 무연탄 수입에 100% 관세 부과…한국은 15%',
                  '트럼프 "반도체 수출통제법 서명 안해…中과 관계 훼손"', '트럼프, 반도체 수출통제법 서명 거부', '트럼프, 대중 반도체 수출통제법 서명 방침', '트럼프·푸틴, 우크라 성탄절 휴전 합의',
                  '쿠바 "美 공습 규탄"', '쿠바, 美 공습에 보복 공격', '사우디, 이란 미사일 공격에 피해', '이스라엘, 이란 드론 공격 요격', '일본, 북한 미사일 공격 규탄', '중국, 미국 공습 규탄',
                  '이란 미사일 공격에 이스라엘 5명 사망', '미국, 쿠바 공습…백악관 부인', '미국, 이란 공습 중단 합의', '미국, 반도체 관세 부과…시행 여부 불투명', '엔비디아 신용등급 강등…가능성 제기',
                  '트럼프, 중국에 100% 관세 부과…90일 유예', '트럼프, 자동차 관세 부과…시행 한 달 연기', '미국, 반도체 수출통제 발효…90일 유예', '미중 무역휴전 6개월 연장 합의…최종 서명 불발',
                  '미국·EU, 관세 휴전 전격 합의', '미국·캐나다 무역전쟁 종료 합의', '중국, 미국산 자동차에 보복 관세 부과', 'EU, 미국산 자동차에 관세 부과', '페루, 비상계엄 선포', '특검, 비상계엄 선포 관련자 소환',
                  '이란·이스라엘 휴전 합의 파기', '미중 무역휴전 연장 합의 무산', '애플 신용등급 하향설 일축', '韓 국가신용등급 하향 피했다', '코스피 서킷브레이커 발동 기준은', '트럼프, 멕시코산 철강 관세 인상 철폐',
                  '미중 무역 휴전, G20서 연장 발표 불발', '젠슨 황 스캔들 후폭풍, 엔비디아 신용등급 강등 위기에 우려', '美, 중국산 반도체 관세 인상 검토'):
        assert event(title) is None, (title, event(title))

    def told(*items):   # (hours before `day`, newsroom, title)
        return [{'host': HOSTS[who], 'url': f'https://{HOSTS[who]}/{index}', 'title': title, 'seen': (day - timedelta(hours=ago)).isoformat()}
                for index, (ago, who, title) in enumerate(items)]
    show = lambda rows, now=day: big.big_event(rows, now, mn.outlet, mn.OUTLETS)
    cuba = '美, 쿠바 공습'
    three = told((1, 0, cuba), (.75, 1, cuba), (.5, 2, cuba))
    found = show(three)
    assert found['title'] == '미국, 쿠바 공습' and found['outlets'] == 3 and found['since'] == '2026-12-28T08:00:00Z' and [link['outlet'] for link in found['links']] == ['이투데이', '뉴스핌', '이데일리'], found
    assert show(three[:2]) is None and show(told((1, 0, cuba), (.9, 0, cuba), (.8, 0, cuba))) is None, 'one newsroom three times is one newsroom'
    assert show(three, day + timedelta(hours=11)) and show(three, day + timedelta(hours=12)) is None, 'silence ends it'
    steady = told((23, 0, cuba), (22, 1, cuba), (21, 2, cuba), (11, 3, cuba), (.5, 4, cuba))
    assert show(steady) and show(steady, day + timedelta(hours=1)) is None, 'a day ends it'
    assert show(told((60, 0, cuba), (59, 1, cuba)) + three) is None, 'told days ago: not new'
    assert show(told((60, 3, cuba)) + three)['since'] == '2026-12-28T08:00:00Z', 'one stray title does not hide it'
    assert show(told((11, 0, cuba), (6, 1, cuba), (.5, 2, cuba))) is None, 'three within six hours'
    war = '러, 우크라 전역 공습'
    assert show(told((1, 0, war), (.75, 1, war), (.5, 2, war))) is None, 'a war that goes on every day'
    assert show(told((1, 0, '쿠바 공습에 24명 사망'), (.75, 1, '쿠바 공습에 24명 사망'), (.5, 2, '쿠바 공습에 24명 사망'))) is None, 'nobody says who did it'
    more = '美, 쿠바 추가 공습'
    assert show(told((20, 0, cuba), (19, 1, cuba), (18, 2, cuba), (9, 3, cuba), (1, 0, more), (.75, 1, more), (.5, 2, more)))['title'] == '미국, 쿠바 추가 공습'

    stamp = lambda text: datetime.fromisoformat(text).timestamp()
    chart = lambda price, seen: {'chart': {'result': [{'meta': {'regularMarketPrice': price, 'regularMarketTime': stamp(seen)},
        'timestamp': [stamp('2026-12-24T17:00:00+00:00')], 'indicators': {'quote': [{'close': [7500.0]}]}}]}}
    signals = {'vix': {'status': 'suspect', 'value': 17.13, 'changePct': 15.587, 'dataAsOf': '2026-12-28T08:30:00Z'},
               'wti': {'status': 'ok', 'value': 81.0, 'changePct': -0.16, 'dataAsOf': '2026-12-28T06:00:00Z'}}
    now = big.market_now(signals, day, lambda url: chart(7462.5, '2026-12-28T08:50:00+00:00'))
    assert now == {'asOf': '2026-12-28T08:30:00Z', 'rows': [{'label': 'S&P500 선물', 'text': '−0.50%'}, {'label': '나스닥100 선물', 'text': '−0.50%'},
                                                              {'label': '공포지수 VIX', 'text': '17.1 (+15.59%)'}]}, now
    assert big.market_now({}, day, lambda url: chart(7462.5, '2026-12-25T08:50:00+00:00')) is None and big.market_now({}, day, lambda url: {}) is None, 'old or unreadable quotes leave no numbers'
    links = lambda block: mn._check_links(block)
    block = {**found, 'market': now}
    big.check(block, links), big.check(None, links), big.check({**block, 'market': None}, links)
    for bad in ({'title': '美, 쿠바 공습…트럼프 "성공"'}, {'kind': 'rumour'}, {'outlets': 2}, {'links': []}, {'links': [{'outlet': '이투데이', 'url': 'https://evil.example/1'}]},
                {'market': {'asOf': now['asOf'], 'rows': [{'label': 'S&P500 선물', 'text': '폭락'}]}}, {'extra': 1}):
        try:
            big.check({**block, **bad}, links)
        except ValueError:
            continue
        raise AssertionError(bad)
    with tempfile.TemporaryDirectory() as cache:   # from the saved files, with a broken one among them
        for index, row in enumerate(three):
            (Path(cache) / f'20261228080{index}.json').write_text(json.dumps([row]), 'utf-8')
        (Path(cache) / '202612280815.json').write_text('{', 'utf-8')
        assert big.big_block(cache, {'signals': signals}, day, mn.outlet, mn.OUTLETS, lambda url: {})['title'] == '미국, 쿠바 공습'

    kept = {'sp500': {'status': 'stale', 'value': 740.23, 'changePct': .79, 'dataAsOf': '2026-12-24T21:59:55Z'}}
    assert str(mn.session_of('US', {'signals': kept}, day)) == '2026-12-24', 'the last close before a long weekend is still the last session'
    assert mn.session_of('US', {'signals': {'sp500': {**kept['sp500'], 'dataAsOf': '2026-12-23T21:00:00Z'}}}, day) is None, 'an older one is not'


def led_contract(mn):
    """An industry that moved with the KOSPI is said as such, never as the reason."""
    chips = rows('[개장시황] 코스피·코스닥 동반 상승…반도체·자동차株 강세', '美, 쿠바 공습에도 코스피 상승… 반도체주 강세', '코스피, 반도체주 강세에 5200선 돌파')
    assert mn.cause(chips, 'KR', 1)['kind'] is None and mn.led(chips, 1) == ('반도체주', 3), mn.led(chips, 1)
    assert mn.led(chips, -1) is None and mn.led(chips[:2], 1) is None
    assert mn.led(rows(*['코스피 상승…반도체주 강세'] * 3, hosts=HOSTS[:1]), 1) is None, 'one newsroom is one vote'
    assert mn.led(chips + rows('코스피 상승 마감…반도체주는 약세'), 1) is None, 'a report of the opposite keeps it silent'
    assert mn.led(chips + rows('코스피 상승, 반도체주 약세에도 버텨'), 1) is None, 'also when it stands in a despite clause'
    assert mn.led(chips + rows('美 반도체주 약세에도 코스피 상승'), 1) == ('반도체주', 3), 'another country says nothing about this one'
    for title in ('코스피 상승…美 반도체·자동차주 강세', '코스피 상승…미 반도체, 자동차주 강세', '美 반도체주 강세에 코스피 상승', '코스피 상승…미국 반도체주 급등', '코스피 상승, 반도체주 약세에도 버텨', '코스피 상승…반도체 수출 호조',
                  '코스피 상승…비반도체주 강세', '코스피 상승…반도체주 상승폭 축소', '내년 코스피 상승 전망…반도체주 강세', '코스닥 상승…반도체주 강세',
                  '삼성전자 반도체 강세', '코스피 상승…반도체주 상승 둔화', '코스피 상승…글로벌 반도체주 랠리', '코스피 상승…반도체주 강세 기대', '코스피 상승…반도체주 강세 주춤',
                  # Codex on PR 140: a forecast, a foreign clause behind a comma, an index that fell, another day.
                  '코스피 상승…반도체주 강세 예상', '코스피 상승…반도체주 상승 가능성', '美, 반도체주 강세에 코스피 상승', '코스피 하락에도 반도체주 강세', '코스피 하락…반도체주 강세',
                  '코스피 하락에도 반도체주 강세…뉴욕증시 상승', '반도체주 강세…뉴욕증시 상승, 코스피는 하락', '코스피 상승…삼성전자 반도체 강세', '코스피 상승…반도체주, 코스닥 강세',
                  '유럽 반도체주 강세에 코스피 상승', 'EU 반도체주 강세에 코스피 상승', '코스피 보합…코스닥 상승·반도체주 강세', '코스피 보합 속 코스닥 상승…반도체주 강세',
                  '유럽 자동차·반도체주 강세에 코스피 상승', '유럽, 반도체주 강세에 코스피 상승', 'EU, 반도체주 강세에 코스피 상승', '인도, 반도체주 강세에 코스피 상승',
                  '코스피 횡보 코스닥 상승…반도체주 강세', '코스피 잠잠 코스닥 상승…반도체주 강세', '코스피 잠잠…삼성전자 상승…반도체주 강세', '코스피 숨 고르기, 삼성전자 상승…반도체주 강세', '코스피 상승…반도체주 강세로 이어질지 주목', '코스피 상승…반도체주 강세, 계속될까?',
                  '코스피 상승…반도체주 강세 해소', '코스피 상승…반도체주 강세 끝', '코스피 횡보…코스닥 상승, 반도체주 강세',
                  '전일 코스피 상승…반도체주 강세', '지난주 코스피 상승…반도체주 강세', '코스피, 반도체주 강세에 5200선 넘봐'):
        assert mn.led(rows(*[title] * 3), 1) is None, title
    assert mn.led(rows('코스피 하락…자동차주 급락', '코스피, 자동차주 약세에 하락', '코스피 약세…자동차株 일제히 하락'), -1) == ('자동차주', 3)

    def fetch(stamp):
        return chips if stamp.hour == 1 and stamp.minute == 0 else []
    with tempfile.TemporaryDirectory() as cache:
        result = mn.build(snapshot(1.67), NOW, cache, fetch)
        block = result['markets'][0]
        assert block['summary'] == '뚜렷한 이유는 아직 모이지 않았어요. 언론사 3곳은 반도체주 강세를 함께 전했어요.' and block['kind'] is None and not block['causes'], block
        for words in ('뚜렷한 이유는 아직 모이지 않았어요. 언론사 3곳은 반도체주 약세를 함께 전했어요.', '언론사 3곳은 반도체주 강세를 함께 전했어요.', block['summary'].replace('3곳', '2곳')):
            wrong = copy.deepcopy(result)
            wrong['markets'][0]['summary'] = words
            assert refused(wrong), words
        quiet = copy.deepcopy(result)
        quiet['markets'][0]['changePct'] = 0.1
        assert refused(quiet), 'a quiet day names no industry'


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
    big_contract(mn)
    led_contract(mn)
    prices_contract(mn)
    mn.price.official_moves = lambda names: {}   # no test below reads the network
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
    assert mn._label(['엔비디아발 반도체주'], '엔비디아') is None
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
        chips = rows(*['美 반도체 수출통제법 하원 통과'] * 5)
        result['stocks'] = mn.stocks_today(rows('[특징주] 한화에어로, 국방비 증액 기대에 4%대 강세', *['한화오션, 삼성중공업 기술 유출 의혹에 압수수색'] * 3),
                                            official={'한화에어로스페이스': {'2026-12-22': 5.26}})
        assert [(item['headline'], item['tone'], item['outlets']) for item in result['stocks']] == \
            [('한화에어로스페이스 5.3% 상승, 국방비 증액 기대', 1, 1), ('한화오션, 기술유출 의혹 압수수색', -1, 3)], result['stocks']
        assert not refused(result)
        for change in (lambda t: t.update(name='모르는 회사'), lambda t: t.update(headline='기사 제목 그대로'), lambda t: t.update(headline='한화에어로스페이스 4%대 상승'), lambda t: t.update(tone=2),
                       lambda t: t.update(outlets=0), lambda t: t['links'][0].update(url='https://evil.example/1')):
            broken = copy.deepcopy(result)
            change(broken['stocks'][0])
            assert refused(broken)

    def lines(*titles):
        return [item['headline'] for item in mn.stocks_today(rows(*titles))]
    assert lines('엔비디아 3%↓·AMD 5%↑…엇갈린 AI주') == ['AMD 5%대 상승', '엔비디아 3%대 하락'], 'a number belongs to the company right before it'
    assert lines('삼전닉스, 장 초반 7∼9% 하락세') == [], 'a range names no number, and a bare fall says too little'
    assert lines('[특징주] 휴림로봇, 삼성전기 로봇 공급 계약 체결에 23% 급등') == [], 'the move belongs to the company named first'
    assert lines('[특징주] SK하이닉스 6% 급락', '[특징주] SK하이닉스 9% 급락') == [], 'numbers that differ are not shown'
    assert lines('현대차, 유럽 판매 20% 급감', '삼성전자 목표가 상향에 강세 전망') == [], 'sales and forecasts are not today\'s share price'
    assert lines('한화오션 압수수색', '한화오션 압수수색') == [], 'an event needs three outlets'
    assert lines(*['마이크론 파업 예고, 삼성전자 반사이익'] * 3) == [], 'the other company does not get the event'
    assert lines('[특징주] 엔비디아 4% 하락, 불륜 파문 충격') == ['엔비디아 4%대 하락'], 'private life is never a reason'
    # Codex on #122: a rejected warrant is no raid, and a company that only fell is no side of somebody else's deal.
    assert lines(*['삼성전자 압수수색 영장 기각'] * 3) == [] and lines(*['카카오, 과징금 소송 각하'] * 3) == []
    assert lines(*['삼성전자 하락…현대차·구글, 자율주행 협력'] * 3) == ['구글(알파벳), 현대차와 협력'], lines(*['삼성전자 하락…현대차·구글, 자율주행 협력'] * 3)
    assert lines(*['삼성전자 하락, 현대차·구글 자율주행 협력'] * 3) == ['구글(알파벳), 현대차와 협력']
    assert lines(*['삼성전자, 현대차·구글 자율주행 협력에 하락'] * 3) == ['구글(알파벳), 현대차와 협력']
    assert lines(*['구글, 현대차와 자율주행 협력'] * 3) == ['구글(알파벳), 현대차와 협력']
    assert lines(*['현대차·구글…자율주행 협력'] * 3) == ['구글(알파벳), 현대차와 협력'], 'both sides may stand before the dots'
    assert lines(*['삼성전자 하락…자율주행 협력 확대'] * 3) == []
    # A line says what happened, or is left out: "연장 관련 소식" and "양산·출하 시작" told a reader nothing.
    truce = mn.cause(rows('뉴욕증시, 미·중 무역휴전 연장에 상승', '미중 무역 휴전 연장에 뉴욕증시 이틀째 상승', '미중 무역휴전 연장에 나스닥 강세'), 'US', 1)
    assert [item['label'] for item in truce['causes']] == ['미중 무역휴전 연장'], truce
    assert mn.cause(rows(*['뉴욕증시, 연장에 상승'] * 3), 'US', 1)['causes'] == []
    assert mn.cause(rows(*['코스피, 알파벳 쇼크에 급락'] * 3), 'KR', -1)['causes'] == [], 'who, but not what'
    for label, said in (('연장', False), ('규제 우려', False), ('알파벳발 쇼크', False), ('젠슨 황 리스크', False), ('젠슨 황 복귀', True), ('엔비디아 호실적', True),
                        ('오픈AI 매출 부진 소식', True), ('데이터센터 규제 우려', True), ('산타랠리 기대', True)):
        assert mn._says_what(label) is said, label
    assert lines('SK하이닉스, 차세대 HBM4E 양산 돌입', 'SK하이닉스, HBM4E 8단 조기 양산 시작', 'SK하이닉스, 업계 첫 HBM4E 양산 개시·양산 시작') == ['SK하이닉스, HBM4E 양산 시작']
    assert lines(*['SK하이닉스, 양산 시작'] * 3) == [], 'nobody knows what'
    assert lines('SK하이닉스, HBM4E 양산 시작', 'SK하이닉스, 낸드 양산 시작', 'SK하이닉스, 이미지센서 양산 시작') == [], 'three different things are no agreement'
    assert lines(*['GS건설·포스코이앤씨, 필리핀서 5719억원 규모 도로공사 수주'] * 3) == ['GS건설, 필리핀 도로공사 5719억원 수주'], 'the partner is not what was won'
    assert lines(*['테슬라·스페이스X 합병 논의'] * 3) == ['테슬라, 스페이스X와 합병 추진'], 'talks are not a merger'
    assert lines(*['삼성전자, 냉각업체 모덱서스 인수 완료'] * 3) == ['삼성전자, 냉각업체 모덱서스 인수 완료']
    assert lines(*['경찰, LG엔솔 전 사장 배임 혐의 압수수색'] * 3) == ['LG에너지솔루션, 전 사장 배임 의혹 압수수색'], 'a former head is not the company'
    assert lines(*['카카오, 55조~75조원 자사주 소각'] * 3) == ['카카오, 자사주 매입·소각'], 'one end of a range is no amount'
    # Chris: foreign money is not won, "almost done" is not done, and one title's extra word is not the others'.
    for title, said in (('한화오션, LNG 운반선 3억유로 수주', '한화오션, LNG 운반선 수주'), ('한화오션, LNG 운반선 3억여 달러 수주', '한화오션, LNG 운반선 수주'),
                        ('카카오, 55조 ~ 75조원 자사주 소각', '카카오, 자사주 매입·소각'), ('삼성전자, 냉각업체 모덱서스 인수 완료 임박', '삼성전자, 냉각업체 모덱서스 인수 추진'),
                        ('삼성전자, 냉각업체 모덱서스 인수 논의', '삼성전자, 냉각업체 모덱서스 인수 추진'), ('카카오, 인적분할 추진', '카카오, 인적분할 추진')):
        assert lines(*[title] * 3) == [said], (title, lines(*[title] * 3))
    truce = mn.cause(rows('뉴욕증시, 미중 반도체 무역휴전 연장에 상승', '뉴욕증시, 미중 무역휴전 연장에 상승', '미중 무역휴전 연장 소식에 뉴욕증시 상승'), 'US', 1)
    assert truce['causes'][0]['label'].startswith('미중 무역휴전 연장'), truce
    # Codex on #133: one newsroom is one vote, and a first shipment is not mass production.
    def voices(*pairs):
        return [item['headline'] for item in mn.stocks_today([{'seen': '2026-12-22T01:00:00+00:00', 'host': host, 'url': f'https://{host}/{i}', 'title': title} for i, (host, title) in enumerate(pairs)])]
    one, two, three = 'www.edaily.co.kr', 'www.etoday.co.kr', 'www.hani.co.kr'
    done, talks = '삼성전자, 냉각업체 모덱서스 인수 완료', '삼성전자, 냉각업체 모덱서스 인수 논의'
    assert voices((one, done), (one, done + ' 발표'), (one, done + ' 공시'), (two, talks), (three, talks)) == ['삼성전자, 냉각업체 모덱서스 인수 추진']
    assert voices((one, done), (two, done), (three, talks), ('www.chosun.com', talks)) == ['삼성전자, 냉각업체 모덱서스 인수 추진'], 'a tie is not done'
    four, off = 'www.chosun.com', '삼성전자, 냉각업체 모덱서스 인수 무산'
    assert voices((one, done), (two, done), (three, talks), (four, off)) == ['삼성전자, 냉각업체 모덱서스 인수 추진'], 'a report that it fell through counts'
    assert lines(*['삼성전자, 냉각업체 모덱서스 인수 불발'] * 3) == ['삼성전자, 냉각업체 모덱서스 인수 무산']
    big, bigger = '한화오션, LNG 운반선 3조원 수주', '한화오션, LNG 운반선 5조원 수주'
    assert voices((one, big), (two, big), (three, bigger), (four, bigger)) == ['한화오션, LNG 운반선 수주'], 'two amounts are no agreement'
    assert lines(*['GS건설, 필리핀서 5719억원 수주'] * 3) == ['GS건설, 5719억원 수주'], 'a country is not what was won'
    for title in ('GS건설, 멕시코서 5719억원 수주', 'GS건설, 멕시코에서 5719억원 수주', 'GS건설, 텍사스서 5719억원 수주', 'GS건설, 미국 텍사스서 5719억원 수주', 'GS건설, 카타르 5719억원 수주', 'GS건설, 미국 텍사스 5719억원 수주'):
        assert lines(*[title] * 3) == ['GS건설, 5719억원 수주'], title
    assert lines(*['GS건설, 멕시코서 5719억원 규모 도로공사 수주'] * 3) == ['GS건설, 멕시코 도로공사 5719억원 수주']
    for amount in ('$500 million', 'US$500 million', '$1.2 billion', '$500M', '500 million 달러'):
        assert lines(*[f'GS건설, {amount} 수주'] * 3) == [], amount
        assert lines(*[f'한화오션, {amount} LNG 운반선 수주'] * 3) == ['한화오션, LNG 운반선 수주'], amount
    assert lines(*['삼성전자, 냉각업체 모덱서스 인수'] * 3) == ['삼성전자, 냉각업체 모덱서스 인수 추진'], 'an unknown state never sounds settled'
    assert lines(*['SK하이닉스, 현지 공장 양산 돌입'] * 3) == [], 'a factory is not what it makes'
    merger = '테슬라, {}와 합병 추진'
    assert voices(*[(one, merger.format('스페이스X'))] * 3, (two, merger.format('오픈AI')), (three, merger.format('앤트로픽'))) == [], 'one newsroom is one vote'
    assert voices(*[(host, merger.format('스페이스X')) for host in (one, two, three)]) == ['테슬라, 스페이스X와 합병 추진']
    fine = '카카오, 공정위 과징금 {}…매출 1조원'
    assert voices((one, fine.format('100억원')), (two, fine.format('120억원')), (three, fine.format('130억원'))) == [], 'revenue is not the fine'
    for title in ('카카오, 과징금 100억원 부과…매출 1조원', '매출 1조원 카카오, 100억원 과징금', '카카오, 매출 1조원에 과징금 100억원'):
        assert lines(*[title] * 3) in (['카카오, 과징금 100억원'], []), title
    assert lines(*['카카오, 과징금 100억원 부과…매출 1조원'] * 3) == ['카카오, 과징금 100억원']
    assert lines(*['카카오, 매출 1조원에도 과징금'] * 3) == []
    assert lines(*['한화오션, 4724억원 LNG 터미널 수주…이틀 새 3.7조'] * 3) == ['한화오션, LNG 터미널 4724억원 수주'], 'a running total is not this deal'
    made, sent = '포스코퓨처엠, LFP 양극재 양산 시작', '포스코퓨처엠, LFP 양극재 첫 출하'
    assert voices((one, made), (two, sent), (three, sent)) == ['포스코퓨처엠, LFP 양극재 첫 출하']
    assert voices((one, made), (two, made), (three, sent)) == ['포스코퓨처엠, LFP 양극재 양산 시작']
    ship = '한화오션, LNG 운반선 수주'
    assert voices((one, '한화오션, LNG 운반선 3조원 수주'), (one, '한화오션, LNG 운반선 3조원에 수주'), (two, ship), (three, ship)) == [ship]
    import market_news_us as mu

    def english(*titles, seen='2026-12-21T21:30:00+00:00', early='2026-12-21T18:00:00+00:00'):   # the last title is from before the close
        hosts = ('www.cnbc.com', 'www.fool.com', 'www.investors.com', 'seekingalpha.com')
        found = mu.us_stocks([{'seen': seen if i < len(titles) - 1 else early, 'host': hosts[i % 4], 'url': f'https://{hosts[i % 4]}/{i}', 'title': title} for i, title in enumerate(titles)],
                             '2026-12-21T21:00:00+00:00')
        return [item['headline'] for item in found]
    assert english('Stock Market Today, Dec. 4: Nvidia Stock Sinks 8% as SEC Filing Fears Spark a Sell-Off', 'Nvidia shares plunge 8% on report quarterly filing will be further delayed') \
        == ['엔비디아 8%대 하락, 분기 보고서 제출 지연']
    assert english('Dow Rises As Nvidia Stock Falls', 'Nvidia Stock Slumps') == ['엔비디아 하락'], 'the move next to the name, not the index'
    assert english('Micron Stock Jumps', 'Micron Stock Drops') == [], 'no line when newsrooms disagree'
    after = '2026-12-21T22:00:00+00:00'
    assert english('Nvidia stock jumps after earnings', 'Nvidia stock jumps after earnings', early=after) == [], 'an after-close reaction is not the session'
    assert english('Micron Stock Jumps') == [], 'one newsroom without a reason is not enough'
    assert english('Why Is Tesla Stock Down 40% This Year?', 'Tesla Stock Fell 50% in 10 Weeks', 'Tesla shares rise in premarket', 'Could Tesla Stock Jump?') == [], 'not today'
    assert english('Broadcom AI chip revenue hit $22.3 billion, up 245%', 'Oracle Q2 Profit Falls 19%', 'Oracle Q2 Profit Falls 19%') == [], 'revenue is not a share price'
    assert english('Sandisk Surges 12% on Micron Rally After Apple Memory Deal', 'Sandisk Stock Surges') == ['샌디스크 12%대 상승'], 'the deal belongs to Micron'
    deal = ('Micron Stock Jumps On $8.5 Billion Apple Supply Deal', 'Micron Stock Rises')
    assert english(*deal) == ['마이크론 상승, 애플과 계약'] and english(deal[0]) == [], 'one newsroom is never enough'
    # Chris, 2026-12-23: titles that name a company next to a move word but are not its share price that day.
    for wrong in ('Nvidia gains fade in afternoon trading', 'Tesla stock rally stalls', 'Apple drops support for older Macs', 'Google loses EU antitrust appeal', 'Nvidia up next for earnings',
                  'Apple gains users on iOS upgrade', 'Overnight Trading: Nvidia Jumps 4%', "This Week's Losers: Tesla Drops 10%", 'Analysts Predict Apple Falls 15%',
                  'Nvidia falls 8% in extended trading after earnings', 'Tesla stock down 30% YTD', 'Why Sandisk Stock Dropped -- Then Popped -- on Friday',
                  'Nvidia Rallies 3%, Closes Lower', 'Nvidia Shares Fall 5% in Five Days', 'Nvidia Shares Rise 5% Intraday', 'Nvidia Rallies 3%, Erases Gains', 'Nvidia Jumps 3%, Reverses Course', 'Nvidia Stock Loses Steam as AI Rally Cools', 'Apple Stock Up Next for Earnings', 'Q3 Earnings at Apple Jump 15%',
                  'Nvidia Stock Drops 10% for the Week', 'Apple Stock Is Down 15% From Its High', 'Meta Drops 1,000 Contractors', 'Netflix Drops 2 Shows'):
        assert english(wrong, wrong) == [], wrong
    for title, line in (('Intel falls after cutting dividend', '인텔 하락'), ('Nvidia rises on CPI release', '엔비디아 상승'), ('Apple gains on iOS upgrade', '애플 상승'),
                        ('Tesla rises on SpaceX merger talks', '테슬라 상승'), ('AMD falls as Intel reports weak earnings', 'AMD 하락'), ('AMD falls as Rivian reports weak earnings', 'AMD 하락'),
                        ('AMD rises as Nvidia signs AI deal with OpenAI', 'AMD 상승'), ('Intel rises as Broadcom deal talks collapse', '인텔 상승'),
                        ('Apple rises despite halting buyback', '애플 상승'), ('Tesla rises after EU denies approval', '테슬라 상승'),
                        ('Nvidia Falls After Super Micro Delays 10-Q Filing', '엔비디아 하락'), ('Tesla Falls After Rivian Lockup Expiration', '테슬라 하락'), ('AMD Drops After Weak Earnings From Intel', 'AMD 하락'), ('AMD Falls as Weak Earnings Hit Intel', 'AMD 하락'),
                        ('Nvidia Falls After Goldman Downgrades AMD', '엔비디아 하락'), ('Intel Rises on Report of Apple Deal', '인텔 상승'),
                        ('Nvidia Rises on Apple Deal With OpenAI', '엔비디아 상승'), ('Nvidia Falls as China Lifts Export Curbs', '엔비디아 하락'),
                        ('Nvidia Rises on Strong Memory Chip Earnings', '엔비디아 상승'), ('Tesla Falls After SpaceX Lockup Expires', '테슬라 하락'), ('Coinbase Drops After Weak Earnings From JPMorgan', '코인베이스 하락'),
                        ('Coinbase Drops After JPMorgan Reports Weak Q4 Earnings', '코인베이스 하락'), ('Nvidia Rises After JPMorgan Beats Q1 Earnings', '엔비디아 상승'),
                        ('AMD Rises After OpenAI Signs Chip Deal With Nvidia', 'AMD 상승'), ("Nvidia Rises After SoftBank's $5B Oracle Deal", '엔비디아 상승')):
        assert english(title, title) == [line], (title, english(title, title), 'a move without a wrong reason')
    assert all(mu.note(label, sign).endswith('요.') and len(mu.note(label, sign)) <= 60 for sign, label, _ in mu._REASONS) and all(label in mu._BECAUSE for _, label, _ in mu._REASONS)
    with tempfile.TemporaryDirectory() as cache:
        both = snapshot()
        both['signals']['sp500'] = {'status': 'ok', 'value': 1, 'changePct': 1.0, 'dataAsOf': '2026-12-21T21:00:00Z'}
        mixed = mn.build(both, NOW, cache, fetch, lambda stamp: [{'seen': stamp.replace(tzinfo=mn.UTC).isoformat(), 'host': host,
                         'url': f'https://{host}/1', 'title': title} for host, title in zip(('www.cnbc.com', 'www.fool.com'), deal)])
        item = next(item for item in mixed['stocks'] if item['market'] == 'US')
        assert item['links'][0]['lang'] == 'en' and item['note'] == '애플과 계약을 맺었다는 소식에 올랐어요.', item
        for change in (lambda t: t.update(note='x' * 61), lambda t: t['links'][0].update(lang='fr'), lambda t: t.update(headline='마이크론 shares jump on Apple deal'),
                       lambda t: t.update(note='Micron surges on AI demand'), lambda t: t.update(tone=True), lambda t: t.update(tone=-1), lambda t: t['links'][0].update(url='https://evil.example/1')):
            broken = copy.deepcopy(mixed)
            change(next(item for item in broken['stocks'] if item['market'] == 'US'))
            assert refused(broken)
        for change in (lambda r: r['markets'].append(r['markets'][0]), lambda r: r['markets'][0].update(summary='Stocks slide on chip curbs')):
            broken = copy.deepcopy(mixed)
            change(broken)
            assert refused(broken)
        # Codex on #122: the US index block may be missing while the English files are fine.
        with tempfile.TemporaryDirectory() as fresh:
            alone = mn.build(both, NOW, fresh, lambda stamp: day if stamp.hour == 1 and stamp.minute == 0 else None if stamp.day == 21 else [],
                             lambda stamp: [{'seen': stamp.replace(tzinfo=mn.UTC).isoformat(), 'host': host, 'url': f'https://{host}/1', 'title': title}
                                            for host, title in zip(('www.cnbc.com', 'www.fool.com'), deal)])
            assert [b['market'] for b in alone['markets']] == ['KR'] and any(i['market'] == 'US' and i['links'][0].get('lang') == 'en' for i in alone['stocks']), alone
        saved = next((mn.Path(cache) / 'en').glob('*.json'))
        saved.write_text('')
        assert mn.build(both, NOW, cache, fetch, lambda stamp: 1 / 0)['stocks'] is not None and mn.build(both, NOW, cache, fetch, lambda stamp: 1 / 0)['markets'], 'a broken English copy or a crash there never stops the rest'

    class Reply(io.BytesIO):
        def read1(self, size=-1):
            Reply.asked += 1
            raise self.error
    for error in (http.client.IncompleteRead(b''), TimeoutError(), ValueError('x')):
        Reply.error, Reply.asked = error, 0
        assert mn._fetch(datetime(2026, 12, 22), lambda request, timeout: Reply()) is None and Reply.asked == 1, error
    class Drip:
        """A server that keeps sending a little: read() would sit there until the end, read1() returns what has arrived."""
        def __init__(self): self.pieces = 0
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def read1(self, size=-1):
            self.pieces += 1
            time.sleep(0.02)
            return b'x' if self.pieces < 100 else b''
        def read(self, size=-1):
            out = b''
            while part := self.read1():
                out += part
            return out
    drip, limit = Drip(), mn.FILE_SECONDS
    mn.FILE_SECONDS = 0.1
    try:
        assert mn._fetch(datetime(2026, 12, 22), lambda request, timeout: drip) is None and drip.pieces < 30, f'a dripping file is dropped at the limit, not read to its end: {drip.pieces}'
    finally:
        mn.FILE_SECONDS = limit
    asked = []
    with tempfile.TemporaryDirectory() as cache:
        _, files = mn.collect(datetime(2026, 12, 21, 12, tzinfo=timezone.utc), NOW, cache, lambda stamp: asked.append(stamp))
        assert files['missing'] == files['files'] and len(asked) <= files['files'] // 4 + 5, 'a dead source is not asked for every file'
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
