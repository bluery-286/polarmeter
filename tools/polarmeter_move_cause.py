#!/usr/bin/env python3
"""Why the market moved, on a big-move day (2026-12-04 형: "급변이 있을때 이렇게 이유를 달아줘야").

On 12-04 KOSPI fell 5% on a WSJ report that OpenAI's revenue had stalled. The app showed −5.0% but the reason
sat in a folded section and in a news list where 20-hour-old Middle East stories ranked above the crash story.

`apply_move_cause(snapshot, now)` attaches `moveCause`: for each market (KR, US) whose index moved at least
LIVE_BIG_MOVE_NEWS_PCT today, the same-direction reports of that session from the published news, and the cause
phrase those headlines name ("오픈AI발 충격"), when one can be read from them. It never invents a cause: the
phrase is cut from headlines, the reports are shown as written, and the note says the press named it.
Never raises; any failure leaves `moveCause: None`.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from datetime import datetime, time, timedelta, timezone
from typing import Any, Mapping
from zoneinfo import ZoneInfo

SCHEMA_VERSION = 'polarmeter-move-cause-v1'
KST = ZoneInfo('Asia/Seoul')
NY = ZoneInfo('America/New_York')
MAX_REPORTS = 3
MAX_CAUSE_LEN = 18
GENERIC_FIRST = re.compile(r'미국|미|중국|중|일본|한국|국내|유럽|중동|글로벌|세계|해외|아시아|신흥국|대형|기술|반도체|정부|연준|美|中|日|韓')
MAX_REPORT_AGE = timedelta(hours=14)

MARKETS = (
    # market, index keys with labels, session start (local), zone
    ('KR', (('kospi', '코스피', 'KOSPI'), ('kosdaq', '코스닥', 'KOSDAQ')), time(9, 0), KST),
    ('US', (('sp500', 'S&P 500', 'S&P 500'), ('nasdaq100', '나스닥 100', 'Nasdaq 100')), time(9, 30), NY),
)

QUOTE = '\'"‘’“”'
_X = r'[^' + QUOTE + r'…,\[\]()<>|]'          # '·' allowed inside: "오픈AI·젠슨황 쇼크"
SHOCK = r'(?:충격|쇼크|악재|공포|훈풍|호재|여파)'
QUOTED = r'(?:충격|쇼크|악재|공포|훈풍|호재|여파|우려|리스크)'
END = r'(?=[\s…·,.]|$)'
CAUSE_PATTERNS = (
    # 오픈AI발 충격 / '오픈AI발 쇼크'
    re.compile(r'[' + QUOTE + r']?(?P<x>' + _X + r'{1,14}?)[' + QUOTE + r']?\s*발\s*(?P<s>' + SHOCK + r')'),
    # '오픈AI 쇼크' / 'AI 수익성 우려' (quoted)
    re.compile(r'[' + QUOTE + r'](?P<x>' + _X + r'{1,14}?)\s+(?P<s>' + QUOTED + r')[' + QUOTE + r']'),
    # 오픈AI 쇼크에 / 관세 공포에 / 오픈AI·젠슨황 쇼크,
    re.compile(r'(?:^|[\s' + QUOTE + r'])(?P<x>' + _X + r'{2,14}?)\s*(?P<s>' + SHOCK + r')[' + QUOTE + r']?(?:\s*(?:에|로|으로)' + END + r'|(?=[,…]))'),
    # '오픈AI' 매출 부진 소식에
    re.compile(r'(?:^|[\s' + QUOTE + r'])(?P<x>[' + QUOTE + r']?' + _X + r'{1,14}?[' + QUOTE + r']?(?:\s*' + _X + r'{1,8}?)?)\s*(?P<s>소식|우려|공포)에' + END),
)
# A cut that only repeats the move or names who traded is not a cause.
NOT_A_CAUSE = re.compile(
    r'코스피|코스닥|증시|지수|나스닥|다우|S&P|뉴욕|월가|\d|외국인|기관|개인|매도|매수|팔자|사자|사이드카|서킷|차익|프로그램|'
    r'장중|오전|오후|장\s*초반|마감|하락|상승|급락|급등|폭락|폭등|검은|블랙|금요일|월요일|화요일|수요일|목요일|투자자|개미|시장|'
    r'^(?:이|그|저|이번|또|다시|연이은|잇단)$', re.I)


def _num(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _parse(value: Any) -> datetime | None:
    try:
        out = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return None
    return out if out.tzinfo else out.replace(tzinfo=timezone.utc)


def _clean(text: str) -> str:
    return re.sub(r'\s+', ' ', re.sub('[' + QUOTE + ']', '', text)).strip()


def cause_phrases(headline: str) -> list[tuple[str, str]]:
    """(key, phrase) pairs a headline names as the reason, e.g. ('오픈ai', '오픈AI발 충격')."""
    out: list[tuple[str, str]] = []
    for index, pattern in enumerate(CAUSE_PATTERNS):
        for match in pattern.finditer(headline):
            x, s = _clean(match.group('x')), match.group('s')
            if not x or NOT_A_CAUSE.search(x) or len(x) > 16:
                continue
            phrase = f'{x}발 {s}' if index == 0 else (x if s == '소식' else f'{x} {s}')
            if len(phrase) > MAX_CAUSE_LEN:
                continue   # too long for the title: skip the phrase, never the whole block (Codex #98)
            first = re.sub(r'발$', '', re.split(r'[\s·]', x)[0])
            # The first word groups '오픈AI발 충격' with '오픈AI 매출 부진'; a place or a generic word is not a cause by
            # itself, so '미국 금리 우려' and '미국 셧다운 공포' keep their whole phrase as the key (Codex #98).
            whole = re.sub(r'발$', '', re.sub(r'[\s·]', '', x))
            key = (first if len(first) >= 2 and not GENERIC_FIRST.fullmatch(first) else whole).lower()
            out.append((key, phrase))
    seen: set[str] = set()
    unique = []
    for key, phrase in out:
        if key not in seen:
            seen.add(key)
            unique.append((key, phrase))
    return unique


def report_direction(cache, noun: str, text: str) -> str | None:
    """The news lift's direction reading, plus sidecars: "매도사이드카 발동" reports a fall without a direction word."""
    direction = cache.news_index_direction(noun, text)
    if direction is None and not cache.LIFT_FADING.search(text):
        if re.search(r'매도\s*사이드카|서킷\s*브레이커', text):
            direction = 'down'
        elif re.search(r'매수\s*사이드카', text):
            direction = 'up'
    return direction


