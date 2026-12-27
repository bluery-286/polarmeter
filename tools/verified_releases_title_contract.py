"""Offline regression for verified optional display metadata and previous-link retention."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from html import escape
import display_statistics as ds
import links_slot
import official_news as v3
from verified_releases import collect, title_metadata, retain_on_timeout


def bok(notices, broken=(), **options):
    """The Bank of Korea feed and its pages. Every other source is down. Newest notice first."""
    now = datetime(2026,12,24,3,tzinfo=timezone.utc)
    feed = next(s[2] for s in v3.FEEDS if s[0] == '한국은행')
    link = 'https://www.bok.or.kr' + sorted(v3.BOK_ITEM_PATHS)[0] + '?nttId={}&menuNo=200690'
    pages = {}
    items = ''
    for n, title in enumerate(notices):
        url = link.format(1000 + n)
        items += f'<item><title>{title}</title><link>{escape(url)}</link><pubDate>Wed, 23 Dec 2026 {20-n:02}:00:00 +0900</pubDate></item>'
        pages[url] = '' if n in broken else f'<h2 class="subject">{title}</h2><dd class="date">2026.12.23</dd>'
    pages[feed] = f'<rss><channel>{items}</channel></rss>'
    def fetch(url):
        if url not in pages:
            raise OSError('down')
        return pages[url]
    audit = {}
    group = collect(fetch, lambda: now, audit, **options)['markets']['KR']
    return [int(r['url'].split('nttId=')[1].split('&')[0]) - 1000 for r in group['items']], group, audit['한국은행']


def bis_outage_keeps_the_last_rows():
    def down(name):
        raise OSError('503')
    now = ds.statistics(down)
    assert set(now['rows']) == set(ds.SERIES) and all(r == {'status':'unavailable'} for r in now['rows'].values())
    last = {'status':'ok','series':'WS_CBPOL/D.US','unit':'%','value':4.125,'collected':'2026-12-23T08:18:50+00:00','observed':'2026-12-15'}
    old = {'status':'stale','observed':'2026-12-07','collected':'2026-12-23T08:18:50+00:00'}
    prior = {'statistics': {'schema':'bis-display-v1','rows':{'bis_us_policy_mid':last,'bis_kr_policy':old,'bis_us_cpi_yoy':{'status':'unavailable'},'other':last}}}
    rows = ds.keep_last(ds.statistics(down), prior)['rows']
    assert rows['bis_us_policy_mid'] == last and rows['bis_kr_policy'] == old and set(rows) == set(ds.SERIES)
    assert rows['bis_us_cpi_yoy'] == rows['bis_us_neer_broad'] == {'status':'unavailable'}
    fresh = {'schema':'bis-display-v1','rows':{'bis_us_policy_mid':dict(last,value=4.0),'bis_kr_policy':dict(old,observed='2026-12-14')}}
    assert ds.keep_last(fresh, prior)['rows'] == {'bis_us_policy_mid':dict(last,value=4.0),'bis_kr_policy':dict(old,observed='2026-12-14')}, 'a row that was read now always wins'
    for nothing in (None, {}, {'statistics':None}, {'statistics':{'schema':'x','rows':{'bis_us_policy_mid':last}}}):
        assert ds.keep_last(ds.statistics(down), nothing) == now


def older_release_survives():
    macro = '2026년 {}월 국제수지'
    # Three newer notices that are off topic do not hide the one valid release.
    shown, group, _ = bok(['직원 채용 공고','세미나 일정 공고','청사 방문 공고', macro.format(11)])
    assert shown == [3] and group['status'] == 'fresh' and group['rejected'] == 0, (shown, group)
    # The same when their pages cannot be verified. Those do count as rejected.
    shown, group, _ = bok([macro.format(n) for n in range(1,5)], broken=(0,1,2))
    assert shown == [3] and group['rejected'] == 3, (shown, group)
    # Still three at most, the newest ones, and what did not fit is not a rejection.
    shown, group, stats = bok([macro.format(n) for n in range(1,8)])
    assert shown == [0,1,2] and group['rejected'] == 0 and stats['attempts'] == 3, (shown, group, stats)
    shown, group, stats = bok([macro.format(n) for n in range(1,8)], audit_overflow=True)
    assert shown == [0,1,2] and group['rejected'] == 0 and stats['verifiedBeyondLimit'] == 2, (shown, group, stats)


def quiet_days_keep_the_job_moving():
    # 2026-12-26 14:25Z: the last releases (12-23 13:30Z) left the 72-hour window. The job then stopped every hour,
    # and Treasury yields and BIS rows stopped with it.
    now = datetime.now(timezone.utc)
    stamp = (now - timedelta(hours=3)).isoformat()
    def doc(us='stale', others='empty', items=(), at=stamp):
        def batch(status, rows=()):
            return {'status':status, 'items':list(rows), **({} if status == 'failed' else {'collectedAt':at})}
        return {'schema':'official-news-links-v3', 'markets':{'KR':batch(others), 'US':batch(us, items)},
                'supplement':{k:batch(others) for k in ('EIA','MODS','MOTIR')},
                'statistics':{'rows':{}}, 'treasuryCmt':{'status':'ok'}, 'blsCalculatedCpi':{'status':'unavailable'}}
    assert links_slot.readable(doc()) and links_slot.readable(doc(us='failed', others='unconfirmed'))
    assert not links_slot.readable(doc(us='failed', others='failed')) and not links_slot.readable(doc(us='invalid', others='failed'))

    # The run after an empty file must start too; one that is already done for this slot must not.
    def begin(prior):
        with TemporaryDirectory() as temp, patch.dict(os.environ, GITHUB_EVENT_NAME='schedule', LINKS_ONLY='no', RUNNER_TEMP=temp), \
                patch.object(links_slot, 'head', return_value='base'), \
                patch.object(links_slot, 'git', return_value=json.dumps(prior).encode()):
            found = links_slot.begin(now)
            assert Path(temp, 'links-base').read_text() == 'base'
            return found
    assert begin(doc()) == doc()
    try:
        begin(doc(at=now.isoformat()))
    except SystemExit:
        pass
    else:
        raise AssertionError('a slot that was already read must not run again')

    # A release that is still shown must not be lost to an unreadable source; an expired one is not a loss.
    def release(hours):
        return [{'url':'https://www.bea.gov/news/2026/gdp', 'publishedAt':(now - timedelta(hours=hours)).isoformat()}]
    with patch.dict(os.environ, GITHUB_EVENT_NAME='workflow_dispatch'):
        for status in ('failed', 'invalid', 'unconfirmed'):
            links_slot.preserve(doc(items=release(73)), doc(us=status), {})
            try:
                links_slot.preserve(doc(us='fresh', items=release(71)), doc(us=status), {})
            except ValueError as error:
                assert str(error) == 'lost links'
            else:
                raise AssertionError('a live release was dropped')
    day = (now + timedelta(hours=9)).date()
    assert links_slot.live({'items':[{'releaseDate':day.isoformat()}]}, now)
    assert not links_slot.live({'items':[{'releaseDate':(day - timedelta(days=4)).isoformat()}]}, now)


def main():
    title = 'U.S. International Transactions and Investment Position, 3rd Quarter 2026'
    assert title_metadata('BEA', title, 'accounts') == {'title': title, 'priority': 'context', 'topicDetail': 'accounts'}
    assert title_metadata('BEA', 'GDP, 3rd Quarter 2026', 'growth')['priority'] == 'major'
    assert title_metadata('BEA', 'GDP by County, 2025', 'growth') == {}
    assert title_metadata('한국은행', '공식 제목', 'macro') == {}
    assert title_metadata('MOTIR', '반도체 산업', 'chips') == {}
    assert title_metadata('EIA', '<untrusted>', 'fuel') == {}
    assert title_metadata('MODS', '고용동향', 'jobs') == {'title': '고용동향', 'priority': 'major'}
    old = {'url':'https://mods.go.kr/board.es?mid=a10301010000&act=view&bid=12&list_no=345',
           'topic':'jobs', 'releaseDate':'2026-12-19', 'title':'고용동향', 'priority':'major'}
    baseline = {'supplement': {'MODS': {'status':'verified','collectedAt':'2026-12-19T08:00:00+00:00','items':[old]}, 'MOTIR':{'status':'empty','items':[]}}}
    audit = {'MODS': {'feedTimeout':True}, 'MOTIR':{}}
    def failed():
        return {'supplement': {'MODS': {'status':'failed','items':[]},'MOTIR':{'status':'empty','items':[]}}}
    now = datetime(2026,12,20,8,tzinfo=timezone.utc)
    links = failed()
    assert retain_on_timeout(baseline,links,audit,now) == {'MODS'}
    assert links['supplement']['MODS']['previous']['items'] == [old]
    links = failed()
    escaped = title_metadata('MODS', '고용 &amp;amp; 동향', 'jobs')
    assert escaped['title'] == '고용 &amp; 동향'
    old.update(escaped)
    links = failed()
    assert retain_on_timeout(baseline,links,audit,now) == {'MODS'}
    assert links['supplement']['MODS']['previous']['items'] == [old]
    old['priority'] = 'context'
    links = failed()
    assert not retain_on_timeout(baseline,links,audit,now)
    assert 'previous' not in links['supplement']['MODS']
    older_release_survives()
    bis_outage_keeps_the_last_rows()
    quiet_days_keep_the_job_moving()
    print('PASS verified title metadata, source scope, importance and timeout retention')

if __name__=='__main__':
    main()
