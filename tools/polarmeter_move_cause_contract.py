#!/usr/bin/env python3
"""moveCause (2026-12-04 형 "급변이 있을때 이유를 달아줘야"): the cause headlines name, only on big-move days."""
from __future__ import annotations

import copy
from datetime import datetime, timezone

import polarmeter_free_cache_worker as worker
import polarmeter_move_cause as mc

NOW = datetime(2026, 12, 4, 6, 52, tzinfo=timezone.utc)   # 15:52 KST, after the 5% fall


def signal(pct, as_of='2026-12-04T06:30:30Z', status='ok'):
    return {'status': status, 'changePct': pct, 'dataAsOf': as_of}


def item(headline, published, url, related=None):
    out = {'headline': headline, 'displayHeadline': headline, 'sourceName': 'QA', 'publishedAt': published, 'url': url}
    if related:
        out['relatedReports'] = related
    return out


def snapshot(kospi=-5.01, kosdaq=-5.9, items=None, sp=0.04, nq=0.88):
    return {
        'signals': {'kospi': signal(kospi), 'kosdaq': signal(kosdaq),
                    'sp500': signal(sp, '2026-12-03T21:00:00Z'), 'nasdaq100': signal(nq, '2026-12-03T21:00:00Z')},
        'news': {'items': items if items is not None else [
            item('미·이란 교전 ‘최고조’ 치닫는데…민주당, 전쟁 예산 차단 놓고 고심', '2026-12-03T10:40:00Z', 'https://e.x/iran'),
            item('코스피, 7거래일 연속 상승…5,600선 탈환', '2026-12-04T01:21:00Z', 'https://e.x/up'),
            item('코스닥 이어 코스피도 급락… 매도 사이드카 발동', '2026-12-04T05:59:00Z', 'https://e.x/sidecar'),
            item('오픈AI발 충격에 코스피 5% 급락...5300선 내줘 [마감시황]', '2026-12-04T06:39:07Z', 'https://e.x/close', related=[
                {'headline': "'오픈AI 쇼크' 韓증시 덮쳤다…코스피·코스닥 매도사이드카 발동", 'sourceName': '뉴시스',
                 'publishedAt': '2026-12-04T06:02:00Z', 'url': 'https://e.x/newsis'},
                {'headline': "'오픈AI' 매출 부진 소식에…잘 나가던 코스피, 하락 전환", 'sourceName': '마켓인',
                 'publishedAt': '2026-12-04T04:31:00Z', 'url': 'https://e.x/turn'}]),
            item('어제 코스피 2% 급락', '2026-12-03T06:40:00Z', 'https://e.x/yesterday'),
        ]},
    }


