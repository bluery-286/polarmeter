"""Display selected BIS statistics and an optional OFR projection. Never include the internal comparison bundle."""
import csv
import math
from datetime import datetime, timezone
from http.client import HTTPException
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

import index_cards as idx
import ofr_display
import official_macro as macro

CREDIT = 'Source: Bank for International Settlements (BIS).'
TERMS = 'https://data.bis.org/help/legal'
NOTICE = 'Translation is not an official BIS translation. No endorsement or affiliation. No extra charge.'
# Only original public observations. No API responses, diagnostics, forecasts or changes.
SERIES = {
    'bis_us_neer_broad': ('WS_EER/D.N.B.US', '2020=100'),
    'bis_us_policy_mid': ('WS_CBPOL/D.US', '%'),
    'bis_kr_policy': ('WS_CBPOL/D.KR', '%'),
    'bis_kr_cpi_yoy': ('WS_LONG_CPI/M.KR.771', '%'),
    'bis_us_cpi_yoy': ('WS_LONG_CPI/M.US.771', '%'),
}
SOURCES = {'eer': ('bis_us_neer_broad',), 'bis_rate': ('bis_us_policy_mid','bis_kr_policy'),
           'bis_cpi': ('bis_kr_cpi_yoy','bis_us_cpi_yoy')}


def read_source(name):
    if name in ('eer', 'ofr'):
        return idx.fetch(idx.BIS if name == 'eer' else idx.OFR).encode(), datetime.now(timezone.utc)
    return macro.fetch(name)


def keep_last(stats, prior):
    """BIS is down: go on showing the last published row, with its own dates. The app calls it old after 72 hours.

    An outage there must not hold back the official links (2026-12-23: one BIS outage froze them overnight).
    """
    old = prior.get('statistics') if isinstance(prior, dict) else None
    if not isinstance(old, dict) or old.get('schema') != stats['schema'] or not isinstance(old.get('rows'), dict):
        return stats
    for key, row in stats['rows'].items():
        last = old['rows'].get(key)
        if row == {'status': 'unavailable'} and isinstance(last, dict) and last.get('status') in ('ok', 'stale'):
            stats['rows'][key] = dict(last)
    return stats


def statistics(read=read_source):
    rows = {}
    for source, ids in SOURCES.items():
        try:
            body, at = read(source)
            if at.utcoffset() is None:
                raise ValueError('missing timezone')
            stamp = at.astimezone(timezone.utc).isoformat(timespec='seconds')
            if source == 'eer':
                # Schema, confidentiality, status, period, level and unit checks before projection.
                current = idx.bis(body.decode('utf-8-sig'), at.astimezone(ZoneInfo('America/New_York')).date())
            else:
                current = macro.decode(source, body, at)
            for key in ids:
                c = current.get(key, {})
                state = c.get('status')
                if state == 'stale':
                    rows[key] = dict(status='stale', observed=c['asOf'], collected=stamp)
                elif (state == 'ok' and type(c.get('price')) in (float, int) and math.isfinite(c['price'])
                      and c.get('source') == (idx.BIS if source == 'eer' else macro.URLS[source])
                      and c.get('unit') == ('지수점 (2020=100)' if source == 'eer' else '%')
                      and c.get('period', 'day' if source == 'eer' else None) == ('month' if source == 'bis_cpi' else 'day')):
                    series, unit = SERIES[key]
                    rows[key] = dict(status='ok', series=series, unit=unit, value=c['price'],
                                     collected=stamp, observed=c['asOf'])
        except HTTPError as exc:
            exc.close()
        except (OSError, HTTPException, ValueError, TypeError, KeyError, OverflowError, csv.Error):
            pass
        for key in ids:
            rows.setdefault(key, {'status': 'unavailable'})
    result = dict(schema='bis-display-v1', attribution=CREDIT, terms=TERMS, notice=NOTICE, rows=rows,
                  translationKo='한국어 번역은 BIS 공식 번역이 아닙니다.',
                  cadence={'WS_EER': 'daily, usually updated weekly', 'WS_CBPOL': 'daily, usually updated weekly',
                           'WS_LONG_CPI': 'monthly, usually updated in the last week of the month'})
    ofr = ofr_display.project(read)
    if ofr:
        result['ofr'] = ofr
    return result