def _texts(item: Mapping[str, Any]) -> list[str]:
    texts = [str(item.get(field) or '') for field in ('headline', 'displayHeadline', 'originalHeadline')]
    return [text for text in dict.fromkeys(texts) if text]


def _reports(items: list[Any]) -> list[dict[str, Any]]:
    """Every published headline: the cards and the reports grouped under them."""
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        out.append({'headline': str(item.get('headline') or item.get('displayHeadline') or ''),
                    'texts': _texts(item), 'sourceName': item.get('sourceName'), 'url': item.get('url'),
                    'publishedAt': item.get('publishedAt'), 'card': True})
        for related in item.get('relatedReports') or []:
            if isinstance(related, Mapping) and related.get('headline'):
                out.append({'headline': str(related['headline']), 'texts': _texts(related),
                            'sourceName': related.get('sourceName'), 'url': related.get('url'),
                            'publishedAt': related.get('publishedAt'), 'card': False})
    return out


def _market_block(market: str, keys, start_time: time, zone: ZoneInfo, snapshot: Mapping[str, Any], now: datetime,
                  reports: list[dict[str, Any]]) -> dict[str, Any] | None:
    import polarmeter_cache_snapshot as cache  # the same index-direction reading the news lift uses

    signals = snapshot.get('signals') if isinstance(snapshot.get('signals'), Mapping) else {}
    moves = []
    session_day = None
    for key, label_ko, label_en in keys:
        signal = signals.get(key) if isinstance(signals.get(key), Mapping) else {}
        pct, as_of = _num(signal.get('changePct')), _parse(signal.get('dataAsOf'))
        if signal.get('status') != 'ok' or pct is None or as_of is None:
            continue
        day = as_of.astimezone(zone).date()
        session_day = max(session_day, day) if session_day else day
        moves.append({'key': key, 'ko': label_ko, 'en': label_en, 'pct': round(pct, 2), 'day': day})
    moves = [move for move in moves if move['day'] == session_day]
    if not moves:
        return None
    big = max(moves, key=lambda move: abs(move['pct']))
    if abs(big['pct']) < cache.LIVE_BIG_MOVE_NEWS_PCT:
        return None
    if any(move['pct'] * big['pct'] < 0 and abs(move['pct']) >= cache.LIVE_BIG_MOVE_SPLIT_PCT for move in moves):
        return None   # indices split: one direction word cannot say which index a headline means
    want = 'up' if big['pct'] > 0 else 'down'
    noun = cache.KR_INDEX_NOUN if market == 'KR' else cache.US_INDEX_NOUN
    session_start = datetime.combine(session_day, start_time, zone) - timedelta(minutes=30)
    matched = []
    seen_reports: set[str] = set()
    for report in reports:
        published = _parse(report['publishedAt'])
        if published is None or published < session_start or published > now + timedelta(minutes=10) \
                or now - published > MAX_REPORT_AGE:
            continue
        text = ' '.join(report['texts'])
        if not re.search(noun, text, re.I) or re.search(cache.INDEX_MOVE_NOT_TODAY, text):
            continue
        if report_direction(cache, noun, text) != want:
            continue
        ident = report.get('url') or report['headline']
        if ident in seen_reports:
            continue   # a card and its relatedReports can carry the same article: count it once (Codex #98)
        seen_reports.add(ident)
        matched.append((published, report))
    if not matched:
        return None
    counts: Counter[str] = Counter()
    phrases: dict[str, Counter[str]] = {}
    named: dict[int, set[str]] = {}
    for _, report in matched:
        keys_here = set()
        for text in report['texts']:
            for key, phrase in cause_phrases(text):
                keys_here.add(key)
                phrases.setdefault(key, Counter())[phrase] += 1
        for key in keys_here:
            counts[key] += 1
        named[id(report)] = keys_here
    cause = None
    if counts:
        key, count = sorted(counts.items(), key=lambda pair: (-pair[1], -len(pair[0])))[0]
        phrase = phrases[key].most_common(1)[0][0]
        cause = {'key': key, 'ko': phrase, 'reportCount': count}
    # Reports naming the cause first, then the newest; one per URL/headline.
    ordered = sorted(matched, key=lambda pair: (bool(cause and cause['key'] in named[id(pair[1])]), pair[0]), reverse=True)
    picked, seen = [], set()
    for published, report in ordered:
        ident = report.get('url') or report['headline']
        if ident in seen:
            continue
        seen.add(ident)
        picked.append({'headline': report['headline'], 'sourceName': report.get('sourceName'),
                       'url': report.get('url'), 'publishedAt': report.get('publishedAt')})
        if len(picked) >= MAX_REPORTS:
            break
    move_ko = ' · '.join(f"{move['ko']} {move['pct']:+.1f}%".replace('-', '−') for move in moves)
    move_en = ' · '.join(f"{move['en']} {move['pct']:+.1f}%".replace('-', '−') for move in moves)
    verb_ko = '내린' if want == 'down' else '오른'
    if cause:
        title_ko = f"{cause['ko']}에 크게 {verb_ko} 날이에요"
    else:
        title_ko = f"크게 {verb_ko} 날이에요"
    return {
        'market': market,
        'session': session_day.isoformat(),
        'direction': want,
        'moves': [{'key': m['key'], 'ko': m['ko'], 'en': m['en'], 'pct': m['pct']} for m in moves],
        'moveText': {'ko': move_ko, 'en': move_en},
        'title': {'ko': title_ko, 'en': f"A big {'drop' if want == 'down' else 'rise'} today: what the press named"},
        'cause': cause,
        'reportCount': len(matched),
        'reports': picked,
        'note': {'ko': '기사 제목들이 꼽은 이유예요. 원인이 하나로 확정된 건 아니에요.',
                 'en': 'The reason named in news headlines, not a confirmed single cause.'},
    }


