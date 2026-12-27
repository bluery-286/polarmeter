#!/usr/bin/env python3
"""Thermometer v1. PYTHONPATH=tools python3 tools/polarmeter_thermo_contract.py (synthetic prices, no network)"""
import math
import random
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import polarmeter_thermo as t

ZONE = {'^KS11': 'Asia/Seoul', '^GSPC': 'America/New_York', '^VIX': 'America/New_York'}


def days(n, end=date(2026, 12, 22)):
    out = []
    while len(out) < n:
        if end.weekday() < 5:
            out.append(end)
        end -= timedelta(days=1)
    return out[::-1]


def chart(symbol, n=2400, seed=1, drift=0.0, null_last=False, drop=None, end=date(2026, 12, 22)):
    rng, price, stamps, closes = random.Random(seed), 100.0, [], []
    zone = ZoneInfo(ZONE[symbol])
    calendar = days(n, end)
    for i, day in enumerate(calendar):
        price *= math.exp(rng.gauss(0, 0.01) + (drift if i >= n - 30 else 0))
        stamps.append(int(datetime(day.year, day.month, day.day, 9, 30, tzinfo=zone).timestamp()))
        closes.append(None if (null_last and i == n - 1) or (drop and day.isoformat() == drop) else price)
    last = calendar[-1]
    return {'chart': {'result': [{'timestamp': stamps, 'indicators': {'quote': [{'close': closes}]}, 'meta': {
        'exchangeTimezoneName': ZONE[symbol], 'regularMarketPrice': price,
        'regularMarketTime': int(datetime(last.year, last.month, last.day, 15, 45, tzinfo=zone).timestamp())}}]}}


def feed(**charts):
    table = {'^KS11': chart('^KS11'), '^GSPC': chart('^GSPC', seed=2), '^VIX': chart('^VIX', seed=3)}
    table.update({'^' + key: value for key, value in charts.items()})

    def fetch(url):
        value = table[next(s for s in table if s.replace('^', '%5E') in url)]
        if isinstance(value, Exception):
            raise value
        return value
    return fetch


def run(fetch, previous=None, now=datetime(2026, 12, 22, 22, 0, tzinfo=timezone.utc)):
    snapshot = {}
    t.apply_thermo(snapshot, previous, now, fetch)
    return snapshot


base = run(feed())
for market in ('kr', 'us'):
    b = base['marketThermo'][market]
    assert b['status'] == 'ok' and b['sessionDate'] == '2026-12-22' and b['settled'] is True, b
    assert 0 <= b['value'] <= 100 and set(b['parts']) == set(t.PARTS) and len(b['recent']) == 8
    assert b['recent'][-1]['value'] == b['value']

# rises run hot, falls run cold
hot = run(feed(GSPC=chart('^GSPC', seed=2, drift=0.012)))['marketThermo']['us']['value']
cold = run(feed(GSPC=chart('^GSPC', seed=2, drift=-0.012)))['marketThermo']['us']['value']
assert hot > 70 and cold < 15, (hot, cold)

# the rolling percentile equals the plain definition, ties and gaps included
rng = random.Random(5)
xs = [None if rng.random() < 0.05 else rng.randrange(40) for _ in range(1100)]
for i, got in enumerate(t.percentiles(xs)):
    window = [v for v in xs[max(0, i - 749):i + 1] if v is not None]
    want = None if xs[i] is None or len(window) < 250 else 100 * (sum(v < xs[i] for v in window) + .5 * sum(v == xs[i] for v in window)) / len(window)
    assert got == want or abs(got - want) < 1e-9, i

