"""Only a regular slot may absorb a verified, delayed market recovery."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path

from bls_daily import git, head

MIN = timedelta(minutes=1)


def instant(value):
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.utcoffset() is None:
        raise ValueError('ambiguous clock')
    return dt.astimezone(timezone.utc)


def batches(doc):
    for group in ('markets', 'supplement'):
        yield from doc[group].values()


def readable(links):
    """No release inside the 72-hour window is normal (holidays). Only a run that read no source at all is a failure."""
    return any(g['status'] not in ('failed', 'invalid') for g in batches(links))


def live(group, now):
    """Whether a public batch still has a release the app would show. An expired one cannot be lost."""
    from verified_releases import kr_day_start, v3
    return any(now - (v3.release_date(r['publishedAt']) if 'publishedAt' in r
                      else kr_day_start(datetime.fromisoformat(r['releaseDate']))) <= v3.WINDOW
               for r in group['items'])


def published():
    """The links file that is public now. A failed read stops the job, so nothing is overwritten."""
    return json.loads(git('cat-file', 'blob', head('refs/heads/gh-pages') + ':official-links.json'))


def begin(now):
    recovery = os.environ['GITHUB_EVENT_NAME'] == 'workflow_dispatch'
    if recovery and os.environ['LINKS_ONLY'] == 'yes':
        return None
    base = head('refs/heads/gh-pages')
    prior = json.loads(git('cat-file', 'blob', base + ':official-links.json'))
    if prior['schema'] != 'official-news-links-v3':
        raise ValueError('unexpected baseline')
    last = max(instant(g['collectedAt']) for g in batches(prior) if g.get('collectedAt'))   # also when no release is listed
    slot = now.replace(minute=7 if now.weekday() < 5 else 17, second=0, microsecond=0)
    if now < slot:
        prev = now - 60*MIN
        slot = prev.replace(minute=7 if prev.weekday() < 5 else 17, second=0, microsecond=0)
    if recovery:
        if os.environ['REGULAR_SLOT'] != slot.strftime('%Y-%m-%dT%H:%M:00.000Z'):
            raise SystemExit(0)
        raw = git('cat-file', 'blob', base + ':market-snapshot-latest.json')
        stamp = instant(json.loads(raw)['generatedAt'])
        if (sha256(raw).hexdigest() != os.environ['LINKS_PROOF']
                or not slot + 8*MIN <= stamp <= now <= slot + 50*MIN
                or now - stamp > 15*MIN or now - last < 60*MIN
                or slot.hour == 18):
            raise SystemExit(0)
    if last > now or (last >= slot and slot.hour != 18):
        raise SystemExit(0)
    Path(os.environ['RUNNER_TEMP'], 'links-base').write_text(base)
    return prior


def preserve(prior, links, audit):
    if prior is None:
        return
    from verified_releases import retain_on_timeout
    now = datetime.now(timezone.utc)
    kept = retain_on_timeout(prior, links, audit, now)
    if os.environ['GITHUB_EVENT_NAME'] != 'workflow_dispatch':
        return
    if (prior.get('blsCalculatedCpi', {}).get('status') == 'ok'
            and links['blsCalculatedCpi'] != prior['blsCalculatedCpi']):
        raise ValueError('CPI lost')
    for group in ('markets', 'supplement'):
        for k, old in prior[group].items():
            if group == 'supplement' and k in kept:
                continue
            if links[group][k]['status'] in ('failed', 'invalid', 'unconfirmed') and live(old, now):
                raise ValueError('lost links')
    if (links['treasuryCmt']['status'] != 'ok'
            or any(old['status'] == 'ok' and links['statistics']['rows'][k]['status'] != 'ok'
                   for k, old in prior['statistics']['rows'].items())):
        raise ValueError('incomplete recovery')
