#!/usr/bin/env python3
"""2026-12-01 Codex review follow-ups (#76 aside, #78, #83, #87)."""
from __future__ import annotations

import re
from datetime import datetime, timezone

import polarmeter_cache_snapshot as snap
import polarmeter_evening_brief as evening
import polarmeter_free_cache_worker as worker
import polarmeter_news_rss_probe as probe

NOT_TODAY = re.compile(snap.INDEX_MOVE_NOT_TODAY)
KR = snap.KR_INDEX_NOUN


def check(cond: bool, message: str) -> None:
    if not cond:
        raise SystemExit('FAIL: ' + message)


def main() -> None:
    # #87-1: speculative endings are not today's move.
    for title in ['코스피 5,000선 무너질까', '코스닥 900선 깨질까', '코스피 급락할 수도']:
        check(bool(NOT_TODAY.search(title)), f'speculative headline must be excluded: {title}')
    for title in ['코스닥까지 3% 급락', '코스피 3% 급락, 2600선 붕괴', "코스피, 외국인 ‘사자’에 2%대 상승…SK하닉 5%↑"]:
        check(not NOT_TODAY.search(title), f'realized move must stay: {title}')

    # #87-2: a constituent's move does not set the index direction.
    check(snap.news_index_direction(KR, '코스피 보합 속 삼성전자 5% 상승') is None, 'flat KOSPI with a rising stock')
    check(snap.news_index_direction(KR, '코스피는 보합, 삼성전자 5% 상승') is None, 'flat KOSPI clause')
    check(snap.news_index_direction(KR, '코스피 하락에도 삼성전자 5% 상승') == 'down', 'contrast clause keeps the index move')
    check(snap.news_index_direction(KR, "코스피, 외국인 ‘사자’에 2%대 상승…SK하닉 5%↑") == 'up', 'wrap headline stays up')
    check(snap.news_index_direction(KR, '코스피 5300선 회복') == 'up', 'recovery stays up')

    # #87-3: an outlook word does not pull a realized wrap out of the KOSPI wrap group.
    check(not probe.kr_wrap_is_outlook('내년 수요 기대에 코스피 2% 상승 마감'), 'realized wrap citing next year')
    check(probe.issue_cluster_key({'headline': '내년 수요 기대에 코스피 2% 상승 마감'}) == 'issue:kr_market_flow',
          'realized wrap joins kr_market_flow')
    check(probe.kr_wrap_is_outlook("하나증권 '반도체株 내년 1분기까지 반등…코스피 상단 8500'"), 'house outlook stays out')

    # #78: numeric-string changePct counts toward the big-move refresh.
    check(worker.big_move_pct('2.31') == 2.31, 'numeric string')
    check(worker.big_move_pct('-3') == -3.0, 'negative numeric string')
    for bad in [True, None, 'nan', 'inf', 'abc', '']:
        check(worker.big_move_pct(bad) is None, f'invalid changePct: {bad!r}')
    generated = datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc)  # 11:00 KST, KR open
    snapshot = {'generatedAt': generated.isoformat().replace('+00:00', 'Z'),
                'signals': {key: {'changePct': '0.1'} for keys in worker.OPEN_INDEX_KEYS.values() for key in keys}}
    check(not worker.open_market_big_move(snapshot, generated), 'small string moves are not big')
    snapshot['signals'][worker.OPEN_INDEX_KEYS['KR'][0]] = {'changePct': '2.4'}
    check(worker.open_market_big_move(snapshot, generated), 'string +2.4% on an open KR index is a big move')
    workflow = open('.github/workflows/polarmeter-cache-pages.yml', encoding='utf-8').read()
    check("'12,27,42,57 0-6 * * 1-5'" in workflow and "'12,27,42,57 13-20 * * 1-5'" in workflow,
          'quarter-hour checks exist for the 15-minute big-move TTL')

    # #83: the after-holiday note says the quote was unavailable, not that futures are paused.
    copy = evening.after_holiday_copy({'prevSession': '2026-11-26', 'targetSession': '2026-11-28'})
    check('멈춰' not in copy['note']['ko'] and 'paused' not in copy['note']['en'], 'no claim that futures are paused')
    check('받지 못' in copy['note']['ko'], 'quote unavailable wording')
    print('ok codex review 2026-12-01')


if __name__ == '__main__':
    main()
