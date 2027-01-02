"""Additional official feeds for the links-only build. No scores, credentials or stored copy."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from html import unescape
from http.client import HTTPException
import re
import time
import unicodedata
from urllib.error import URLError
from urllib.request import Request, build_opener
from xml.etree import ElementTree as ET

import official_news as v3

UTC = timezone.utc
EXTRA = {
    'EIA': ('https://www.eia.gov/rss/todayinenergy.xml',
            r'https://www\.eia\.gov/todayinenergy/detail\.php\?id=([1-9][0-9]{0,9})'),
    'MODS': ('https://mods.go.kr/board.es?mid=a10301010000&bid=a103010100&act=rss',
             r'https://mods\.go\.kr/board\.es\?mid=a103[0-9]{8}&act=view&bid=[1-9][0-9]{0,7}&list_no=([1-9][0-9]{0,9})'),
    'MOTIR': ('https://www.motir.go.kr/kor/article/ATCL3f49a5a8c/rss',
              r'https://www\.motir\.go\.kr/kor/article/ATCL3f49a5a8c/([1-9][0-9]{0,9})/view'),
}
# Deliberately narrow topics. No inference of a price move. One link per source/topic/day.
TOPICS = {
    'EIA': [('fuel', r'(?=.*\b(?:diesel|gasoline|crude oil|natural gas|LNG)\b)(?=.*\b(?:exports?|imports?|prices?|production|inventories|demand)\b)'),
            ('power', r'(?=.*\b(?:nuclear|electricity|power)\b)(?=.*\b(?:capacity|generation|prices?|demand)\b)')],
    'MODS': [('prices', r'소비자물가지수|소비자물가동향'), ('jobs', r'고용동향'), ('output', r'산업활동동향')],
    'MOTIR': [('chips', r'반도체.*(?:패키징|생산|투자|수출)'), ('investment', r'한미전략투자.*투자금.*의결'),
              ('supply', r'자원안보.*공급망'), ('trade', r'월\s*수출입\s*동향'),
              ('steel', r'철강산업.*산업위기.*지정')],
    '한국은행': [('macro', r'금융통화위원회|금리|국제수지|환율|물가|통화정책|금융시장|금융안정|기업경영분석|경제전망|국내총생산|통화신용|가계신용|수출입물가')],
    'BEA': [('growth', r'^GDP,|^Gross Domestic Product,'),
            ('income', r'^Personal Income and Outlays,'),
            ('trade', r'^U\.S\. International Trade in Goods and Services,'),
            ('accounts', r'^U\.S\. International Transactions(?: and Investment Position)?[, ]')],
}
DROP = re.compile(r'정정|재배포|재게시|행사|채용|안내|설명자료|시스템|서비스|방문|세미나|기념|\b(?:repost|republished|correction|corrected|webinar|workshop|roundup|recap|archive)\b',re.I)
ERRORS = (OSError, HTTPException, ValueError, TypeError, OverflowError, ET.ParseError, IndexError)
def transient(exc):
    """The connection broke or the server was busy. A missing, moved or unreadable page is an answer, not an outage."""
    from urllib.error import HTTPError
    import ssl
    if isinstance(exc, HTTPError):
        return exc.code >= 500
    cause = exc.reason if isinstance(exc, URLError) else exc
    return isinstance(cause, (OSError, HTTPException)) and not isinstance(cause, ssl.SSLError)

def download(url):
    """One more try for a Korean statistics page: from GitHub the first request is often cut, the next one works."""
    try:
        return download_once(url)
    except ERRORS as exc:
        if not (re.fullmatch(EXTRA['MODS'][1], url) and transient(exc)):
            raise
    time.sleep(2)
    return download_once(url)

def decode(data):
    # EIA declares ISO-8859-1 and uses it ("T\xfcrkiye"). Anything else must be UTF-8.
    latin = re.match(rb'<\?xml[^>]{0,80}encoding=["\']iso-8859-1["\']', data, re.I)
    return data.decode('iso-8859-1' if latin else 'utf-8-sig')

def download_once(url):
    # Compare only endpoints already allowed by the feed and detail checks.
    from urllib.error import HTTPError
    import ssl
    source, stage = 'other', 'source'
    for key in ('MODS','MOTIR'):
        feed, pattern = EXTRA[key]
        if url == feed or re.fullmatch(pattern, url):
            source, stage = key, 'feed' if url == feed else 'detail'
            break
    def note(reason):
        if source != 'other':
            print('official-fetch', source, stage, reason, flush=True)
    req = Request(url, data=b'' if url == EXTRA['MOTIR'][0] else None)
    try:
        with build_opener(v3._NoRedirect()).open(req, timeout=25 if stage == 'feed' else 15 if stage == 'detail' else 6) as res:
            if res.status != 200 or res.geturl() != url:
                note('non-direct')
                raise ValueError('non-direct response')
            data = res.read(4_000_001)
            if len(data) > 4_000_000:
                note('oversize')
                raise ValueError('oversize')
            text = decode(data)
    except HTTPError as exc:
        exc.close()
        note('http-' + str(exc.code))
        raise
    except (OSError, HTTPException, ValueError) as exc:
        cause = exc.reason if isinstance(exc, URLError) else exc
        note('tls' if isinstance(cause, ssl.SSLError) else 'timeout' if isinstance(cause, TimeoutError)
             else 'decode' if isinstance(cause, UnicodeError) else 'io')
        raise
    note('ok')
    return text

def norm(txt):
    return re.sub(r'[\W_]+','', unicodedata.normalize('NFKC',unescape(txt)).casefold())

def topic(source, title):
    if len(norm(title)) < 5 or DROP.search(title):
        return None
    return next((k for k,p in TOPICS[source] if re.search(p,title,re.I)),None)

def title_metadata(src, title, tag, *, cached=False):
    # BEA/EIA public-government releases and MODS pages verified with KOGL type 1.
    # Other sources remain link-only. Importance describes the topic, not a market reaction.
    if src not in {'BEA', 'EIA', 'MODS'} or not isinstance(title, str):
        return {}
    clean = ' '.join((title if cached else unescape(title)).split())
    if cached and clean != title:
        return {}
    title = clean
    if not 1 <= len(title) <= 240 or re.search(r'[\x00-\x1f\x7f-\x9f<>]', title):
        return {}
    detail = tag if src == 'BEA' and tag == topic(src, title) else None
    if src == 'BEA' and detail is None:
        return {}
    major = src == 'MODS' or detail in {'growth', 'income', 'trade'}
    return {'title': title, 'priority': 'major' if major else 'context',
            **({'topicDetail': detail} if detail else {})}


def check_page(src, html, title, day, url, fields):
    # Inspect public headings and publication metadata only. Never copy article text.
    d = day.strftime('%Y-%m-%d')
    us = f"{day.strftime('%B')} {day.day}, {day.year}"
    if src=='EIA':
        heading,stamp = r'<h1>\s*<a href="#">(.*?)</a>\s*</h1>', f'<span class="date">{us}</span>'
    elif src=='MOTIR':
        heading,stamp = r'<div class="detail-tit">\s*<span>(.*?)</span>', f'<em>등록일</em><span>{d}</span>'
    elif src=='MODS':
        heading,stamp = r'<h4 class="bv_title">(.*?)</h4>', f'<strong>게시일</strong> <span>{d}</span>'
        if '공공누리 1유형(출처표시)' not in html:
            return False
    elif src=='한국은행':
        heading,stamp = r'<h2 class="subject">(.*?)</h2>', '<dd class="date">'+d.replace('-','.')+'</dd>'
    elif src=='BEA':
        if f'rel="canonical" href="{url}"' not in html:
            return False
        heading,stamp = r'<title>(.*?)\s*\|', us
        local=v3.release_date(fields['publishedAt']).astimezone(v3.ZONES['US'])
        hour=f"{local.hour % 12 or 12}:{local.minute:02d}"
        period='a.m.' if local.hour<12 else 'p.m.'
        announcement=f"{hour} {period} {local.tzname()}, {local.strftime('%A')}, {us}"
        if not re.search(r'field--name-field-release-date[^>]*>[^<]*\b'+re.escape(announcement)+r'\s*<',html):
            return False
    else:
        return False
    return stamp in ' '.join(html.split()) and any(norm(re.sub('<[^>]+>','',s))==norm(title)
            for s in re.findall(heading,html,re.S))

def kr_day_start(day):
    # MODS and MOTIR publish Korean calendar dates. This is a TTL bound, not publication time.
    return day.replace(tzinfo=v3.ZONES['KR']).astimezone(UTC)

def time_info(src, raw, collected):
    if src == 'MODS' or src == 'MOTIR':
        fmt = '%Y%m%d%H%M' if src=='MODS' else '%Y-%m-%d'
        dt = datetime.strptime(raw,fmt).replace(tzinfo=UTC)
        if dt.strftime(fmt)!=raw:
            raise ValueError('ambiguous date')
        day = dt.replace(hour=0,minute=0)
        start = kr_day_start(day)
        if start > collected:
            raise ValueError('future Korean date')
        return start, day.date(), {'releaseDate':day.date().isoformat()}
    when = v3.release_date(raw)
    local = when.astimezone(v3.ZONES['KR' if src=='한국은행' else 'US'])
    if when>collected or not re.search(r'\d\d:\d\d',raw):
        raise ValueError('unverified time')
    if src=='EIA' and (raw.split()[-1] != local.tzname() or raw[:3]!=local.strftime('%a')):
        raise ValueError('unverified eastern offset')
    return when,local.date(),{'publishedAt':when.isoformat()}

def evaluate_feed(src, snap, now, fetch, permitted=None, audit_overflow=False):
    collected = v3.utc(snap.collected_at)
    if collected>now or '<!DOCTYPE' in snap.xml.upper():
        raise ValueError('invalid snapshot')
    root=ET.fromstring(snap.xml)
    if root.tag!='rss' or len(root.findall('channel'))!=1:
        raise ValueError('unexpected format')
    stats=Counter()
    entries=defaultdict(list)
    titles=defaultdict(set)
    for node in root.findall('channel/item'):
        stats['input']+=1
        title=' '.join((node.findtext('title') or '').split())
        raw=(node.findtext('pubDate') or '').strip()
        url=(node.findtext('link') or '').strip()
        if src in EXTRA:
            match=re.fullmatch(EXTRA[src][1],url)
            if not match:
                stats['badLink']+=1
                continue
            key=match[1]
        else:
            spec=next(s for s in v3.FEEDS if s[0]==src)
            try:
                key,url=v3.identity(spec,url,collected)
            except ValueError:
                stats['badLink']+=1
                continue
        if src=='BEA' and not re.fullmatch(r'https://www\.bea\.gov/news/[0-9]{4}/[a-zA-Z0-9_-]+',url):
            stats['badLink']+=1
            continue
        entries[key].append((raw,title,url))
        titles[norm(title)].add(key)
    accepted=[]
    for key,group in entries.items():
        raw,title,url=group[0]
        stats['duplicate']+=len(group)-1
        try:
            first,day,fields=time_info(src,raw,collected)
        except ERRORS:
            stats['timeUncertain']+=1
            continue
        if now-first>v3.WINDOW:
            stats['outsideWindow']+=1
            continue
        if len(set(group))!=1 or len(titles[norm(title)])>1:
            stats['conflictOrReprint']+=1
            continue
        tag=topic(src,title)
        if permitted is not None and (url,fields['publishedAt']) not in permitted:
            stats['excludedByCore']+=1
            continue
        if not tag:
            stats['offTopicOrExcluded']+=1
            continue
        accepted.append((first,url,title,day,tag,fields))
    seen=set()
    rows=[]
    unread=[]
    for first,url,title,day,tag,fields in sorted(accepted,reverse=True):
        if src in EXTRA and (day,tag) in seen:
            stats['topicRepeat']+=1
            continue
        if stats['attempts']>=5 or (len(rows)==3 and not audit_overflow):
            stats['limited']+=1
            continue
        stats['attempts']+=1
        try:
            html=fetch(url)
        except ERRORS as exc:
            stats['detailFailed']+=1
            if transient(exc):
                unread.append(url)
            continue
        try:
            ok=check_page(src,html,title,day,url,fields)
        except ERRORS:
            ok=False
        if not ok:
            stats['detailMismatch']+=1
            continue
        seen.add((day,tag))
        if len(rows)==3:
            stats['verifiedBeyondLimit']+=1
            continue
        field = 'releaseDate' if src in ('MODS','MOTIR') else 'publishedAt'
        rows.append({field:fields[field],'url':url,**({'topic':tag} if src in EXTRA else {}),
                     **title_metadata(src,title,tag)})
    stats['shown']=len(rows)
    return rows,dict(stats,**({'detailUnread':unread} if unread else {}))

def retain_on_timeout(prior, links, audit, now):
    """Carry only a verified Pages batch. Never represent this as a fresh verification."""
    retained = set()
    for src in ('MODS', 'MOTIR'):
        batch = links['supplement'][src]
        info = audit.get(src, {})
        unread = info.get('detailUnread', ())
        partial = batch['status'] == 'verified' and bool(unread)   # some pages opened, others were cut
        if not partial and (batch != {'status':'failed', 'items':[]} or not (info.get('feedTimeout') is True or unread)):
            continue
        old = prior['supplement'][src]
        if old.get('status') == 'failed' and old.get('items') == []:
            old = old.get('previous', {})
        if not isinstance(old, dict) or old.get('status') != 'verified':
            continue
        try:
            stamp = old['collectedAt']
            if not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)', stamp):
                continue
            collected = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
            rows = old['items']
            if collected > now or not isinstance(rows, list) or not 1 <= len(rows) <= 3:
                continue
            keep, ids, seen = [], set(), set()
            for row in rows:
                if not isinstance(row, dict) or set(row) not in ({'url','topic','releaseDate'}, {'url','topic','releaseDate','title','priority'}):
                    raise ValueError('bad fields')
                tag, date, url = row['topic'], row['releaseDate'], row['url']
                metadata = title_metadata(src, row.get('title'), tag, cached=True)
                if 'title' in row and (not metadata or metadata != {k:row[k] for k in ('title','priority')}):
                    raise ValueError('bad cached title')
                match = re.fullmatch(EXTRA[src][1], url)
                start = kr_day_start(datetime.strptime(date, '%Y-%m-%d'))
                if (not match or match[1] in ids or (date, tag) in seen or tag not in dict(TOPICS[src])
                        or start.astimezone(v3.ZONES['KR']).date().isoformat() != date
                        or start > collected or collected - start > v3.WINDOW):
                    raise ValueError('bad cached release')
                ids.add(match[1])
                seen.add((date, tag))
                if info.get('feedTimeout') is not True and url not in unread:
                    continue   # the feed was read: a release it dropped or that failed its check stays out
                if now - start <= v3.WINDOW:
                    keep.append(dict(url=url, topic=tag, releaseDate=date, **metadata))
        except (ValueError, TypeError, OverflowError, KeyError):
            continue
        if partial:
            have = {(r['releaseDate'], r['topic']) for r in batch['items']}
            keep = [r for r in keep if (r['releaseDate'], r['topic']) not in have][:3 - len(batch['items'])]
            # One batch has one check time, so it goes back to the older one. A release from after that time
            # cannot carry it; then only the pages that were read now are shown.
            if keep and all(kr_day_start(datetime.strptime(r['releaseDate'], '%Y-%m-%d')) <= collected for r in batch['items']):
                batch.update(collectedAt=stamp, items=batch['items'] + keep)
                retained.add(src)
            continue
        if keep:
            batch['previous'] = dict(status='verified', collectedAt=stamp, items=keep)
        elif info.get('feedTimeout') is not True:
            continue   # nothing was carried over, so the caller still has to check for a loss
        retained.add(src)  # expired rows were deliberately dropped
    return retained


def collect(fetch=download, clock=lambda:datetime.now(UTC), audit=None, *, audit_overflow=False):
    if audit is None:
        audit={}
    snapshots={}
    timed_out=set()
    for src,url in [(s[0],s[2]) for s in v3.FEEDS if s[0] in v3.PUBLIC]+[(k,v[0]) for k,v in EXTRA.items()]:
        try:
            xml=fetch(url)
            if '<!DOCTYPE' in xml.upper():
                raise ValueError('invalid XML')
            snapshots[src]=v3.Snapshot(xml,clock())
        except ERRORS as exc:
            cause = exc.reason if isinstance(exc, URLError) else exc
            if src in ('MODS', 'MOTIR') and isinstance(cause, TimeoutError):
                timed_out.add(src)
            snapshots[src]=None
    now=v3.utc(clock())
    # Reuse the two original feeds. A read failure must never trigger another request.
    legacy=v3.collect_news(now,{s:snapshots[s] for s in v3.PUBLIC if snapshots[s] is not None},limit=None)
    legacy['schema']='official-news-links-v3'
    for group in legacy['markets'].values():
        for item in group['items']:
            item['linkOnly']=True
    output=v3.public_links(legacy,limit=None)   # evaluate_feed picks the three, after the topic and page checks
    output['supplement']={}
    for src,snap in snapshots.items():
        core=src in v3.PUBLIC
        target=output['markets'] if core else output['supplement']
        name=('KR' if src=='한국은행' else 'US') if core else src
        if snap is None or (core and target[name]['status'] in ('failed','invalid')):
            reason = 'failed' if snap is None else target[name]['status']
            target[name]={'status':reason,'items':[]}
            audit[src]={'status':reason}
            if src in timed_out:
                audit[src]['feedTimeout']=True
            continue
        try:
            permitted={(r['url'],r['publishedAt']) for r in target[name]['items']} if core else None
            rows,stats=evaluate_feed(src,snap,now,fetch,permitted,audit_overflow)
        except ERRORS:
            target[name]={'status':'invalid','items':[]}
            audit[src]={'status':'invalid'}
            continue
        audit[src]=stats
        if not rows and stats.get('detailFailed'):
            target[name]={'status':'failed','items':[]}
            continue
        if core:
            batch=target[name]
            # Discarded notices are not source failures or malformed releases.
            batch['rejected']+=max(0,len(batch['items'])-len(rows)-stats.get('offTopicOrExcluded',0)-stats.get('limited',0)-stats.get('verifiedBeyondLimit',0))
            batch['items']=rows
            if not rows and batch['status']=='fresh':
                batch['status']='invalid' if any(stats.get(k) for k in ('detailMismatch','conflictOrReprint','timeUncertain')) else 'empty'
        else:
            target[name]=dict(status='verified' if rows else 'unconfirmed' if any(stats.get(k) for k in
                ('detailMismatch','timeUncertain','badLink','conflictOrReprint')) else 'empty',
                collectedAt=snap.collected_at.isoformat(),items=rows)
    # Expire during a slow run as well as at render time.
    end=v3.utc(clock())
    for section in ('markets','supplement'):
        for name,batch in output[section].items():
            def earliest(row):
                if 'publishedAt' in row:
                    return v3.release_date(row['publishedAt'])
                return kr_day_start(datetime.fromisoformat(row['releaseDate']))
            n=len(batch['items'])
            batch['items']=[r for r in batch['items'] if end-earliest(r)<=v3.WINDOW]
            removed=n-len(batch['items'])
            if removed:
                if section=='markets':
                    batch['stale']+=removed
                if not batch['items']:
                    batch['status']='stale' if section=='markets' else 'empty'
                diag=audit[{'KR':'한국은행','US':'BEA'}.get(name,name)]
                diag['shown']-=removed
                diag['expiredDuringCheck']=removed
    audit['asOf']=end.isoformat()
    return output
