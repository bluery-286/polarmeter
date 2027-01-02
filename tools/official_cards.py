"""Free official series, separate from legacy market temperature and forecast."""
import csv
import io
import re
from datetime import date, datetime, timedelta, timezone
from math import isfinite
from urllib.error import HTTPError, URLError
from urllib.request import urlopen
from xml.etree import ElementTree
from zoneinfo import ZoneInfo
from public_market_sources import TableRows, TREASURY, observations, LEGACY_KEYS

FED_WEEKLY = 'https://www.federalreserve.gov/releases/h10/current/'
ECB = 'https://data-api.ecb.europa.eu/service/data/EXR/D.USD+KRW.EUR.SP00.A?format=csvdata&lastNObservations=10'
POLICY = 'official-cards-v2'
NS = {'a': 'http://www.w3.org/2005/Atom',
      'm': 'http://schemas.microsoft.com/ado/2007/08/dataservices/metadata',
      'd': 'http://schemas.microsoft.com/ado/2007/08/dataservices'}


def treasury_rows(text, expected_year, *, display=False):
    root = ElementTree.fromstring(text)
    if display and (root.tag != '{'+NS['a']+'}feed'
                    or any(len(entry.findall('a:content/m:properties', NS)) != 1
                           for entry in root.findall('a:entry', NS))):
        raise ValueError('unexpected Treasury feed')
    rows = {}
    for item in root.findall('a:entry/a:content/m:properties', NS):
        stamp = item.findtext('d:NEW_DATE', namespaces=NS)
        if display and (not re.fullmatch(r'\d{4}-\d\d-\d\d(?:T00:00:00(?:\.0+)?Z?)?', stamp or '')
                        or any(len(item.findall('d:'+k, NS)) > 1 for k in ('NEW_DATE','BC_2YEAR','BC_10YEAR'))):
            raise ValueError('ambiguous Treasury row')
        day = date.fromisoformat(stamp[:10])
        if day.year != expected_year or day in rows:
            raise ValueError('unexpected or duplicate treasury observation')
        raw = [item.findtext('d:'+field, namespaces=NS) for field in ('BC_2YEAR','BC_10YEAR')]
        if display:
            for i, field in enumerate(('BC_2YEAR','BC_10YEAR')):
                node = item.find('d:'+field, NS)
                if node is not None and node.get('{'+NS['m']+'}null') in ('true', '1'):
                    raw[i] = None
        if display and any(x not in (None, '', 'N/A') and
                           not re.fullmatch(r'[0-9]{1,2}(?:[.][0-9]{1,2}0*)?', x) for x in raw):
            raise ValueError('unexpected Treasury rate')
        rates = tuple(float(x) if x not in (None, '', 'N/A') else None for x in raw)
        if any(x is not None and not isfinite(x) for x in rates):
            raise ValueError('non-finite treasury rate')
        rows[day] = rates
    return rows


def rate_cards(now, read, *, latest_only=False):
    try:
        rows = treasury_rows(read(TREASURY+str(now.year)), now.year, display=latest_only)
    except HTTPError as exc:
        # The new year's file appears with its first business day. Until then the address is a 404.
        if exc.code != 404 or now.month != 1:
            raise
        exc.close()
        rows = {}
    if now.month == 1 and (not rows if latest_only else
                           sum(all(x is not None for x in v) for v in rows.values()) < 2):
        rows.update(treasury_rows(read(TREASURY+str(now.year-1)), now.year-1, display=latest_only))
    if any(day > now for day in rows):
        raise ValueError('future observation')
    if latest_only:
        # Project one observation date even if either tenor is absent.
        if not rows:
            raise ValueError('no Treasury observations')
        latest = max(rows)
        if latest.weekday() >= 5:
            raise ValueError('unexpected weekend observation')
        rows = {latest: rows[latest]}
    cards = {}
    for key, label, unit, index in (('treasury_2y','미 국채 2년 CMT','%',0),
                                     ('treasury_10y','미 국채 10년 CMT','%',1),
                                     ('treasury_10y_minus_2y','미 국채 10년-2년','%p',2)):
        points = [(day, rates[index] if index < 2 else rates[1]-rates[0])
                  for day,rates in rows.items() if
                  (rates[index] is not None if index < 2 else all(x is not None for x in rates))]
        if latest_only:
            cards[key] = round(points[0][1], 2) if points else None
            continue
        try:
            value = observations(points, now, 4)
        except ValueError:
            value = {'status':'unavailable','reason':'insufficient_observations'}
        cards[key] = dict(value, label=label, unit=unit, source='U.S. Treasury', policy=POLICY,
                          releaseTime='daily publication; exact timestamp not supplied')
    if latest_only:
        return latest, cards
    return cards


def treasury_display(read=None, at=None):
    """One date for both nominal CMT rates and the PolarMeter spread. Never export XML."""
    missing = {'schema': 'treasury-cmt-v1', 'status': 'unavailable'}
    try:
        instant = at if at is not None else datetime.now(timezone.utc)
        if instant.utcoffset() is None:
            return missing
        today = instant.astimezone(ZoneInfo('America/New_York')).date()
        day, values = rate_cards(today, read or fetch, latest_only=True)
        data = dict(schema='treasury-cmt-v1', source='U.S. Treasury', observed=day.isoformat(),
                    checked=instant.astimezone(timezone.utc).isoformat(timespec='seconds'))
        if (today-day).days > 4:
            return dict(data, status='stale')
        return dict(data, status='ok' if None not in values.values() else 'missing',
                    twoYearPct=values['treasury_2y'], tenYearPct=values['treasury_10y'],
                    spreadPp=values['treasury_10y_minus_2y'])
    except HTTPError as exc:
        exc.close()
    except Exception:
        # No fallback to a different source or to an older complete observation.
        pass
    return missing


