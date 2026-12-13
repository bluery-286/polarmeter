"""2.0.7 (형 12-13 "①+④"): 공개 캐시 뉴스는 연준·한은 보도자료 중 시장에 닿는 발표만, 우리말 제목·왜 영향은 우리가 쓴다."""
from datetime import timedelta

import polarmeter_news_rss_probe as probe

NOW = probe.parse_utc('2026-12-11T05:00:00Z')


def item(source_id, headline, hours_ago=2, url='https://www.federalreserve.gov/newsevents/pressreleases/monetary20261209a.htm'):
    return {'sourceId': source_id, 'headline': headline, 'sourceName': 'X', 'url': url, 'provider': probe.OFFICIAL_RELEASE_PROVIDER,
            'publishedAt': (NOW - timedelta(hours=hours_ago)).isoformat().replace('+00:00', 'Z'), 'licenseNote': 'n'}


def main():
    probe.set_clock(NOW)
    try:
        card, why = probe.official_release_card(item('official:fed:press-all', 'Federal Reserve issues FOMC statement'), 'https://x.test/a')
        assert why == 'PASS' and card['displayHeadline'] == '미 연준, FOMC 금리 결정 발표' and card['originalHeadline']
        assert card['impactTone'] == 'neutral' and card['whyImportant'] and card['provider'] == probe.OFFICIAL_RELEASE_PROVIDER
        for headline in ('Federal Reserve announces College Fed Challenge winners', 'Federal Reserve Board issues enforcement action with former employee'):
            assert probe.official_release_card(item('official:fed:press-all', headline), 'u')[1] == 'OFFICIAL_RELEASE_NOT_MARKET', headline
        card, _ = probe.official_release_card(item('official:bok:press-all', '[보도자료] 2026년 10월 국제수지(잠정)'), 'u')
        assert card['displayHeadline'] == '2026년 10월 국제수지(잠정)' and card['originalHeadline'] is None
        card, _ = probe.official_release_card(item('official:bok:press-all', '2026년 11월 이후 국제금융&middot;외환시장 동향'), 'u')
        assert '·' in card['displayHeadline'] and '&' not in card['displayHeadline']
        assert probe.official_release_card(item('official:bok:press-all', '「화폐사랑 콘텐츠 공모전」 수상작 선정'), 'u')[1] == 'OFFICIAL_RELEASE_NOT_MARKET'
        assert probe.official_release_card(item('official:bok:press-all', '2026년 10월 국제수지', hours_ago=80), 'u')[1] == 'OFFICIAL_RELEASE_STALE'
        assert probe.official_release_card(item('official:bok:press-all', '2026년 10월 국제수지', hours_ago=-2), 'u')[1] == 'OFFICIAL_RELEASE_FUTURE'
        a = probe.news_dedupe_key({'url': 'https://www.bok.or.kr/portal/bbs/B0000502/view.do?nttId=11067682&menuNo=200690', 'headline': 'a'})
        b = probe.news_dedupe_key({'url': 'https://www.bok.or.kr/portal/bbs/B0000502/view.do?nttId=11067672&menuNo=200690', 'headline': 'b'})
        assert a != b, '한은 보도자료가 같은 경로라 중복으로 잘리면 안 됨'
        assert not any('google' in f['url'] or 'yna' in f['url'] for f in probe.DEFAULT_FEEDS)
    finally:
        probe.set_clock(None)
    print('PASS official release news')


if __name__ == '__main__':
    main()
