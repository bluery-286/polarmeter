#!/usr/bin/env python3
"""2026-12-03 Codex review follow-ups on PR #88 (three P2 findings)."""
from __future__ import annotations

import polarmeter_cache_snapshot as snap
import polarmeter_news_rss_probe as probe

KR = snap.KR_INDEX_NOUN


def check(cond: bool, message: str) -> None:
    if not cond:
        raise SystemExit('FAIL: ' + message)


def main() -> None:
    # 1. A projected percentage is an outlook, not today's wrap.
    for title in ['내년 코스피 10% 상승 전망', '코스피 내년 상단 20% 상승 예상', '증권가 "내년 코스피 15% 상승 가능"']:
        check(probe.kr_wrap_is_outlook(title), f'projected move stays out of the wrap group: {title}')
        check(probe.issue_cluster_key({'headline': title}) != 'issue:kr_market_flow', f'not kr_market_flow: {title}')
    for title in ['내년 수요 기대에 코스피 2% 상승 마감', '내년 실적 기대에 코스피 2% 상승…5300선 회복']:
        check(not probe.kr_wrap_is_outlook(title), f'realized move stays in the wrap group: {title}')

    # 2. One flat index does not hide the other index's move.
    check(snap.news_index_direction(KR, '코스피는 보합, 코스닥 3% 하락') == 'down', 'flat KOSPI, falling KOSDAQ')
    check(snap.news_index_direction(KR, '코스닥 보합…코스피 2% 상승') == 'up', 'flat KOSDAQ, rising KOSPI')
    check(snap.news_index_direction(KR, '코스피 보합 속 삼성전자 5% 상승') is None, 'a stock move is still not the index')
    check(snap.news_index_direction(KR, '코스피는 보합, 삼성전자 5% 상승') is None, 'flat KOSPI clause still drops')

    # 3. Quarter-hour big-move checks build only when the cache is due within 5 minutes.
    workflow = open('.github/workflows/polarmeter-cache-pages.yml', encoding='utf-8').read()
    guard = workflow[workflow.index('big_move_schedules = {'):workflow.index('macro_watch_schedules = {')]
    check("'12,27,42,57 0-6 * * 1-5'" in guard and "'12,27,42,57 13-20 * * 1-5'" in guard, 'both quarter-hour crons')
    check('threshold = 5.0' in guard, 'big-move checks use the 5-minute lead')
    check("MIN_MINUTES_BEFORE_NEXT_REFRESH: '15'" in workflow, 'other schedules keep the 15-minute lead')
    checks = open('.github/workflows/polarmeter-checks.yml', encoding='utf-8').read()
    check('polarmeter_codex_review_20261203_contract.py' in checks, 'this contract runs in CI')
    print('ok codex review 2026-12-03')


if __name__ == '__main__':
    main()
