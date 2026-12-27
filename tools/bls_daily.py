"""Optional calculation for the existing official_links job. No import-time I/O."""
import ast
import json
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone, date
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import build_opener, HTTPRedirectHandler
from zoneinfo import ZoneInfo

SERIES = 'CUUR0000SA0'
URL = 'https://api.bls.gov/publicAPI/v1/timeseries/data/' + SERIES
SOURCE = 'U.S. Bureau of Labor Statistics'
NOTICE = ('BLS.gov cannot vouch for the data or analyses derived from these data '
          'after the data have been retrieved from BLS.gov.')
META = dict(schema='pm-cpi-nsa-yoy-v1', series=SERIES, source=SOURCE, unit='%',
            method='PolarMeter calculation / CPI-U NSA', notice=NOTICE)
MISSING = {'status':'unavailable'}
UTC = timezone.utc
EAST = ZoneInfo('America/New_York')
HOUR = 18
TTL = timedelta(hours=26)
LEDGER = 'bls-calculated/utc.json'
BRANCH = 'refs/heads/data-history'


def require(test):
    if not test:
        raise ValueError('unverified CPI')


def utc(dt):
    require(dt.utcoffset() is not None)
    return dt.astimezone(UTC)


def parse_time(s):
    return utc(datetime.fromisoformat(s.replace('Z', '+00:00')))


def month(s):
    require(re.fullmatch(r'20[0-9]{2}-(0[1-9]|1[0-2])', s))
    return int(s[:4])*12 + int(s[5:])


def month_ok(period, when):
    return 1 <= month(when.astimezone(EAST).strftime('%Y-%m')) - month(period) <= 2


def tenth(n):
    require(n.is_finite())
    return n.quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)


def project(body, received):
    raw = json.loads(body)
    require(raw['status']=='REQUEST_SUCCEEDED' and raw['message']==[])
    series, = raw['Results']['series']
    require(series['seriesID']==SERIES)
    rows = series['data']
    current, = [x for x in rows if x.get('latest')=='true']
    require(all(x.get('latest') in (None,'false','true') for x in rows))
    points = {}
    for x in rows:
        if x['period']=='M13' and x is not current:
            continue
        require(re.fullmatch('M(0[1-9]|1[0-2])', x['period']))
        key = x['year']+'-'+x['period'][1:]
        month(key)
        require(key not in points)
        points[key] = x
    observed = max(points)
    require(points[observed] is current and month_ok(observed,received))
    prior = points[str(int(observed[:4])-1)+observed[4:]]
    for x in (current,prior):
        require(x['footnotes'] in ([{}],[]) and re.fullmatch(r'\d{1,6}\.\d{3}',x['value'])
                and Decimal(x['value'])>0)
    a,b = Decimal(current['value']),Decimal(prior['value'])
    pct = tenth((a-b)*100/b)
    require(-100 < pct < 100)
    # data-history may be public. Keep only the calculated percentage for
    # same-month comparisons. No raw levels, response, hash or secret here.
    calculated = format((a-b)*100/b, '.18f')
    return dict(META,status='ok',observed=observed,value=float(pct),
                retrievedAt=utc(received).isoformat(timespec='milliseconds').replace('+00:00','Z')),calculated


def valid(card, now):
    require(set(card)==set(META)|{'status','observed','value','retrievedAt'})
    require(card['status']=='ok' and all(card[k]==v for k,v in META.items()))
    stamp=parse_time(card['retrievedAt'])
    require(stamp.isoformat(timespec='milliseconds').replace('+00:00','Z')==card['retrievedAt'])
    require(stamp<=now<stamp+TTL and month_ok(card['observed'],stamp) and month_ok(card['observed'],now))
    v=card['value']
    require(type(v) in (int,float) and -100<v<100 and tenth(Decimal(str(v)))==Decimal(str(v)))


