"""Join existing unscored cards with BEA and BOK RSS. Only --collect starts public reads."""
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, build_opener
from official_cards import POLICY, LEGACY_KEYS
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from xml.etree import ElementTree
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlunsplit
from zoneinfo import ZoneInfo
import re

FEEDS = (
    ('Fed','US','https://www.federalreserve.gov/feeds/press_all.xml',
     ('www.federalreserve.gov',),('/newsevents/pressreleases/',),False),
    ('BLS','US','https://www.bls.gov/feed/bls_latest.rss',
     ('www.bls.gov',),('/news.release/',),False),
    ('BEA','US','https://apps.bea.gov/rss/rss.xml',
     ('www.bea.gov','apps.bea.gov'),('/news/','/newsreleases/'),False),
    ('한국은행','KR','https://www.bok.or.kr/portal/bbs/B0000552/news.rss?menuNo=200690',
     ('www.bok.or.kr',),('/portal/bbs/',),True),
)


def release_date(raw):
    try:
        when = parsedate_to_datetime(raw)
    except (ValueError,TypeError):
        when = datetime.fromisoformat(raw.replace('Z','+00:00'))
    if when.tzinfo is None:
        raise ValueError('missing timezone')
    return when.astimezone(timezone.utc)


# Parsing and aggregation remain offline. Collection is explicit.
WINDOW = timedelta(hours=72)
ZONES = {'US': ZoneInfo('America/New_York'), 'KR': ZoneInfo('Asia/Seoul')}
# RSS lives at B0000552. Official item links use the source board instead.
BOK_ITEM_PATHS = frozenset('/portal/bbs/'+board+'/view.do'
                           for board in ('B0000501','B0000502','P0000559','B0000552'))
BLS_KEYS = {'cpi': 'us_cpi', 'empsit': 'us_nonfarm_payrolls'}


@dataclass(frozen=True)
class Snapshot:
    xml: str
    collected_at: datetime


