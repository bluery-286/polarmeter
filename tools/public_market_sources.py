"""Independent daily public-data candidate, without legacy provider/cache fallback."""
from datetime import date, datetime
from html.parser import HTMLParser
from math import isfinite
from urllib.request import urlopen
from xml.etree import ElementTree

FED = 'https://www.federalreserve.gov'
TREASURY = 'https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml?data=daily_treasury_yield_curve&field_tdr_date_value='
FX = FED + '/Releases/H10/Hist/dat00_ko.htm'
DOLLAR = FED + '/releases/h10/summary/jrxwtfb_nb.htm'
POLICY = 'public-official-daily-v1'
LEGACY_KEYS = ('sp500', 'nasdaq100', 'vix', 'usd_krw', 'us10y', 'dxy', 'wti', 'gold',
               'soxx', 'smh', 'iwm', 'eem', 'kr_samsung', 'kospi', 'kosdaq')


class TableRows(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.row = None
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == 'tr':
            self.row = []
        elif tag in ('td', 'th') and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ('td', 'th') and self.cell is not None:
            self.row.append(''.join(self.cell).strip())
            self.cell = None
        elif tag == 'tr' and self.row is not None:
            self.rows.append(self.row)
            self.row = None


def observations(rows, now, max_age):
    points = {}
    for day, raw in rows:
        if day > now:
            raise ValueError('future observation')
        if raw in ('ND', 'N/A', 'n.a.', '', None):
            continue
        value = float(raw)
        if not isfinite(value):
            raise ValueError('non-finite observation')
        if day in points and points[day] != value:
            raise ValueError('conflicting observation')
        points[day] = value
    dates = sorted(points)
    if len(dates) < 2:
        raise ValueError('insufficient observations')
    current, previous = dates[-1], dates[-2]
    return dict(status='ok' if (now-current).days <= max_age else 'stale',
                asOf=current.isoformat(), price=points[current], previousAsOf=previous.isoformat(),
                change=points[current]-points[previous], policy=POLICY)


def h10(text, marker, now):
    if marker not in text:
        raise ValueError('unexpected series')
    parser = TableRows()
    parser.feed(text)
    rows = []
    for cells in parser.rows:
        if len(cells) != 2:
            continue
        try:
            day = datetime.strptime(cells[0], '%d-%b-%y').date()
        except ValueError:
            continue
        rows.append((day, cells[1]))
    return observations(rows, now, 10)


def treasury(text, now):
    root = ElementTree.fromstring(text)
    ns = {'a': 'http://www.w3.org/2005/Atom',
          'm': 'http://schemas.microsoft.com/ado/2007/08/dataservices/metadata',
          'd': 'http://schemas.microsoft.com/ado/2007/08/dataservices'}
    rows = []
    for row in root.findall('a:entry/a:content/m:properties', ns):
        day = row.findtext('d:NEW_DATE', namespaces=ns)
        value = row.findtext('d:BC_10YEAR', namespaces=ns)
        if day is None:
            raise ValueError('missing date')
        rows.append((date.fromisoformat(day[:10]), value))
    return observations(rows, now, 4)


def fetch(url):
    with urlopen(url, timeout=10) as response:
        if response.geturl() != url:
            raise ValueError('unexpected redirect')
        data = response.read(4_000_001)
        if len(data) > 4_000_000:
            raise ValueError('response too large')
        return data.decode('utf-8')


def collect(now, read=fetch):
    specs = {
        'usd_krw': (FX, 'Fed H.10 뉴욕 정오 원/달러', lambda text: h10(text, 'Historical Rates for the South Korean Won', now)),
        'us10y': (TREASURY + str(now.year), 'US Treasury 10년 만기 고정 수익률', lambda text: treasury(text, now)),
        'fed_broad_usd': (DOLLAR, 'Fed 광의 달러지수 (DXY와 다른 지수)', lambda text: h10(text, 'Nominal Broad Dollar Index - Daily Index', now)),
    }
    result = {key: {'status': 'unavailable', 'reason': 'public_use_not_confirmed'} for key in LEGACY_KEYS}
    for key, (url, label, parse) in specs.items():
        try:
            value = parse(read(url))
        except (ValueError, OSError, ElementTree.ParseError):
            value = {'status': 'unavailable', 'reason': 'source_unavailable'}
        result[key] = dict(value, source=url, label=label, policy=POLICY)
    # A broad-index observation does not stand in for ICE DXY.
    return {'schema': POLICY, 'signals': result, 'temperature': None, 'forecast': None,
            'legacyReleaseReady': False}
