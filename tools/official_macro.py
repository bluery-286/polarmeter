"""Internal only. Import with 통합후보-1219 on sys.path. No automatic fetch."""
import csv
import hashlib
import io
import json
import math
import re
from datetime import date, datetime, timezone
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import build_opener, HTTPRedirectHandler
from zoneinfo import ZoneInfo

from official_cards import POLICY, LEGACY_KEYS
from public_market_sources import TableRows, observations

URLS = {
    "bis_fx": "https://stats.bis.org/api/v2/data/dataflow/BIS/WS_XRU/1.0/D.KR.KRW.A?lastNObservations=5&format=csv",
    "bis_rate": "https://stats.bis.org/api/v2/data/dataflow/BIS/WS_CBPOL/1.0/D.KR+US?lastNObservations=5&format=csv",
    "bis_cpi": "https://stats.bis.org/api/v2/data/dataflow/BIS/WS_LONG_CPI/1.0/M.KR+US.771?lastNObservations=3&format=csv",
    "effr": "https://markets.newyorkfed.org/api/rates/unsecured/effr/last/5.json",
    "bok_list": "https://www.bok.or.kr/portal/singl/baseRate/list.do?dataSeCd=01&menuNo=200643"
}
# ID, label. The provider's rate series and the BOK change history are distinct.
SERIES = {
    'bis_fx': {'KR': ('bis_krw_per_usd', 'BIS 달러당 원화 일별 환율')},
    'bis_rate': {'KR': ('bis_kr_policy', 'BIS 한국 기준금리'),
                 'US': ('bis_us_policy_mid', 'BIS 미국 정책금리 목표 범위 중간값')},
    'bis_cpi': {'KR': ('bis_kr_cpi_yoy', 'BIS 한국 소비자물가 전년 동월비'),
                'US': ('bis_us_cpi_yoy', 'BIS 미국 소비자물가 전년 동월비')},
    'effr': {'US': ('nyfed_effr', '뉴욕 연은 실효 연방기금금리')},
    'bok_list': {'KR': ('bok_change', '한국은행 기준금리 변경 이력')},
}
LIMIT = 2_000_000


