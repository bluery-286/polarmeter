#!/usr/bin/env python3
"""2026-12-01: "[뉴욕증시] AI주 반등에도…나스닥 지난달 3.77% 하락" was a top-three large_market_move card on a quiet
day. A month's or a week's tally is not today's big move; today's moves stay critical."""
from __future__ import annotations

import polarmeter_news_rss_probe as probe

NOT_TODAY = [
    '[뉴욕증시] AI주 반등에도…나스닥 지난달 3.77% 하락',
    '코스피, 11월 한 달 5.2% 하락',
    '코스닥 이번 주 4% 상승',
    '나스닥 3거래일 연속 2.5% 넘게 하락',
    'Nasdaq drops 4% for the month',
    'S&P 500 falls 3% in November',
    '“미국 기술주 훈풍에 외국인·개인 동반 매수”…코스피 1.25% 상승, 5300선 공방',
    'Nasdaq jumps 1.5% as chips rally',
    '나스닥 0.35% 하락',
    '나스닥 지난달 급락',
    '코스피 이번 달 폭락',
    'Nvidia stock falls 15% in November',
]
TODAY = [
    '나스닥 3.2% 급등 마감',
    '코스피 3% 상승…외국인 순매수',
    '코스피 2.5% 하락 출발',
    'Nasdaq surges 3% on Nvidia',
    '코스피 2.15% 상승 마감',
    '나스닥 12% 폭락',
    '코스피 오늘 3% 상승, 11월 중 최대 상승폭',
    'Nasdaq jumps 3% today, its best daily gain in November',
]


def main() -> int:
    failures = []
    for head in NOT_TODAY:
        if probe.critical_market_event(head)[1] == 'large_market_move':
            failures.append(f'tally marked as today big move: {head}')
    for head in TODAY:
        if probe.critical_market_event(head) != (True, 'large_market_move'):
            failures.append(f'today big move lost: {head} -> {probe.critical_market_event(head)}')
    outlook = '하나증권 “반도체株 내년 1분기까지 반등…코스피 상단 8500”'
    if probe.issue_cluster_key({'headline': outlook, 'displayHeadline': outlook, 'sourceName': '', 'publishedAt': '2026-12-01T04:38:00Z'}) == 'issue:kr_market_flow':
        failures.append('a house outlook must not take the KOSPI wrap slot')
    hynix = '코스피, 외국인 ‘사자’에 2%대 상승…SK하닉 5%↑'
    if probe.looks_suspicious_headline(hynix, {'kospi': 5300, 'kosdaq': 740, 'kospi_pct': 2.2, 'kosdaq_pct': 0.7}):
        failures.append('a stock move after "…" is not a KOSPI 5% claim')
    if not probe.looks_suspicious_headline('코스피 7% 폭등', {'kospi': 5300, 'kosdaq': 740, 'kospi_pct': 0.5, 'kosdaq_pct': 0.2}):
        failures.append('an unbacked KOSPI 7% claim stays suspicious')
    if failures:
        print('FAIL', *failures, sep='\n- ')
        return 1
    print('PASS monthly tally is not a big move')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