def compare(card, market, previous, links, fixed, now):
    valid(card,now)
    period=card['observed']
    rate=Decimal(str(card['value']))
    for data in (previous,links):
        other=data.get('blsCalculatedCpi',{})
        if other.get('status')=='ok':
            require(other['observed']<=period)
            if other['observed']==period:
                require(other['value']==card['value'] and other['series']==SERIES)
        old=data.get('blsCpiU',{})
        if old.get('status')=='ok' and old['observed']==period:
            require(old['series']==SERIES and old['value']==card['value'])
        bis=data['statistics']['rows']['bis_us_cpi_yoy']
        if bis.get('status')=='ok' and bis['observed']==period:
            require(bis['unit']=='%' and bis['series']=='WS_LONG_CPI/M.US.771'
                    and tenth(Decimal(str(bis['value'])))==rate)
    event=market['macroEvents']['us_cpi']
    require(event['status']=='ok')
    for rec in (event['lastRelease'],fixed['us_cpi']):
        when=parse_time(rec['releasedAt'])
        require(when<=now and when<=parse_time(card['retrievedAt']))
        label=re.fullmatch(r'([1-9]|1[012])월 CPI',rec['label'])
        expected=(when.replace(day=1)-timedelta(days=1)).strftime('%Y-%m')
        require(label and int(label[1])==int(expected[5:]) and expected<=period)
        if expected==period:
            values=re.findall(r'전년 대비\s*([+-]?\d+\.\d)%',rec['resultLabel'])
            require(len(values)==1 and Decimal(values[0])==rate)


def can_spend(now, env, fixed, schedules):
    # Do not compete with either unkeyed v2 series on a release day or with
    # unresolved releases. Fail closed when the stored calendar no longer covers today.
    # The approved pre-deployment v1 observation already used this UTC day.
    if now.date() <= date(2026,12,19):
        return False
    weekday=now.weekday()<5
    cron='7 * * * 1-5' if weekday else '17 * * * 0,6'
    if (env.get('GITHUB_EVENT_NAME')!='schedule' or env.get('LINKS_CRON')!=cron
            or env.get('GITHUB_RUN_ATTEMPT')!='1' or env.get('GITHUB_REF')!='refs/heads/main'
            or now.hour!=HOUR or not ((7 if weekday else 17) <= now.minute < 58)):
        return False
    for name in ('us_cpi','us_nonfarm_payrolls'):
        dates=[parse_time(t) for t,_ in schedules[name]]
        last=parse_time(fixed[name]['releasedAt'])
        if (not dates or max(dates)<=now or last>now or last not in dates
                or any(t.date()==now.date() or last<t<=now for t in dates)):
            return False
    return True


class Direct(HTTPRedirectHandler):
    def redirect_request(self,*args):
        return None


def fetch():
    # Single GET, no redirects, retries or registration key.
    try:
        response=build_opener(Direct()).open(URL,timeout=8)
    except HTTPError as exc:
        exc.close()
        raise
    with response as res:
        require(res.status==200 and res.geturl()==URL)
        data=res.read(256001)
        require(0<len(data)<=256000)
        return data


def run(links, market, previous, fixed, schedules, env, ledger, request, clock):
    now=utc(clock())
    state=ledger.read()
    today=now.date().isoformat()
    if state:
        require(set(state)=={'day','last','card'} and date.fromisoformat(state['day'])<=now.date())
        if state['last']:
            month(state['last']['month'])
            require(set(state['last'])==set(META)|{'month','calculatedYoY','retrievedAt'})
            require(all(state['last'][k]==v for k,v in META.items()))
            require(re.fullmatch(r'-?\d{1,2}\.\d{18}',state['last']['calculatedYoY']))
    last=state.get('last')
    eligible=can_spend(now,env,fixed,schedules)
    if state.get('day')==today or not eligible:
        card=state.get('card')
        if not card:
            return dict(MISSING)
        stamp=parse_time(card['retrievedAt'])
        if now>=stamp+TTL or not month_ok(card['observed'],now):
            return dict(MISSING)
        event=market['macroEvents']['us_cpi']
        if event.get('status')!='ok' or not event.get('lastRelease'):
            return dict(MISSING)
        for rec in (event['lastRelease'],fixed['us_cpi']):
            when=parse_time(rec['releasedAt'])
            period=(when.replace(day=1)-timedelta(days=1)).strftime('%Y-%m')
            if when>stamp or period>card['observed']:
                return dict(MISSING)
        require(last and last['month']==card['observed'] and parse_time(card['retrievedAt']).date().isoformat()==state['day'])
        require(last['retrievedAt']==card['retrievedAt'] and
                tenth(Decimal(last['calculatedYoY']))==Decimal(str(card['value'])))
        compare(card,market,previous,links,fixed,now)
        return card
    # Claim first. If the process dies or the GET fails the day remains spent.
    claim=dict(day=today,last=last,card=None)
    ledger.save(claim)
    before=utc(clock())
    require(before.date()==now.date() and can_spend(before,env,fixed,schedules))
    body=request()
    received=utc(clock())
    require(before<=received<before+timedelta(minutes=2) and received.date()==before.date() and received.hour==HOUR)
    card,calculated=project(body,received)
    if last:
        require(last['month']<=card['observed'])
        if last['month']==card['observed']:
            require(last['calculatedYoY']==calculated)
    compare(card,market,previous,links,fixed,received)
    ledger.save(dict(day=today,last=dict(META,month=card['observed'],calculatedYoY=calculated,
                                      retrievedAt=card['retrievedAt']),card=card))
    return card


