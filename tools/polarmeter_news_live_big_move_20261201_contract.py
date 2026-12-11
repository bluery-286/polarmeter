#!/usr/bin/env python3
"""2026-12-01 12:25 KST: KOSPI +3.2%, but the top three news cards were Iran oil, WTI and the US close.

The KOSPI rally reports named no "급등" and no "2.x% 상승", so they stayed STANDARD under three critical
cards. The snapshot now reads the live index: a 2%+ move with no same-direction story in the top three
lifts the freshest same-direction report of that market to the top.
"""
from __future__ import annotations

import copy
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from polarmeter_cache_snapshot import lift_news_for_live_big_move  # noqa: E402

NOW = datetime(2026, 12, 1, 3, 25, tzinfo=timezone.utc)


def card(head: str, at: str, issue: str | None = None, critical: bool = False) -> dict:
    return {'headline': head, 'displayHeadline': head, 'publishedAt': at, 'issueClusterKey': issue,
            'critical': critical, 'criticalReason': 'critical_keyword' if critical else None,
            'priorityTier': 'CRITICAL' if critical else 'STANDARD'}


ITEMS = [
    card('중동 긴장은 유가와 대표 지수 반응 확인', '2026-12-01T02:31:00Z', 'issue:iran_oil_risk', True),
    card('WTI, 11월 21% 하락…중동 원유 수출 지속 영향', '2026-11-30T23:41:00Z', 'issue:oil_price_move', True),
    card('뉴욕증시, AI주 강세 앤트로픽 급등·나스닥 1.45%↑', '2026-11-30T22:29:00Z', 'issue:us_index_market_wrap', True),
    card('코스피, 반도체 투톱 훈풍에 5370선…SK하이닉스 130만원 돌파(종합)', '2026-12-01T02:50:00Z', 'issue:kr_market_flow'),
    card('코스피, 장중 상승폭 확대해 2%대 강세…5,300대 회복', '2026-12-01T02:25:00Z', 'issue:kr_market_flow'),
    card("잔인했던 11월 코스피…12월에 '산타 랠리' 올까?", '2026-12-01T02:08:00Z'),
    card('코스피 상승 마감', '2026-11-30T06:40:00Z', 'issue:kr_market_flow'),
]


def signals(kospi: float, kosdaq: float = 1.0, sp: float = 0.3, nq: float = 1.45) -> dict:
    return {key: {'status': 'ok', 'changePct': pct}
            for key, pct in (('kospi', kospi), ('kosdaq', kosdaq), ('sp500', sp), ('nasdaq100', nq))}


def run(sig: dict, items: list | None = None) -> tuple[int, list]:
    news = {'items': copy.deepcopy(items if items is not None else ITEMS)}
    return lift_news_for_live_big_move(news, sig, NOW), news['items']