def fed_weekly(text, now):
    match = re.search(r'Release Date:\s*([A-Za-z]+ \d{1,2}, \d{4})', re.sub('<[^>]+>', ' ', text), re.I)
    if not match:
        raise ValueError('missing Fed release date')
    published = datetime.strptime(match[1], '%B %d, %Y').date()
    if published > now:
        raise ValueError('future Fed release')
    parser = TableRows()
    parser.feed(text)
    headers = [row for row in parser.rows if len(row)>2 and [c.upper() for c in row[:2]]==['COUNTRY','CURRENCY']]
    if len(headers)!=1:
        raise ValueError('missing or ambiguous Fed dates')
    dates = []
    for label in headers[0][2:]:
        month_day = datetime.strptime(label.replace('.','')+' '+str(published.year), '%b %d %Y').date()
        if month_day > published:
            month_day = month_day.replace(year=published.year-1)
        if not 0 <= (published-month_day).days <= 14:
            raise ValueError('unexpected Fed observation date')
        dates.append(month_day)
    if dates != sorted(set(dates)):
        raise ValueError('duplicate or unsorted Fed dates')
    result = {}
    for key, name, unit, label in (('fed_usd_krw','SOUTH KOREA','WON','Fed 뉴욕 정오 원/달러'),
                                    ('fed_broad_usd','1) BROAD','JAN06=100','Fed 광의 달러지수')):
        matches = [row for row in parser.rows if [x.upper() for x in row[:2]]==[name,unit]]
        if len(matches)!=1 or len(matches[0])!=len(dates)+2:
            raise ValueError('missing or ambiguous Fed row')
        value = observations(zip(dates,matches[0][2:]),now,10)
        result[key] = dict(value,label=label,unit=unit,releaseDate=published.isoformat(),
                           expectedReleaseLocal='16:15 America/New_York',source=FED_WEEKLY,policy=POLICY)
    return result


def ecb_cards(text, now):
    points = {'USD':{}, 'KRW':{}}
    for row in csv.DictReader(io.StringIO(text)):
        currency = row.get('CURRENCY')
        if currency not in points or tuple(row.get(k) for k in ('FREQ','CURRENCY_DENOM','EXR_TYPE','EXR_SUFFIX')) != ('D','EUR','SP00','A'):
            raise ValueError('unexpected ECB series')
        day = date.fromisoformat(row['TIME_PERIOD'])
        if day in points[currency] or day > now:
            raise ValueError('duplicate or future ECB date')
        raw = row['OBS_VALUE']
        if not raw:
            continue
        number = float(raw)
        if not isfinite(number) or number <= 0:
            raise ValueError('invalid ECB reference rate')
        points[currency][day] = number
    result = {}
    for currency, values in points.items():
        value = observations(values.items(),now,4)
        result['ecb_eur_'+currency.lower()] = dict(value,source=ECB,unit=currency+'/EUR',
                   policy=POLICY, label='ECB EUR/'+currency+' 기준환율', releaseTime='usually 16:00 CET/CEST')
    shared = set(points['USD']) & set(points['KRW'])
    cross = observations(((d,points['KRW'][d]/points['USD'][d]) for d in shared),now,4)
    result['ecb_usd_krw_calculated'] = dict(cross,source=ECB,unit='KRW/USD',policy=POLICY,
                   label='ECB 동일일 유로 기준 교차환율(자체 계산)',publishAllowed=False)
    return result


def fetch(url):
    with urlopen(url,timeout=12) as response:
        final = response.geturl()
        if final != url:
            raise ValueError('unexpected_redirect:'+final)
        payload = response.read(4_000_001)
        if len(payload)>4_000_000:
            raise ValueError('response_too_large')
        return payload.decode('utf-8')


def failure(exc):
    if isinstance(exc,HTTPError):
        try:
            return dict(status='http_error',httpStatus=exc.code,finalURL=exc.geturl())
        finally:
            exc.close()
    if isinstance(exc,URLError):
        return dict(status='transport_error',errorType=type(exc.reason).__name__)
    if isinstance(exc,ValueError) and str(exc).startswith('unexpected_redirect:'):
        return dict(status='redirect_unverified',finalURL=str(exc).split(':',1)[1])
    return dict(status='format_error',errorType=type(exc).__name__)


def collect(now, read=fetch):
    cards = {}
    diagnostics = {}
    for name, url, operation in (
        ('treasury',TREASURY+str(now.year),lambda: rate_cards(now,read)),
        ('fed_h10',FED_WEEKLY,lambda: fed_weekly(read(FED_WEEKLY),now)),
        ('ecb',ECB,lambda: ecb_cards(read(ECB),now))):
        try:
            cards.update(operation())
            diagnostics[name] = {'status':'parsed','requestedURL':url}
        except (ValueError,KeyError,TypeError,OSError,ElementTree.ParseError) as exc:
            diagnostics[name] = dict(failure(exc),requestedURL=url)
    now_utc = datetime.now(timezone.utc).isoformat()
    for card in cards.values():
        card['collectedAt'] = now_utc
    return {'schema':POLICY,'cards':cards,'diagnostics':diagnostics,
            'legacySignals':{key:{'status':'not_mapped'} for key in LEGACY_KEYS},
            'temperature':None,'forecast':None,'legacyReleaseReady':False}