def git(*args, env=None, data=None):
    return subprocess.run(['git',*args],input=data,env=env,capture_output=True,
                          check=True,timeout=18).stdout


def head(branch):
    git('fetch','--quiet','--no-tags','--depth=1','origin',branch)
    return git('rev-parse','FETCH_HEAD').decode().strip()


class History:
    """A single path on the existing data-history branch, never in Pages."""
    def read(self):
        self.base=head(BRANCH)
        if not git('ls-tree',self.base,'--',LEDGER):
            return {}
        state=json.loads(git('cat-file','blob',self.base+':'+LEDGER))
        require(type(state) is dict and state)
        return state

    def save(self, state):
        with TemporaryDirectory(dir=os.environ['RUNNER_TEMP']) as tmp:
            env=dict(os.environ,GIT_INDEX_FILE=tmp+'/index')
            git('read-tree',self.base,env=env)
            blob=git('hash-object','-w','--stdin',data=json.dumps(state,allow_nan=False).encode()).decode().strip()
            git('update-index','--add','--cacheinfo','100644,'+blob+','+LEDGER,env=env)
            tree=git('write-tree',env=env).decode().strip()
            require(git('diff-tree','--no-commit-id','--name-only','-r',self.base+'^{tree}',tree).decode().strip()==LEDGER)
            commit=git('-c','user.name=github-actions[bot]','-c','user.email=41898282+github-actions[bot]@users.noreply.github.com',
                       'commit-tree',tree,'-p',self.base,'-m','Record CPI daily status '+state['day']).decode().strip()
            # Only a successful fast-forward wins. An identical concurrent commit
            # reported "up to date" is NOT a new claim. No history rewrite or retry.
            # Only advance the exact existing tip by one child. The lease also
            # rejects a branch deleted between fetch and push.
            parent=git('cat-file','-p',commit).split(b'\n\n',1)[0].splitlines()
            require([x for x in parent if x.startswith(b'parent ')]==[b'parent '+self.base.encode()])
            status=git('push','--porcelain','--force-with-lease='+BRANCH+':'+self.base,
                       'origin',commit+':'+BRANCH).decode().splitlines()
            require(sum(line.startswith(' \t'+commit+':'+BRANCH+'\t') for line in status)==1)
            self.base=commit


def registry(path):
    tree=ast.parse(Path(path).read_text(encoding='utf-8'))
    keep={'LAST_MACRO_RELEASES','SCHEDULED_MACRO_EVENTS'}
    values={n.targets[0].id:ast.literal_eval(n.value) for n in tree.body
            if isinstance(n,ast.Assign) and isinstance(n.targets[0],ast.Name)
            and n.targets[0].id in keep}
    return values['LAST_MACRO_RELEASES'],values['SCHEDULED_MACRO_EVENTS']


def for_job(links):
    try:
        fixed,schedules=registry(Path(__file__).with_name('polarmeter_cache_snapshot.py'))
        base=head('refs/heads/gh-pages')
        prior=json.loads(git('cat-file','blob',base+':official-links.json'))
        market=json.loads(git('cat-file','blob',base+':market-snapshot-latest.json'))
        card=run(links,market,prior,fixed,schedules,os.environ,History(),fetch,lambda:datetime.now(UTC))
        if card['status']=='ok':
            Path(os.environ['RUNNER_TEMP'],'bls-source-tip').write_text(base)
        return card
    except Exception:
        # Do not emit raw response, identifiers, error bodies, or stale numbers.
        return dict(MISSING)
