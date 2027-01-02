"""Offline regression for verified optional display metadata and previous-link retention."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from html import escape
from http.client import RemoteDisconnected
import ssl
from urllib.error import HTTPError, URLError
import display_statistics as ds
import links_slot
import official_cards
import official_news as v3
import verified_releases as vr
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
    def begin(prior, at=now):
        with TemporaryDirectory() as temp, patch.dict(os.environ, GITHUB_EVENT_NAME='schedule', LINKS_ONLY='no', RUNNER_TEMP=temp), \
                patch.object(links_slot, 'head', return_value='base'), \
                patch.object(links_slot, 'git', return_value=json.dumps(prior).encode()):
            found = links_slot.begin(at)
            assert Path(temp, 'links-base').read_text() == 'base'
            return found
    assert begin(doc()) == doc()
    # A fixed clock: the 18:00 UTC slot may be read twice, so the real time made this fail every night.
    for hour in range(24):
        at = datetime(2026,12,30,hour,30,tzinfo=timezone.utc)
        try:
            begin(doc(at=at.isoformat()), at)
        except SystemExit:
            assert hour != 18, 'the 18:00 UTC slot may be read again'
        else:
            assert hour == 18, 'a slot that was already read must not run again'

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


def broken_page_keeps_its_link():
    # 2026-12-31: GitHub could not open one MODS page, and the whole links job stopped for hours.
    now = datetime(2026,12,31,12,tzinfo=timezone.utc)
    page = 'https://mods.go.kr/board.es?mid=a10301040200&act=view&bid=213&list_no={}'
    titles = {1:'2026년 12월 소비자물가동향', 2:'2026년 11월 고용동향'}
    feed = ('<rss><channel>' + ''.join('<item><title>%s</title><link>%s</link><pubDate>202612310800</pubDate></item>'
            % (t, escape(page.format(n))) for n,t in titles.items()) + '</channel></rss>')
    def row(n):
        return {'url':page.format(n), 'topic':{1:'prices',2:'jobs'}[n], 'releaseDate':'2026-12-31',
                **title_metadata('MODS', titles[n], {1:'prices',2:'jobs'}[n])}
    def run(error, kept=(1,)):
        def fetch(url):
            if url == vr.EXTRA['MODS'][0]: return feed
            if url == page.format(1): raise error
            if url == page.format(2): return '<html>another page</html>'
            raise OSError('down')
        audit = {}
        links = collect(fetch, lambda: now, audit)
        assert links['supplement']['MODS'] == {'status':'failed','items':[]}, (links['supplement']['MODS'], audit)
        prior = {'supplement': {'MODS':{'status':'verified','collectedAt':(now-timedelta(hours=1)).isoformat(),
                                        'items':[row(n) for n in kept]}, 'MOTIR':{'status':'empty','items':[]}}}
        found = retain_on_timeout(prior, links, audit, now)
        return found, [r['url'] for r in links['supplement']['MODS'].get('previous', {}).get('items', [])]
    for error in (RemoteDisconnected('cut'), TimeoutError(), URLError(ConnectionResetError()), HTTPError('u',503,'',{},None)):
        assert run(error, (1,2)) == ({'MODS'}, [page.format(1)]), error   # page 2 was read and failed its check
        assert run(error, (2,)) == (set(), []), error
    for error in (HTTPError('u',404,'',{},None), ValueError('moved'), URLError(ssl.SSLCertVerificationError())):
        assert run(error) == (set(), []), error

    # Page 2 opens and page 1 is cut: both stay, under the older check time.
    def partial(checked, old=(1,)):
        new = {'url':page.format(2), 'topic':'jobs', 'releaseDate':'2026-12-31', **title_metadata('MODS', titles[2], 'jobs')}
        batch = {'status':'verified', 'collectedAt':now.isoformat(), 'items':[new]}
        links = {'supplement':{'MODS':batch, 'MOTIR':{'status':'empty','items':[]}}}
        items = [dict(row(n), releaseDate='2026-12-30') for n in old]
        prior = {'supplement': {'MODS':{'status':'verified','collectedAt':checked.isoformat(),'items':items}, 'MOTIR':{'status':'empty','items':[]}}}
        retain_on_timeout(prior, links, {'MODS':{'detailUnread':[page.format(1)]}}, now)
        return [r['url'] for r in batch['items']], batch['collectedAt'], batch['status']
    hour_ago, yesterday = now - timedelta(hours=1), now - timedelta(hours=24)
    assert partial(hour_ago) == ([page.format(2), page.format(1)], hour_ago.isoformat(), 'verified')
    assert partial(yesterday) == ([page.format(2)], now.isoformat(), 'verified')   # page 2 came out after that check
    assert partial(hour_ago, old=(2,)) == ([page.format(2)], now.isoformat(), 'verified')

    def tries(url, *outcomes):
        left, calls = list(outcomes), []
        def once(u):
            calls.append(u)
            found = left.pop(0)
            if isinstance(found, Exception): raise found
            return found
        with patch.object(vr, 'download_once', once), patch.object(vr.time, 'sleep'):
            try: return vr.download(url), len(calls)
            except Exception as error: return type(error), len(calls)
    mods = page.format(1)
    assert tries(mods, RemoteDisconnected('cut'), 'page') == ('page', 2)
    assert tries(mods, TimeoutError(), TimeoutError()) == (TimeoutError, 2)
    assert tries(mods, HTTPError('u',404,'',{},None)) == (HTTPError, 1)
    assert tries(vr.EXTRA['MODS'][0], TimeoutError()) == (TimeoutError, 1)


def latin_feed_is_read():
    latin = '<?xml version="1.0" encoding="ISO-8859-1" ?><rss>Türkiye</rss>'
    assert 'Türkiye' in vr.decode(latin.encode('iso-8859-1'))
    assert vr.decode('<?xml version="1.0" encoding="UTF-8"?><a>한국</a>'.encode('utf-8-sig')).endswith('<a>한국</a>')
    try:
        vr.decode('<?xml version="1.0"?><a>Türkiye</a>'.encode('iso-8859-1'))
    except UnicodeDecodeError:
        pass
    else:
        raise AssertionError('only a declared encoding may be used')


def new_year_uses_last_years_yields():
    # 2027-01-01: the address for 2027 was a 404 until its first business day, and no yield was shown.
    ns = official_cards.NS
    def feed(day):
        return ('<feed xmlns="%s" xmlns:m="%s" xmlns:d="%s"><entry><content><m:properties><d:NEW_DATE>%sT00:00:00</d:NEW_DATE>'
                '<d:BC_2YEAR>4.98</d:BC_2YEAR><d:BC_10YEAR>5.21</d:BC_10YEAR></m:properties></content></entry></feed>'
                % (ns['a'], ns['m'], ns['d'], day))
    def shown(at, code=404, new=None):
        def read(url):
            if url.endswith(str(at.year)):
                if new: return feed(new)
                raise HTTPError(url, code, '', {}, None)
            assert url.endswith(str(at.year - 1)), url
            return feed(str(at.year - 1) + '-12-31')
        return official_cards.treasury_display(read, at)
    got = shown(datetime(2027,1,2,12,tzinfo=timezone.utc))
    assert (got['status'], got['observed'], got['tenYearPct'], got['spreadPp']) == ('ok','2026-12-31',5.21,0.23), got
    assert shown(datetime(2027,1,5,12,tzinfo=timezone.utc), new='2027-01-04')['observed'] == '2027-01-04'
    assert shown(datetime(2027,1,8,12,tzinfo=timezone.utc))['status'] == 'stale'
    assert shown(datetime(2027,1,2,12,tzinfo=timezone.utc), 503)['status'] == 'unavailable'
    assert shown(datetime(2027,2,2,12,tzinfo=timezone.utc))['status'] == 'unavailable'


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
    broken_page_keeps_its_link()
    latin_feed_is_read()
    new_year_uses_last_years_yields()
    print('PASS verified title metadata, source scope, importance and timeout retention')

if __name__=='__main__':
    main()
