#!/usr/bin/env python3
"""Offline contract: generated Korean lines keep source facts; critical stays rare."""
from __future__ import annotations

from datetime import datetime, timezone

from polarmeter_news_rss_probe import (
    CRITICAL_ITEM_LIMIT,
    cap_critical_items,
    collapse_near_duplicate_headlines,
    koreanize_english_headline,
    normalize_items,
    refine_selection_quality,
    set_clock,
    source_name_is_ko_or_en,
    strip_headline_tail,
    translation_keeps_direction_place_and_event,
)


def keeps(source: str, source_name: str = '') -> bool:
    translated = koreanize_english_headline(source)
    return bool(translated) and translation_keeps_direction_place_and_event(source, translated, source_name)


def main() -> None:
    # 2026-11-03 live cards whose generated line reversed, relocated or invented the event.
    assert not keeps('India bonds end tad higher on softer oil', 'Business Recorder')
    assert not keeps('Year-end inflation challenges as CPI rises 4.57 per cent in 10 months', 'vietnamnews.vn')
    assert not keeps('Felix Nikolas Prehn: The Prehn Institute on cash savings and the CPI', 'USA Today')
    assert not keeps('Syria says it foiled Hezbollah-linked plot to attack Homs oil refinery', 'Türkiye Today')
    assert not keeps('Saudi Aramco Profit Jumps Despite Damaging Attacks on Pipelines and Refineries', 'NYT')
    # Faithful summaries stay.
    assert keeps('Flames at Russian oil refinery following Ukrainian drone attack', 'Fakti')
    assert keeps('Stock Market Today: Dow Slides On Election Day; Apple, Palantir Dive On Earnings', 'Yahoo Finance RSS')
    assert keeps('Oil rises as Iran rules out sanctions relief', 'Reuters')

    assert strip_headline_tail('이란 대통령 "조건 맞으면 해협 재개방" - 머니투데이', '머니투데이') == '이란 대통령 "조건 맞으면 해협 재개방"'
    assert strip_headline_tail('미국, 게슘섬 타격…방어 조치 : 국제', '재경일보') == '미국, 게슘섬 타격…방어 조치'

    base = {'critical': True, 'priorityTier': 'CRITICAL', 'qualityScore': 0.9, 'publishedAt': '2026-11-03T10:00:00Z'}
    off_topic = refine_selection_quality({**base, 'headline': '"러, 외국인에 일자리 준다 속여 전쟁 투입...식별번호 문신도"', 'sourceName': 'YTN'})
    assert off_topic['critical'] is False and off_topic['selectionNote'] == 'no_market_link'
    promo = refine_selection_quality({**base, 'headline': '나스닥 -5.3% 하락 속, 이 AI 전략들은 +9.3% 급등', 'sourceName': 'Investing.com 한국어'})
    assert promo['critical'] is False and promo['selectionNote'] == 'promotional_headline'
    low_trust = refine_selection_quality({**base, 'headline': '이란은 이틀 안에 호르무즈 해협을 재개방할 것을 제안했다.', 'sourceName': 'Vietnam.vn'})
    assert low_trust['critical'] is False and low_trust['qualityScore'] < 0.9
    market = refine_selection_quality({**base, 'headline': "'AI 거품론'에 발목 잡힌 증시…코스피 3%대 급락", 'sourceName': '연합뉴스TV'})
    assert market['critical'] is True

    many = [{**base, 'headline': f'코스피 급락 사례 {index}'} for index in range(CRITICAL_ITEM_LIMIT + 4)]
    capped = cap_critical_items(many, CRITICAL_ITEM_LIMIT)
    assert len(capped) == len(many) and sum(item['critical'] for item in capped) == CRITICAL_ITEM_LIMIT

    same = {**base, 'critical': False}
    reports = [
        {**same, 'headline': '한은 기준금리 동결 결정 물가 경기 부담 함께 고려', 'sourceName': 'A'},
        {**same, 'headline': '한은 기준금리 동결 결정…물가 경기 부담 함께 고려했다', 'sourceName': 'B'},
        {**same, 'headline': '한은 기준금리 0.25%p 인상 결정 물가 경기 부담 고려', 'sourceName': 'C'},
    ]
    kept, dropped = collapse_near_duplicate_headlines(reports)
    assert dropped == 1 and len(kept) == 2 and kept[0]['relatedReportCount'] == 2, kept
    # Opposite direction or a different trading stage is a new update, not a corroborating report.
    stages = [
        {**same, 'headline': '코스피 상승 출발 외국인 수급 반도체 중심 증시 흐름 주목', 'sourceName': 'A'},
        {**same, 'headline': '코스피 하락 마감 외국인 수급 반도체 중심 증시 흐름 주목', 'sourceName': 'B'},
        {**same, 'headline': '코스피 상승 마감 외국인 수급 반도체 중심 증시 흐름 주목', 'sourceName': 'C'},
    ]
    kept, dropped = collapse_near_duplicate_headlines(stages)
    assert dropped == 0 and len(kept) == 3, kept
    # News 12-04 (마스): one IBK view in 이데일리 and 한국경제, one 310억 달러 refund suit, one 16조원 index inclusion.
    copies = [
        ({**same, 'headline': '"12월 FOMC 25bp 인상은 선반영…점도표 매파적 여부 관건"- IBK', 'sourceName': '이데일리'},
         {**same, 'headline': '"FOMC 금리 인상은 선반영…관건은 내년 점도표"-IBK', 'sourceName': '한국경제'}),
        ({**same, 'headline': "美트럼프 행정부 보복관세, '310억 달러' 환급 요구 집단소송 직면", 'sourceName': '더구루'},
         {**same, 'headline': '트럼프 10% 글로벌 관세 환급 집단소송…310억달러 규모', 'sourceName': '이데일리'}),
        ({**same, 'headline': '앤트로픽, 21일 나스닥100 편입…"패시브 펀드 수요 16조원"', 'sourceName': '매일경제'},
         {**same, 'headline': '앤스로픽, 상장 한 달 만에 나스닥100…"16조원 매수 수요"', 'sourceName': '마켓인'}),
    ]
    for first, second in copies:
        kept, dropped = collapse_near_duplicate_headlines([first, second])
        assert dropped == 1 and len(kept) == 1 and kept[0]['relatedReportCount'] == 2, (first['headline'], kept)
    different = [
        # Two houses' views on the same meeting are two views.
        ({**same, 'headline': '"금리 인상은 선반영…관건은 점도표"- IBK', 'sourceName': 'A'},
         {**same, 'headline': '"금리 인하 신중…관건은 점도표"- 하나증권', 'sourceName': 'B'}),
        # A shared bare "2%" is not one event; a different amount is a different update.
        ({**same, 'headline': '코스피 2% 상승 마감…외국인 순매수', 'sourceName': 'A'},
         {**same, 'headline': '코스피 2% 상승 마감…기관 순매도', 'sourceName': 'B'}),
        ({**same, 'headline': '관세 환급 집단소송 310억 달러 규모 트럼프', 'sourceName': 'A'},
         {**same, 'headline': '관세 환급 집단소송 500억 달러 규모 트럼프', 'sourceName': 'B'}),
        # The same house quoting a different figure is a new call.
        ({**same, 'headline': '"12월 25bp 인상 선반영…점도표 관건"- IBK', 'sourceName': 'A'},
         {**same, 'headline': '"12월 50bp 인상 선반영…점도표 관건"- IBK', 'sourceName': 'B'}),
        # Codex 12-04: the same figure on two markets is two updates.
        ({**same, 'headline': '코스피 0.67% 상승…반도체주 외국인 순매수 확대', 'sourceName': 'A'},
         {**same, 'headline': '코스닥 0.67% 상승…반도체주 외국인 순매수 확대', 'sourceName': 'B'}),
        # Codex 12-04: the same house's call for a different meeting date is a new call.
        ({**same, 'headline': '"12월 10일 FOMC 25bp 인상 선반영…점도표 관건"- IBK', 'sourceName': 'A'},
         {**same, 'headline': '"12월 17일 FOMC 25bp 인상 선반영…점도표 관건"- IBK', 'sourceName': 'B'}),
    ]
    for first, second in different:
        kept, dropped = collapse_near_duplicate_headlines([first, second])
        assert dropped == 0 and len(kept) == 2, (first['headline'], kept)

    # News 12-04 (마스): an Arabic outlet name turned the card's source line right-to-left.
    for name in ['شبكة تواصل الإخبارية', 'РИА Новости', '日本経済新聞', 'ข่าวหุ้น', '\u202eBloomberg', 'Reuters\u2067', 'Yonhap\u200f']:
        assert not source_name_is_ko_or_en(name), name
    for name in ['한국경제', 'Bloomberg.com', 'news.sbs.co.kr', 'Le Monde', 'MTN 머니투데이방송', '美 경제신문', '']:
        assert source_name_is_ko_or_en(name), name
    set_clock(datetime(2026, 12, 4, 1, 0, tzinfo=timezone.utc))
    try:
        oil = '호르무즈 유조선 피격에 유가 상승…WTI 0.67% 오른 86.99달러'
        feed = [{'label': 'fixture', 'items': [
            {'headline': oil, 'url': 'https://example.com/ar', 'sourceName': 'شبكة تواصل الإخبارية', 'publishedAt': '2026-12-04T00:40:01Z'},
            {'headline': oil, 'url': 'https://example.com/ko', 'sourceName': '연합뉴스', 'publishedAt': '2026-12-04T00:40:01Z'},
        ]}]
        items, diagnostics = normalize_items(feed, 30)
        assert [item['sourceName'] for item in items] == ['연합뉴스'], items
        assert diagnostics['filteredReasons'].get('NON_KO_EN_SOURCE_NAME') == 1, diagnostics
    finally:
        set_clock(None)
    print('PASS news selection quality: source-faithful translations, rare critical badge, one card per report')


if __name__ == '__main__':
    main()