class DirectOnly(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch(name):
    url = URLS[name]
    with build_opener(DirectOnly()).open(url, timeout=8) as r:
        if r.status != 200 or r.geturl() != url:
            raise ValueError('response')
        data = r.read(LIMIT + 1)
        return data, datetime.now(timezone.utc)


def parse(name, text):
    # Yield the reference period, value (None = reported missing), and revision flag.
    if name == 'effr':
        for row in json.loads(text)['refRates']:
            if row['type'] != 'EFFR' or type(row['percentRate']) not in (float, int):
                raise ValueError('rate')
            flag = row['revisionIndicator']
            if flag not in ('', 'Y'):
                raise ValueError('revision')
            yield 'US', row['effectiveDate'], row['percentRate'], flag == 'Y'
    elif name == 'bok_list':
        tables = re.findall(r'<table\b[^>]*>\s*<caption>\s*한국은행 기준금리 추이\s*</caption>(.*?)</table>', text, re.S)
        if len(tables) != 1:
            raise ValueError('table')
        parser = TableRows()
        parser.feed(tables[0])
        parser.close()
        if parser.rows[:1] != [['변경일자', '기준금리']]:
            raise ValueError('heading')
        for year, monthday, rate in parser.rows[1:]:
            stamp = datetime.strptime(year+' '+monthday, '%Y %m월 %d일').date()
            if stamp >= date(2008, 3, 7):
                yield 'KR', stamp.isoformat(), float(rate), None
    else:
        reader = csv.DictReader(io.StringIO(text), strict=True)
        if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError('columns')
        fields = {'bis_fx': {'FREQ': 'D', 'CURRENCY': 'KRW', 'COLLECTION': 'A'},
                  'bis_rate': {'FREQ': 'D', 'UNIT_MEASURE': '368'},
                  'bis_cpi': {'FREQ': 'M', 'UNIT_MEASURE': '771'}}[name]
        for row in reader:
            if (None in row or None in row.values() or row['UNIT_MULT'] != '0'
                    or row['OBS_CONF'] != 'F' or any(row[k] != v for k, v in fields.items())):
                raise ValueError('BIS series')
            raw = row['OBS_VALUE']
            if row['OBS_STATUS'] == 'M' and raw in ('NaN', ''):
                val = None
            elif row['OBS_STATUS'] == 'A':
                val = float(raw)
            else:
                raise ValueError('BIS status')
            yield row['REF_AREA'], row['TIME_PERIOD'], val, None


def card_values(name, points, today):
    monthly = name == 'bis_cpi'
    event = name == 'bok_list'
    periods = sorted(points, reverse=True)
    if not periods:
        return dict(status='unavailable', reason='missing_series')
    day = periods[0]
    value, revision = points[day]
    as_of = day.isoformat()[:7 if monthly else 10]
    if value is None:
        return dict(status='unavailable', reason='missing_latest', asOf=as_of)
    if len(periods) < 2 or points[periods[1]][0] is None:
        return dict(status='unavailable', reason='missing_previous', asOf=as_of)
    prev = periods[1]
    gap = (day.year - prev.year) * 12 + day.month - prev.month
    if monthly and gap != 1:
        return dict(status='unavailable', reason='month_gap', asOf=as_of)
    age = (today.year - day.year) * 12 + today.month - day.month
    # Screening cutoffs, not publisher guarantees or a trading calendar.
    limit = 4 if name == 'effr' else 10
    if not event and (age >= 3 if monthly else (today - day).days > limit):
        return dict(status='stale', asOf=as_of)
    result = observations([(d, points[d][0]) for d in (day, prev)], today, (today-day).days)
    result.update(asOf=as_of, previousAsOf=prev.isoformat()[:7 if monthly else 10],
                  revised=revision, status='event_only' if event else 'ok')
    result['change'] = round(result['change'], 10)
    return result


def decode(name, data, received):
    if not data or len(data) > LIMIT or received.utcoffset() is None:
        raise ValueError('payload or time')
    groups = {area: {} for area in SERIES[name]}
    dates = {area: received.astimezone(ZoneInfo('Asia/Seoul' if area == 'KR' else 'America/New_York')).date()
             for area in groups}
    for area, period, value, revised in parse(name, data.decode('utf-8-sig')):
        day = date.fromisoformat(period + ('-01' if name == 'bis_cpi' else ''))
        if (period != day.isoformat()[:7 if name == 'bis_cpi' else 10] or day > dates[area]
                or day in groups[area] or (value is not None and (not math.isfinite(value)
                or (name == 'bis_fx' and value <= 0)))):
            raise ValueError('observation')
        groups[area][day] = value, revised
    cards = {}
    for area, (key, label) in SERIES[name].items():
        obs = card_values(name, groups[area], dates[area])
        cards[key] = dict(obs, policy=POLICY, label=label, source=URLS[name],
                          unit='KRW/USD' if name == 'bis_fx' else '%',
                          changeUnit='KRW/USD' if name == 'bis_fx' else '%p',
                          period={'bis_cpi': 'month', 'bok_list': 'change_date'}.get(name, 'day'),
                          collectedAt=received.astimezone(timezone.utc).isoformat(),
                          releaseTime=None, publishAllowed=False)
    return cards


def extend(base, read=fetch):
    """Return a separate internal bundle. The caller supplies existing cards once."""
    if (base['schema'] != POLICY or base['legacyReleaseReady'] is not False
            or base['temperature'] is not None or base['forecast'] is not None
            or base['legacySignals'] != {k: {'status': 'not_mapped'} for k in LEGACY_KEYS}):
        raise ValueError('not a standalone v2 candidate')
    cards = dict(base['cards'])
    diagnostics = dict(base['diagnostics'])
    if set(URLS) & diagnostics.keys() or any(key in cards for by_area in SERIES.values()
                                             for key, label in by_area.values()):
        raise ValueError('duplicate macro input')
    for name, url in URLS.items():
        info = diagnostics[name] = dict(requestedURL=url)
        try:
            body, received = read(name)
            info.update(httpStatus=200, receivedAt=received.isoformat(), size=len(body),
                        sha256=hashlib.sha256(body).hexdigest())
            added = decode(name, body, received)
            cards.update(added)
            info.update(status='parsed')
        except HTTPError as exc:
            info.update(status='http_error', httpStatus=exc.code)
            exc.close()
        except (OSError, HTTPException) as exc:
            info.update(status='transport_error', errorType=type(exc).__name__)
        except (KeyError, ValueError, TypeError, OverflowError, csv.Error) as exc:
            info.update(status='format_error', errorType=type(exc).__name__)
    return dict(base, cards=cards, diagnostics=diagnostics)