def utc(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError('timestamp must include time zone')
    return value.astimezone(timezone.utc)


def identity(spec, url, when):
    source, market, _, hosts, prefixes, _ = spec
    if not isinstance(url, str) or re.search(r'[\s\\\x00-\x1f\x7f]', url):
        raise ValueError('invalid URL')
    target = urlsplit(url)
    if (target.scheme != 'https' or target.netloc not in hosts or
            not target.path.startswith(prefixes) or target.fragment or
            '..' in target.path.split('/')):
        raise ValueError('unexpected source')
    path = target.path.rstrip('/')
    pairs = sorted((k,v) for k,v in parse_qsl(target.query, keep_blank_values=True,
                                                max_num_fields=64, errors='strict')
                   if not k.lower().startswith('utm_') and k.lower() not in ('gclid','fbclid'))
    clean = urlunsplit(('https', target.netloc, target.path, urlencode(pairs), ''))
    if source == 'BEA':
        # Release pages only. Do not expose arbitrary query parameters.
        if pairs or not re.fullmatch(r'/(?:news|newsreleases)/[A-Za-z0-9_./~-]+', path) or any(
                part in ('', '.', '..') for part in path.split('/')[1:]):
            raise ValueError('not a release permalink')
        clean = urlunsplit(('https', target.netloc, path, '', ''))
    day = when.astimezone(ZONES[market]).date().isoformat()
    if source == '한국은행':
        ids = [v for k,v in pairs if k.lower() == 'nttid']
        if (path not in BOK_ITEM_PATHS
                or len(ids) != 1 or not re.fullmatch(r'[0-9]+',ids[0])):
            raise ValueError('missing or ambiguous board identity')
        params = [('nttId',ids[0])]
        if ('menuNo','200690') in pairs:
            params.append(('menuNo','200690'))
        clean = urlunsplit(('https', target.netloc, path, urlencode(params), ''))
        return (source, path, ids[0]), clean
    if source == 'BLS':
        match = re.fullmatch(r'/news\.release/(?:archives/)?(cpi|empsit)(?:\.nr0|_[0-9]{8})\.htm', path)
        if match:
            return (BLS_KEYS[match[1]], day), clean
    if source == 'Fed' and re.fullmatch(r'/newsevents/pressreleases/monetary[0-9]{8}a\.htm',path):
        return ('fomc_rate', day, path), clean
    return (source, target.netloc, path, tuple(pairs)), clean


def already_shown(events, now):
    # Only use known official releases. A calendar appointment is not a release.
    keys = set()
    for name in ('us_cpi', 'us_nonfarm_payrolls', 'fomc_rate'):
        event = events.get(name)
        if not isinstance(event,dict) or event.get('status') not in ('ok','awaiting_official'):
            continue
        last = event.get('lastRelease')
        if not isinstance(last,dict) or not isinstance(last.get('releasedAt'),str):
            continue
        spec = FEEDS[0] if name == 'fomc_rate' else FEEDS[1]
        try:
            released = release_date(last['releasedAt'])
            key, _ = identity(spec, last.get('sourceUrl'), released)
        except (ValueError,TypeError,OverflowError):
            continue
        if key[0] == name and released <= now:
            keys.add(key)
    return keys


def parse_snapshot(snapshot, spec, now, shown):
    source, market, _, _, _, link_only = spec
    collected = utc(snapshot.collected_at)
    if collected > now:
        raise ValueError('snapshot after cutoff')
    root = ElementTree.fromstring(snapshot.xml)
    if root.tag != 'rss' or root.find('channel') is None:
        raise ValueError('unexpected feed format')
    stats = dict(status='parsed', collectedAt=collected.isoformat(), duplicateCount=0,
                 macroDuplicateCount=0, invalidCount=0, futureCount=0, conflictCount=0,
                 snapshotStatus='stale' if now-collected > WINDOW else 'within_window')
    unique = {}
    conflicts = set()
    items = root.findall('channel/item')
    stats.update(inputCount=len(items),invalidTime=0,invalidLink=0,missingTitle=0)
    for item in items:
        problem='invalidTime'
        try:
            when = release_date((item.findtext('pubDate') or '').strip())
            problem='invalidLink'
            key, url = identity(spec, item.findtext('link'), when)
            problem='missingTitle'
            title = '한국은행 공식 발표 (원문 보기)' if link_only else ' '.join(
                (item.findtext('title') or '').split())
            if not title:
                raise ValueError('missing title')
        except (ValueError, TypeError, OverflowError):
            stats[problem] += 1
            stats['invalidCount'] += 1
            continue
        if when > collected:
            stats['futureCount'] += 1
            continue
        if key in shown:
            stats['macroDuplicateCount'] += 1
            continue
        if key in unique:
            stats['duplicateCount'] += 1
            if unique[key][0] != when:
                conflicts.add(key)
            continue
        unique[key] = when, title, url
    stats['conflictCount'] = len(conflicts)
    fresh, stale = [], []
    for key, (when, title, url) in unique.items():
        if key in conflicts:
            continue
        info = dict(source=source, market=market, publishedAt=when.isoformat(),
                    releaseDate=when.astimezone(ZONES[market]).date().isoformat(),
                    releaseZone=ZONES[market].key, collectedAt=collected.isoformat())
        if source in ('한국은행','BEA'):
            info['publishedAtSource'] = 'rss.pubDate'
        if now - when > WINDOW:
            stale.append(dict(info, status='stale'))
        else:
            fresh.append(dict(info, status='fresh', title=title, url=url, linkOnly=link_only))
    stats.update(freshCount=len(fresh), staleCount=len(stale),outputCount=min(3,len(fresh)),
                 overDisplayLimit=max(0,len(fresh)-3))
    return fresh, stale, stats


def collect_news(now, snapshots, *, macro_events=None, limit=3):
    """Join offline feed snapshots with the existing snapshot['macroEvents'] projection.

    limit=None keeps every fresh notice, for a caller that still has to check them before it picks three.
    """
    now = utc(now)
    shown = already_shown(macro_events or {}, now)
    diagnostics, markets = {}, {}
    for market in ZONES:
        markets[market] = dict(items=[], staleItems=[], status='no_fresh_verified_news')
    def newest(rows):
        return sorted(rows, key=lambda c: (c['publishedAt'], c.get('url','')), reverse=True)
    for spec in FEEDS:
        source,market = spec[:2]
        snapshot = snapshots.get(source)
        if snapshot is None:
            diagnostics[source] = {'status':'not_provided'}
            continue
        if not isinstance(snapshot, Snapshot) or not isinstance(snapshot.xml, str):
            diagnostics[source] = {'status':'invalid_snapshot'}
            continue
        try:
            fresh, stale, diagnostics[source] = parse_snapshot(snapshot, spec, now, shown)
        except (ValueError, TypeError, OverflowError, ElementTree.ParseError):
            diagnostics[source] = {'status':'invalid_snapshot'}
            continue
        markets[market]['items'].extend(newest(fresh)[:limit])
        markets[market]['staleItems'].extend(newest(stale)[:1])
    for group in markets.values():
        group['items'] = newest(group['items'])
        group['staleItems'] = newest(group['staleItems'])
        if group['items']:
            group['status'] = 'fresh'
        elif group['staleItems']:
            group['status'] = 'stale_only'
    return dict(schema='official-news-offline-v2', generatedAt=now.isoformat(),
                markets=markets, diagnostics=diagnostics, paidProviderEnabled=False,
                marketImpact=None, temperature=None, forecast=None, legacyReleaseReady=False)


def _check_candidate(card_candidate):
    """Return a new isolated card bundle. No live reader or forecasts."""
    if (card_candidate.get('schema') != POLICY or
            card_candidate.get('legacyReleaseReady') is not False or
            card_candidate.get('temperature') is not None or
            card_candidate.get('forecast') is not None or 'news' in card_candidate):
        raise ValueError('requires untouched, non-live card candidate')


def attach_news(card_candidate, now, snapshots, *, macro_events=None):
    _check_candidate(card_candidate)
    return dict(card_candidate, news=collect_news(now, snapshots, macro_events=macro_events))


PUBLIC = ('한국은행','BEA')


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _read_snapshot(source):
    # One fixed GET. No redirects, retries, credentials, disk cache or archive.
    if source not in PUBLIC:
        raise ValueError('unapproved feed')
    url = next(spec[2] for spec in FEEDS if spec[0]==source)
    try:
        with build_opener(_NoRedirect()).open(url, timeout=12) as response:
            if response.status != 200 or response.geturl() != url:
                return None, response.status
            data = response.read(4_000_001)
            received = datetime.now(timezone.utc)
            if len(data)>4_000_000:
                raise ValueError('oversize')
            return Snapshot(data.decode('utf-8-sig'),received),200
    except HTTPError as exc:
        exc.close()
        return None, exc.code


def collect_link_cards(card_candidate, *, snapshots=None, macro_events=None):
    """Use the caller's existing card result. Supply same-run snapshots to avoid duplicate reads."""
    _check_candidate(card_candidate)
    copies,reads={},{}
    for source in PUBLIC:
        if snapshots is not None and source in snapshots:
            copies[source]=snapshots[source]
            reads[source]={'readCount':0,'reused':True}
            continue
        reads[source]={'readCount':1,'reused':False}
        try:
            copy,status=_read_snapshot(source)
            reads[source]['httpStatus']=status
            if copy is None:
                reads[source]['status']='http_error'
            else:
                copies[source]=copy
        except (OSError,HTTPException,ValueError) as exc:
            reads[source].update(status='read_error',errorType=type(exc).__name__)

    result=attach_news(card_candidate,datetime.now(timezone.utc),copies,macro_events=macro_events)
    news=result['news']
    news['schema']='official-news-links-v3'
    news['diagnostics']={s:dict(news['diagnostics'][s],**reads[s]) for s in PUBLIC}
    for group in news['markets'].values():
        for row in group['items']:
            row.update(linkOnly=True,title=row['source']+' 공식 발표 (원문 보기)')
    return result


def public_links(news, limit=3):
    """Whitelist two source cards. No headlines, raw diagnostics or scores."""
    if not isinstance(news, dict) or news.get('schema') != 'official-news-links-v3':
        return None
    result = {}
    for spec in FEEDS:
        source, market = spec[:2]
        if source not in PUBLIC:
            continue
        failed = dict(status='failed', items=[])
        result[market] = failed
        try:
            diag = news['diagnostics'][source]
            if diag.get('status') == 'invalid_snapshot':
                result[market] = dict(status='invalid', items=[])
                continue
            if diag.get('status') != 'parsed':
                continue
            collected = release_date(diag['collectedAt'])
            if collected > release_date(news['generatedAt']):
                continue
            rows, seen = [], set()
            for item in news['markets'][market]['items']:
                published = release_date(item['publishedAt'])
                if (item['source'] != source or item['market'] != market or
                        item['linkOnly'] is not True or item['status'] != 'fresh' or
                        published > collected or release_date(item['collectedAt']) != collected):
                    raise ValueError('inconsistent release')
                key,url = identity(spec,item['url'],published)
                if key in seen or len(url) > 2048 or release_date(news['generatedAt']) - published > WINDOW:
                    raise ValueError('inconsistent current item')
                rows.append(dict(publishedAt=published.isoformat(), url=url))
                seen.add(key)
            def count(name):
                value = diag[name]
                if type(value) is not int or not 0 <= value <= 1000000:
                    raise ValueError('invalid count')
                return value
            stale = count('staleCount')
            duplicates = count('duplicateCount') + count('macroDuplicateCount')
            rejected = count('invalidCount') + count('futureCount') + count('conflictCount')
            status = ('fresh' if rows else 'stale' if stale else 'invalid' if rejected
                      else 'duplicate' if duplicates else 'empty')
            result[market] = dict(status=status, collectedAt=collected.isoformat(), items=rows[:limit],
                                  stale=stale, duplicates=duplicates, rejected=rejected)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError, OverflowError):
            continue
    return dict(schema='official-news-links-v3', markets=result)