def build_move_cause(snapshot: Mapping[str, Any], now: datetime) -> dict[str, Any] | None:
    news = snapshot.get('news') if isinstance(snapshot.get('news'), Mapping) else {}
    reports = _reports(news.get('items') if isinstance(news.get('items'), list) else [])
    items = []
    for market, keys, start_time, zone in MARKETS:
        block = _market_block(market, keys, start_time, zone, snapshot, now, reports)
        if block:
            items.append(block)
    if not items:
        return None
    return {'schemaVersion': SCHEMA_VERSION, 'generatedAt': now.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z'),
            'items': items}


def apply_move_cause(snapshot: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    block = None
    try:
        moment = now or datetime.now(timezone.utc)
        block = build_move_cause(snapshot, moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc))
        if block is not None:
            assert_public_move_cause(block)
    except Exception:
        block = None
    snapshot['moveCause'] = block
    return snapshot


def assert_public_move_cause(block: Any) -> None:
    if block is None:
        return
    assert isinstance(block, Mapping) and block.get('schemaVersion') == SCHEMA_VERSION, 'moveCause schema'
    assert isinstance(block.get('items'), list) and 1 <= len(block['items']) <= 2, 'moveCause items'
    for item in block['items']:
        assert item.get('market') in ('KR', 'US') and item.get('direction') in ('up', 'down'), 'moveCause market'
        assert isinstance(item.get('reports'), list) and 1 <= len(item['reports']) <= MAX_REPORTS, 'moveCause reports'
        for report in item['reports']:
            assert str(report.get('url') or '').startswith('https://'), 'moveCause report url'
            assert report.get('headline'), 'moveCause report headline'
        cause = item.get('cause')
        if cause is not None:
            assert 1 <= len(cause.get('ko') or '') <= MAX_CAUSE_LEN, 'moveCause cause length'
        for field in ('title', 'note', 'moveText'):
            assert isinstance(item.get(field), Mapping) and item[field].get('ko') and item[field].get('en'), f'moveCause {field}'
