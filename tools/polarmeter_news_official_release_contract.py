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
        # 2.0.6 이하 앱은 뉴스 3건 미만이면 공개 캐시 전체를 버린다: 72시간 넘은 발표로 3건까지 채운다(대체 감사 12-13).
        bok = 'https://www.bok.or.kr/portal/bbs/B0000502/view.do?nttId={}&menuNo=200690'
        feed = [{'items': [
            item('official:fed:press-all', 'Federal Reserve issues FOMC statement', hours_ago=5),
            item('official:bok:press-all', '2026년 11월 국제수지(잠정)', hours_ago=200, url=bok.format(1)),
            item('official:bok:press-all', '2026년 11월말 외환보유액', hours_ago=300, url=bok.format(2)),
            item('official:bok:press-all', '2026년 10월 금융시장 동향', hours_ago=400, url=bok.format(3)),
            item('official:bok:press-all', '「화폐사랑 콘텐츠 공모전」 수상작 선정', hours_ago=100, url=bok.format(4)),
        ]}]
        selected, _ = probe.normalize_items(feed, 30)
        assert len(selected) == probe.OLD_APP_MIN_NEWS_ITEMS, [s['headline'] for s in selected]
        heads = [s['headline'] for s in selected]
        assert '미 연준, FOMC 금리 결정 발표' in heads and '2026년 10월 금융시장 동향' not in heads, heads
        assert all(s.get('issueClusterKey') and s.get('whyImportant') for s in selected)
        assert not any('공모전' in h for h in heads)
        # 재검토 12-13: 피드가 하나 실패해 모자라도 지난 공개판의 공식 발표로 3건을 채운다. 뉴스 0건이 health를 깨지 않는다.
        import polarmeter_free_cache_worker as worker
        fed_only = [{'items': [item('official:fed:press-all', 'Federal Reserve issues FOMC statement', hours_ago=5)]}]
        one, _ = probe.normalize_items(fed_only, 30)
        assert len(one) == 1
        previous = {'news': {'items': [
            {'headline': '2026년 11월 국제수지(잠정)', 'url': bok.format(11), 'provider': probe.OFFICIAL_RELEASE_PROVIDER, 'publishedAt': '2026-12-01T00:00:00Z'},
            {'headline': '언론 기사', 'url': 'https://news.example/a', 'provider': 'rss', 'publishedAt': '2026-12-10T00:00:00Z'},
            {'headline': '2026년 11월말 외환보유액', 'url': bok.format(12), 'provider': probe.OFFICIAL_RELEASE_PROVIDER, 'publishedAt': '2026-12-03T00:00:00Z'},
            {'headline': '중복', 'url': one[0]['url'], 'provider': probe.OFFICIAL_RELEASE_PROVIDER, 'publishedAt': '2026-12-09T00:00:00Z'},
        ]}}
        snap = {'news': {'items': list(one)}}
        assert worker.pad_official_news_for_old_apps(snap, previous) == 2
        assert [i['headline'] for i in snap['news']['items']][1:] == ['2026년 11월말 외환보유액', '2026년 11월 국제수지(잠정)']
        assert worker.OFFICIAL_RELEASE_PROVIDER == probe.OFFICIAL_RELEASE_PROVIDER
        assert worker.pad_official_news_for_old_apps({'news': {'items': [{}, {}, {}]}}, previous) == 0
        health = worker.public_health({'snapshotStatus': 'partial', 'okNewsCount': 0,
                                       'dataQuality': {'coreCoverageRatio': 0.9, 'displayMode': 'live'}})
        assert health['ok'] is True, '뉴스 0건이어도 health는 ok여야 발행이 이어진다'
    finally:
        probe.set_clock(None)
    print('PASS official release news')


if __name__ == '__main__':
    main()