def main() -> None:
    # 1. The 12-04 day: the cause named in headlines, reports naming it first, nothing older than the session.
    block = mc.build_move_cause(snapshot(), NOW)
    mc.assert_public_move_cause(block)
    kr = block['items'][0]
    assert len(block['items']) == 1 and kr['market'] == 'KR' and kr['direction'] == 'down', block
    assert kr['cause']['ko'] == '오픈AI발 충격' and kr['cause']['reportCount'] == 3, kr['cause']
    assert kr['title']['ko'] == '오픈AI발 충격에 크게 내린 날이에요', kr['title']
    urls = [report['url'] for report in kr['reports']]
    assert urls == ['https://e.x/close', 'https://e.x/newsis', 'https://e.x/turn'], urls   # cause-naming, newest first
    assert 'https://e.x/iran' not in urls and 'https://e.x/up' not in urls and 'https://e.x/yesterday' not in urls
    assert kr['reportCount'] == 4 and kr['moveText']['ko'] == '코스피 −5.0% · 코스닥 −5.9%', kr

    # 2. A headline without a cause phrase: the reports still show, no cause is invented.
    plain = mc.build_move_cause(snapshot(items=[item('코스닥 이어 코스피도 급락… 매도 사이드카 발동', '2026-12-04T05:59:00Z',
                                                       'https://e.x/sidecar')]), NOW)['items'][0]
    assert plain['cause'] is None and plain['title']['ko'] == '크게 내린 날이에요' and len(plain['reports']) == 1, plain

    # 3. No same-direction report of the session: no block (the up morning report and yesterday's fall do not count).
    assert mc.build_move_cause(snapshot(items=[item('코스피, 7거래일 연속 상승…5,600선 탈환', '2026-12-04T01:21:00Z', 'https://e.x/up'),
                                                item('어제 코스피 2% 급락', '2026-12-03T06:40:00Z', 'https://e.x/y')]), NOW) is None

    # 4. Ordinary day and split indices: no block.
    assert mc.build_move_cause(snapshot(kospi=-1.2, kosdaq=-1.5), NOW) is None
    assert mc.build_move_cause(snapshot(kospi=3.1, kosdaq=-2.0), NOW) is None

    # 5. A US big move: a Korean wrap naming the cause.
    us_now = datetime(2026, 12, 4, 21, 30, tzinfo=timezone.utc)
    us = mc.build_move_cause({
        'signals': {'kospi': signal(0.2), 'kosdaq': signal(0.1),
                    'sp500': signal(-3.2, '2026-12-04T21:00:00Z'), 'nasdaq100': signal(-4.1, '2026-12-04T21:00:00Z')},
        'news': {'items': [item('엔비디아 실적 쇼크에 나스닥 4% 급락…S&P500도 3% 하락', '2026-12-04T21:10:00Z', 'https://e.x/nv')]},
    }, us_now)
    assert [entry['market'] for entry in us['items']] == ['US'] and us['items'][0]['cause']['ko'] == '엔비디아 실적 쇼크', us

    # 6. Cause phrases: who traded, the move itself and day names are not causes.
    assert mc.cause_phrases('외국인 매도 폭탄에 코스피 급락') == []
    assert mc.cause_phrases('검은 금요일 공포에 코스피 급락') == []
    assert mc.cause_phrases('관세 공포에 코스피 3% 급락') == [('관세', '관세 공포')]
    assert mc.cause_phrases("'상승 출발' 코스피, 'AI 수익성 우려' 재차 불거지자 5% 급락") == [('ai', 'AI 수익성 우려')]

    # 6b. Codex #98: generic first words keep causes apart; an over-long phrase is skipped, not the block;
    #     a card and its related report with one URL count once.
    keys = {mc.cause_phrases('미국 금리 우려에 코스피 급락')[0][0], mc.cause_phrases('미국 셧다운 공포에 코스피 급락')[0][0]}
    assert len(keys) == 2, keys
    assert mc.cause_phrases('중동 지역 공급망 불안 장기화 우려에 코스피 급락') == []
    long_day = mc.build_move_cause(snapshot(items=[item('중동 지역 공급망 불안 장기화 우려에 코스피 급락', '2026-12-04T05:59:00Z',
                                                         'https://e.x/long')]), NOW)
    mc.assert_public_move_cause(long_day)
    assert long_day['items'][0]['cause'] is None and long_day['items'][0]['reports'][0]['url'] == 'https://e.x/long', long_day
    dup = mc.build_move_cause(snapshot(items=[
        item('관세 공포에 코스피 3% 급락', '2026-12-04T05:00:00Z', 'https://e.x/a', related=[
            {'headline': '관세 공포에 코스피 3% 급락', 'sourceName': 'QA', 'publishedAt': '2026-12-04T05:00:00Z', 'url': 'https://e.x/a'}]),
        item('오픈AI발 충격에 코스피 급락', '2026-12-04T05:10:00Z', 'https://e.x/b'),
        item("'오픈AI 쇼크' 코스피 급락", '2026-12-04T05:20:00Z', 'https://e.x/c')]), NOW)['items'][0]
    assert dup['reportCount'] == 3 and dup['cause']['key'] == '오픈ai' and dup['cause']['reportCount'] == 2, dup

    # 7. Never raises; a quiet day publishes None; the public payload carries the block.
    assert mc.apply_move_cause({'signals': 5, 'news': []}, NOW)['moveCause'] is None
    assert mc.apply_move_cause(snapshot(kospi=0.3, kosdaq=0.2), NOW)['moveCause'] is None
    published = mc.apply_move_cause(copy.deepcopy(snapshot()), NOW)
    public = worker.sanitize_public_snapshot({**published, 'generatedAt': '2026-12-04T06:51:57Z'})
    assert public['moveCause'] == published['moveCause'], 'public payload keeps moveCause'
    mc.assert_public_move_cause(None)
    print('PASS move cause: 12-04 OpenAI fall, no invented cause, session-only reports, quiet/split days, US move, public payload')


if __name__ == '__main__':
    main()