# no look-ahead: later days never change an earlier day, and KOSPI ignores the same date's VIX
rows, vix = t.rows_from_chart(chart('^KS11')), t.rows_from_chart(chart('^VIX', seed=3))
full = t.temperatures('kr', rows, vix)[0]
assert t.temperatures('kr', rows[:-5], [v for v in vix if v[0] <= rows[-6][0]])[0][-1] == full[-6]
shock = vix[:-1] + [(vix[-1][0], 900.0)]
assert t.temperatures('kr', rows, shock)[0][-1] == full[-1]
assert t.readings('us', rows, shock)['vix'][-1] == -900.0 and t.readings('kr', rows, shock)['vix'][-1] != -900.0

# exactly enough history gives the same answer as a longer one (RSI start-up excepted, which has decayed)
assert abs(t.temperatures('kr', rows[-t.MIN_SESSIONS:], vix)[0][-1] - full[-1]) < 1e-6

# null last bar: the quote fills it. A dropped finished bar: the settled close published before fills it.
assert run(feed(KS11=chart('^KS11', null_last=True)))['marketThermo']['kr'] == base['marketThermo']['kr']
dropped = chart('^KS11', drop='2026-12-18')
assert '2026-12-18' not in [r['date'] for r in run(feed(KS11=dropped))['marketThermo']['kr']['recent']]
fixed = run(feed(KS11=dropped), base)['marketThermo']['kr']
assert '2026-12-18' in [r['date'] for r in fixed['recent']] and abs(fixed['value'] - base['marketThermo']['kr']['value']) <= 1
live = {'marketThermo': {**base['marketThermo'], 'kr': {**base['marketThermo']['kr'], 'recent': [
    {**r, 'settled': False} for r in base['marketThermo']['kr']['recent']]}}}
assert '2026-12-18' not in [r['date'] for r in run(feed(KS11=dropped), live)['marketThermo']['kr']['recent']]

# the newest finished session can be the missing one (review 1): it stays, and stays for the next day too
short = run(feed(KS11=chart('^KS11', end=date(2026, 12, 21))), base)['marketThermo']
assert short['kr']['sessionDate'] == '2026-12-22' and abs(short['kr']['value'] - base['marketThermo']['kr']['value']) <= 1
gap = run(feed(KS11=chart('^KS11', n=2401, end=date(2026, 12, 23), drop='2026-12-22')), {'marketThermo': short},
          now=datetime(2026, 12, 23, 22, tzinfo=timezone.utc))['marketThermo']['kr']
assert [r['date'] for r in gap['recent']][-3:] == ['2026-12-21', '2026-12-22', '2026-12-23']

# a session Yahoo dropped before we ever published it: the official close fills it, a live or Yahoo row does not
closes = {r['date']: r['close'] for r in base['marketThermo']['kr']['recent']}
def official(source='naver_index_price', daily=None):
    out: dict = {}
    t.apply_thermo(out, None, datetime(2026, 12, 22, 21, 50, tzinfo=timezone.utc), feed(KS11=dropped), daily or (lambda: {d: {'close': c, 'source': source} for d, c in closes.items()}))
    return out['marketThermo']['kr']
assert '2026-12-18' in [r['date'] for r in official()['recent']] and abs(official()['value'] - base['marketThermo']['kr']['value']) <= 1
assert '2026-12-18' not in [r['date'] for r in official('yahoo_chart')['recent']]
assert t.official_closes({'2026-12-22': {'close': 1.0, 'source': 'naver_index_price'}}, datetime(2026, 12, 22, 5, tzinfo=timezone.utc)) == []
def broken(): raise OSError('x')
for daily in (broken, lambda: None, lambda: {'bad': {'close': 1, 'source': 'naver_index_price'}}, lambda: {}):
    assert official(daily=daily) == run(feed(KS11=dropped))['marketThermo']['kr']
# an index that stopped while VIX goes on is not "ok"; a ten-day holiday run is
assert run(feed(KS11=chart('^KS11', end=date(2026, 12, 1))))['marketThermo']['kr'] == {'status': 'unavailable', 'reason': 'index_stale'}
assert run(feed(KS11=chart('^KS11', end=date(2026, 12, 14))))['marketThermo']['kr']['status'] == 'ok'