def main() -> int:
    failures: list[str] = []
    count, items = run(signals(3.2))
    if count != 1 or not items[0]['headline'].startswith('코스피, 장중 상승폭') or items[0]['criticalReason'] != 'large_market_move':
        failures.append(f'KOSPI +3.2% should lift the same-direction KOSPI report: {count} {items[0]["headline"]}')
    if len(items) != len(ITEMS):
        failures.append('lifting must not drop cards')
    count, _ = run(signals(0.9))
    if count:
        failures.append('a quiet day must not reorder')
    count, items = run(signals(-3.0))
    if count:
        failures.append(f'a KOSPI fall must not lift a rally report: {items[0]["headline"]}')
    count, items = run(signals(3.2))
    again, _ = run(signals(3.2), items)
    if again:
        failures.append('already covered top three must not be reordered again')
    stale = ITEMS[:3] + [ITEMS[6]]
    count, _ = run(signals(3.2), stale)
    if count:
        failures.append('a report older than 6 hours must not be lifted')
    count, items = run(signals(0.2, sp=-2.4, nq=-3.1), ITEMS[:2] + [
        card('나스닥 3% 급락…AI주 투매', '2026-12-01T00:10:00Z', 'issue:us_index_market_wrap'),
        card('국제유가 하락', '2026-12-01T00:00:00Z'),
    ] + [card('뉴욕증시 하락 마감, 나스닥 3.1%↓', '2026-12-01T01:00:00Z', 'issue:us_index_market_wrap')])
    if count:
        failures.append('a same-direction US story already in the top three covers the move')
    # Codex review on #84: split pair, shared story, tomorrow forecast.
    split = ITEMS[:3] + [card('코스피 급락…외국인 매도', '2026-12-01T02:40:00Z', 'issue:kr_market_flow')]
    count, _ = run(signals(3.2, kosdaq=-4.0), split)
    if count:
        failures.append('KOSPI +3.2% / KOSDAQ -4.0% must not lift a story by one direction word')
    both = ITEMS[:3] + [card('코스피·나스닥 동반 급등', '2026-12-01T02:40:00Z')]
    count, items = run(signals(3.2, nq=3.0), both)
    if count != 1 or sum(1 for item in items if item['headline'] == '코스피·나스닥 동반 급등') != 1:
        failures.append(f'a story naming both markets is lifted once: {count}')
    forecast = ITEMS[:3] + [card('코스피, 내일 상승할 듯', '2026-12-01T02:40:00Z')]
    count, _ = run(signals(3.2), forecast)
    if count:
        failures.append('a tomorrow forecast is not a report of the live move')
    recover = ITEMS[:3] + [card('[마켓펄스] 돌아온 외인 수급에 코스피 5300선 회복', '2026-12-01T01:09:00Z', 'issue:kr_market_flow')]
    count, items = run(signals(2.2), recover)
    if count != 1 or '5300선 회복' not in items[0]['headline']:
        failures.append('"5300선 회복" reports the rise and is lifted on a +2.2% day')
    fading = ITEMS[:3] + [card('코스피, 5300선 회복 후 상승폭 축소…외국인 818억 순매수', '2026-12-01T00:48:00Z', 'issue:kr_market_flow'),
                          card('코스피, 외국인 ‘사자’에 2%대 상승…SK하닉 5%↑', '2026-12-01T03:12:00Z', 'issue:kr_market_flow')]
    count, items = run(signals(2.2), fading)
    if count != 1 or '사자' not in items[0]['headline']:
        failures.append(f'the fresh 2% rise report leads, not a fading one: {items[0]["headline"]}')
    # 2026-12-11 12:09 KST: KOSPI -4.6%, the 4.41% crash report sat 6th under three oil cards.
    reason = [card('미국 해군의 봉쇄는 이란의 석유 수입을 350억 달러 이상 삭감했습니다.', '2026-12-01T00:13:00Z', None, True),
              card('호르무즈 해협 유조선 공격에 원유 수송망 흔들…국제유가 공급 불안 재점화', '2026-12-01T01:40:00Z', None, True),
              card('"변화하는 공급망 질서, 해운 빅사이클"...공급망 쇼티지는 계속된다', '2026-12-01T02:12:00Z', None, True),
              card('국제유가, 혼조 마감.. 중동 유조선 피격 우려 속 공급과잉 부담', '2026-11-30T23:25:00Z'),
              card('코스피, 美 AI 자금난·추가 긴축 우려에 4.41% 급락...5100선 위협', '2026-12-01T02:42:00Z')]
    count, items = run(signals(-4.3, kosdaq=-2.6), reason)
    if count != 1 or '4.41% 급락' not in items[0]['headline']:
        failures.append(f'a long-reason "4.41% 급락" KOSPI report leads on a -4.3% day: {items[0]["headline"]}')
    count, _ = run(signals(4.3, kosdaq=2.6), reason)
    if count:
        failures.append('a crash report must not be lifted on a rally day')
    if failures:
        print('FAIL', *failures, sep='\n- ')
        return 1
    print('PASS live big-move news lift')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