def audit_links(result):
    """Only non-content metadata is emitted by the audit mode."""
    news=result['news']
    audit={'generatedAt':news['generatedAt'],'schema':news['schema'],
           'sources':news['diagnostics'],'markets':{}}
    for market,source in [('KR','한국은행'),('US','BEA')]:
        group=news['markets'][market]
        items=group['items']
        d=audit['sources'][source]
        if d['status']=='parsed':
            d['excludedCount']=sum(d[key] for key in ('invalidTime','invalidLink','missingTitle',
                'futureCount','macroDuplicateCount','duplicateCount','conflictCount','staleCount',
                'overDisplayLimit'))
            d['countsMatch']=(d['inputCount']==len(items)+d['excludedCount']
                              and d['outputCount']==len(items))
        spec=next(spec for spec in FEEDS if spec[0]==source)
        valid=all(row['source']==source and row['market']==market and row['linkOnly'] is True
                  and row['title']==source+' 공식 발표 (원문 보기)' and row['status']=='fresh'
                  and row['publishedAtSource']=='rss.pubDate'
                  and row['collectedAt']==d['collectedAt']
                  and identity(spec,row['url'],release_date(row['publishedAt']))[1]==row['url']
                  for row in items)
        audit['markets'][market]=dict(status=group['status'],linkCount=len(items),
            linkShapeOK=valid if items else None,fields=sorted(items[0]) if items else [],
            publishedAt=[row['publishedAt'] for row in items],
            staleMetadataCount=len(group['staleItems']))
    audit['unscored']=(result['temperature'] is None and result['forecast'] is None and
                       result['legacyReleaseReady'] is False and news['marketImpact'] is None
                       and news['paidProviderEnabled'] is False)
    return audit


if __name__=='__main__':
    import argparse
    import json
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--collect', action='store_true',required=True)
    parser.add_argument('--audit', action='store_true')
    args=parser.parse_args()
    # Standalone news run never invokes the Treasury/Fed/ECB card collectors.
    base=dict(schema=POLICY,cards={},diagnostics={},temperature=None,forecast=None,
              legacyReleaseReady=False,legacySignals={k:{'status':'not_mapped'} for k in LEGACY_KEYS})
    bundle=collect_link_cards(base)
    print(json.dumps(audit_links(bundle) if args.audit else bundle,ensure_ascii=False))