# NYSE early close: settled from 13:20 New York, not 16:20
assert t.is_settled('us', '2026-12-24', datetime(2026, 12, 24, 18, 20, tzinfo=timezone.utc))
assert not t.is_settled('us', '2026-12-24', datetime(2026, 12, 24, 18, 19, tzinfo=timezone.utc))
assert not t.is_settled('us', '2026-12-23', datetime(2026, 12, 23, 21, 19, tzinfo=timezone.utc))
assert t.is_settled('kr', '2026-12-22', datetime(2026, 12, 22, 6, 50, tzinfo=timezone.utc))

# in session: not settled
noon = run(feed(), now=datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc))['marketThermo']['kr']
assert noon['settled'] is False and noon['recent'][-1]['settled'] is False and noon['recent'][-2]['settled'] is True

# an in-session value is carried only while that session is open, and the settled closes survive the outage
morning = {'marketThermo': {**base['marketThermo'], 'kr': noon}}
assert run(feed(KS11=OSError('x')), morning, datetime(2026, 12, 22, 5, tzinfo=timezone.utc))['marketThermo']['kr']['carried'] is True
closed = run(feed(KS11=OSError('x')), morning)
assert closed['marketThermo']['kr'] == {'status': 'unavailable', 'reason': 'OSError', 'recent': noon['recent']}
assert run(feed(KS11=OSError('x')), closed)['marketThermo']['kr'] == closed['marketThermo']['kr']

# a carried block ages out too, whether the feed froze or failed (review 2)
frozen = feed(KS11=chart('^KS11'))
for fetch, reason in ((frozen, 'index_stale'), (feed(KS11=OSError('x')), 'OSError')):
    kept = run(fetch, base, datetime(2027, 1, 2, 5, tzinfo=timezone.utc))['marketThermo']['kr']
    assert (kept['status'], kept.get('carried')) == (('ok', None) if reason == 'index_stale' else ('ok', True))
    aged = run(fetch, base, datetime(2027, 1, 4, 22, tzinfo=timezone.utc))['marketThermo']['kr']
    assert aged == {'status': 'unavailable', 'reason': reason, 'recent': base['marketThermo']['kr']['recent']}, aged

# failures: one market down never touches the other; the last good block is carried and says so
down = run(feed(KS11=OSError('x')), base)['marketThermo']
assert down['kr'] == {**base['marketThermo']['kr'], 'carried': True, 'reason': 'OSError'} and down['us'] == base['marketThermo']['us']
assert run(feed(KS11=OSError('x')))['marketThermo']['kr'] == {'status': 'unavailable', 'reason': 'OSError'}
for bad in ({}, {'chart': {'result': None}}, chart('^KS11', n=900), OSError('x')):
    assert run(feed(KS11=bad))['marketThermo']['kr']['status'] == 'unavailable'
assert run(feed(VIX=OSError('x')))['marketThermo']['us']['reason'] == 'not_enough_history'
assert run(feed(VIX=chart('^VIX', end=date(2026, 12, 10))))['marketThermo']['us']['reason'] == 'vix_stale'
for junk in ({'marketThermo': 'x'}, {'marketThermo': {'formulaVersion': 'thermo-v1', 'kr': {'recent': [1, None, {'date': 3, 'settled': True}]}}}):
    assert run(feed(), junk)['marketThermo']['kr'] == base['marketThermo']['kr']
other = {'marketThermo': {**base['marketThermo'], 'formulaVersion': 'thermo-v0'}}
assert run(feed(KS11=OSError('x')), other)['marketThermo']['kr']['status'] == 'unavailable'
# the public payload keeps the block unchanged, so the next run can read it back
from polarmeter_free_cache_worker import sanitize_public_snapshot
assert sanitize_public_snapshot({'generatedAt': '2026-12-22T21:50:00Z', **base})['marketThermo'] == base['marketThermo']
print('PASS thermometer v1 contract')
