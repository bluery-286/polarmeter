"""One big event that several newsrooms report as having happened: an attack, a tariff, a truce, a chip curb, a downgrade.

market_news.py explains a finished session, so a title without an index move never counted there. On 2026-12-28 six
newsrooms on our list reported a US strike on Cuba within an hour and the app had no place for it.

The title is built here from who, where and what. A newsroom's headline is never copied, and nothing says that the
event moved the market. Plans, threats, denials and anniversaries are not events. A war that goes on every day is not
news here either: only the first day of a new one is.
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

UTC = timezone.utc
MIN_OUTLETS = 3
CLUSTER = timedelta(hours=6)     # three newsrooms within this time make an event
SHOWN = timedelta(hours=24)      # from the first report
QUIET = timedelta(hours=12)      # no new report for this long: the event is over for us
OLD = timedelta(hours=96)        # looked back to see whether it is new
FRESH_QUOTE = timedelta(hours=2)

COUNTRIES = (
    ('미국', r'미국|미군|트럼프|美|백악관|(?<![가-힣])미(?=[,·ㆍ\s]|\s?국방)'), ('이스라엘', r'이스라엘|네타냐후'), ('이란', r'이란(?!\s?(?:말|것|점|뜻))'), ('러시아', r'러시아|푸틴|(?<![가-힣])러(?=[,·ㆍ\s])'),
    ('우크라이나', r'우크라이나|우크라|키이우|젤렌스키'), ('중국', r'중국|시진핑|中'), ('대만', r'대만'), ('북한', r'북한|北|김정은'),
    ('쿠바', r'쿠바|아바나'), ('베네수엘라', r'베네수엘라|카라카스'), ('레바논', r'레바논|베이루트|헤즈볼라'), ('가자', r'가자|하마스'), ('시리아', r'시리아'),
    ('예멘', r'예멘|후티'), ('사우디아라비아', r'사우디(?:아라비아)?|리야드'), ('이라크', r'이라크'), ('카타르', r'카타르'), ('쿠웨이트', r'쿠웨이트'),
    ('UAE', r'UAE|아랍에미리트|두바이'), ('파키스탄', r'파키스탄'), ('아프가니스탄', r'아프가니스탄|아프간'), ('인도', r'인도(?!네시아|적|주의|량)'),
    ('일본', r'일본|日'), ('한국', r'한국|韓'), ('EU', r'EU|유럽연합'), ('멕시코', r'멕시코'), ('캐나다', r'캐나다'), ('폴란드', r'폴란드'), ('튀르키예', r'튀르키예'),
    ('프랑스', r'프랑스'), ('영국', r'영국'), ('독일', r'독일'), ('그린란드', r'그린란드'), ('파나마', r'파나마'), ('콜롬비아', r'콜롬비아'),
)
COUNTRY = re.compile('|'.join(f'(?P<c{index}>{pattern})' for index, (_, pattern) in enumerate(COUNTRIES)))
# These go on for months or years; another strike there is not a new event for the market.
ROUTINE = {frozenset(pair) for pair in (('러시아', '우크라이나'), ('이스라엘', '레바논'), ('이스라엘', '가자'), ('이스라엘', '시리아'), ('이스라엘', '예멘'),
                                        ('예멘', '사우디아라비아'), ('파키스탄', '아프가니스탄'))}

NOT_YET = re.compile(
    r'검토|가능성|저울질|준비|카드|만지작|임박|우려|경고|위협|예고|자제|반대|계획|시사|전망|추진|압박|촉구|요구|제안|논의|협상|담판|불발|결렬|모의|훈련|가상|시나리오|불가피|경보|주장|없[다어는이]|않|'
    r'취소|부인|대비|보류|철회|유예|미뤄|연기|한다면|하면|할\s?(?:수|것|듯)|될까|할까|하나|원[한해]|될\s?(?:수|듯)|\?|앞두고|서명만|여부|남긴|방침|곧\s|키로|서명한다|두고\s?보|유턴|초읽기|수순|거부|안\s?[해한할]|물러선|유력|서명\s?결정|하겠다|한 걸음|움직임|조짐|명분|만약|때처럼|안\s?돼')
# Said anywhere in the title, these take back the whole of it; the words above only spoil their own clause.
DENIED = re.compile(r'취소|철회|유예|연기(?![가-힣])|보류|불발|미뤄|미루|부인|불투명|가능성|검토|거부|무산|미확정|오보|사실\s?무근|일축|파기|(?:합의|휴전)\s?위반|붕괴\s?위기|합의\s?붕괴|깨[져졌]|결렬|철폐|중단|피했|피한|피해\s?갔|하향설|강등설|기준은|\?')
PAST = re.compile(r'특검|특위|소환|조사|관련자|수사|\d+\s?(?:주년|주기|년\s?전|년\s?만|년\s?된)|작년|지난해|과거|역사|재판|선고|기소|징역|파기환송|사설|칼럼|기고|분석|특징주|수혜주|방산주|\[포토|주간|결산|연말정산|영화|드라마|게임|콘서트')

STRIKE = re.compile(r'공습|폭격|(?:정밀|군사|미사일|드론)\s?타격|침공|(?:미사일|드론)\s?공격|선전포고')
# "질문 폭격", "중국차의 유럽 공습" and the like
NOT_STRIKE = re.compile(r'질문|문자|댓글|세금|관세|가격|전기차|중국\s?차|중국車|車|스마트폰|플랫폼|브랜드|이커머스|K-?[가-힣]|AI|풀스택|시장|마케팅|할인|물량')
SAFE = {'삼성전자', '엔비디아', '애플', '마이크로소프트', '구글', '아마존', '메타', '테슬라', 'SK하이닉스', 'TSMC', '브로드컴', '오라클', '인텔'}
COMPANY = re.compile('|'.join(sorted(map(re.escape, SAFE), key=len, reverse=True)))


def names(text):
    """[(country, start, end)] in reading order."""
    return [(COUNTRIES[int(match.lastgroup[1:])][0], match.start(), match.end()) for match in COUNTRY.finditer(text)]


AGAIN = re.compile(r'추가|2차|3차|재차|연이틀|이틀째|사흘째|또(?:다시)?\s')


POWERS = ('미국', '이스라엘', '이란', '러시아', '중국', '북한', '예멘')   # "美 공습", "이란 미사일 공격": just as often the one that attacks
REACTION = re.compile(r'\s?(?:에|으로|을|를|이|은|는|뒤|후|로)(?![가-힣]{2})|[^…⋯]{0,8}(?:규탄|비난|비판|반발|피해|피격|요격|대피|보복|사망|격추|방어)')


def _strike(text):
    """((kind, place), who). Only wordings that say which of the two did it."""
    if NOT_STRIKE.search(text):
        return None
    found = names(text)
    for match in STRIKE.finditer(text):
        before = [item for item in found if item[2] <= match.start()]
        # The place stands right before the word: "쿠바 공습", "쿠바 아바나 항 군사시설 정밀 타격".
        if not before or match.start() - before[-1][2] > 16 or re.search(r'[…⋯"]|\.{2,}', text[before[-1][2]:match.start()]):
            continue
        place, start, end = before[-1]
        between = text[end:match.start()]
        if re.match(r'\s?(?:은|는|이(?!란)|가(?!자)|의|도|발|군)(?![가-힣])', between):
            continue   # "이스라엘이 공습", "러시아의 침공": that country did it
        aimed = re.match(r'에(?:\s|게)|\s?(?:본토|영토|수도|핵시설|군사시설|군사기지|기지|유전|정유시설)|을\s|를\s', between)   # "이스라엘에 미사일 공격"
        first = [item for item in before if item[0] != place]
        after = [name for name, at, _ in found if name != place and at >= match.end()]
        told_by = re.match(r'한\s', text[match.end():])
        beside = first and re.fullmatch(r'(?:군)?(?:이|가|의)?\s?', text[first[-1][2]:start])   # "美 쿠바 공습", "이스라엘의 이란 공습"
        if told_by:
            actor = after[0] if after else None   # "레바논 폭격한 이스라엘"
        elif beside:
            actor = first[-1][0]
        elif REACTION.match(text[match.end():]):
            if first or place in POWERS:
                continue   # "이스라엘, 이란 공습에 5명 사망", "일본, 북한 미사일 공격 규탄": the first one is not the attacker
            actor = None
        elif place in POWERS and not aimed and (not first or '"' in text[first[-1][2]:start] or '침공' in match.group()):
            continue       # '쿠바 "美 공습"', "러 침공"
        elif first:
            actor = first[-1][0]
        elif after:
            continue
        else:
            actor = None
        return ('strike_more' if AGAIN.search(text) else 'strike', place), actor
    return None


def _truce(text):
    if re.search(r'(?:성탄|크리스마스|연말|연초|새해|명절|시간|일시|임시|석청|전당)', text):
        return None   # a pause for a holiday is not the end of a war
    trade = re.search(r'무역\s?(?:휴전|전쟁)|관세\s?(?:휴전|전쟁)', text)
    if trade and (re.search(r'미\s?[·ㆍ-]?\s?중(?![가-힣])', text) or {name for name, _, _ in names(text)} >= {'미국', '중국'}) and re.search(r'연장[^…⋯]{0,12}(?:합의|타결|발표|서명)|까지[^…⋯]{0,8}연장|\d+개월\s?연장', text):
        return ('trade_truce', '미국·중국'), None
    if not trade and re.search(r'(?:휴전|종전|정전)(?:에|안|안에|협정)?\s?(?:전격\s?)?(?:합의|타결|발효|서명|선언)', text):
        pair = list(dict.fromkeys(name for name, _, _ in names(text)))
        sides = [name for name in pair if name not in ('미국',)] if len(pair) > 2 else pair
        return (('truce', '·'.join(sorted(sides))), None) if len(sides) == 2 else None
    return None


def _policy(text):
    curb = r'(?:수출\s?통제|수출\s?규제|칩\s?통제|칩\s?규제|반도체\s?(?:규제|통제))'
    if re.search(r'반도체|칩', text) and not re.search(r'日|일본|네덜란드|中(?=[,은이])|중국(?=[은이,])', text):
        if re.search(curb + r'[^…⋯]{0,10}통과', text):   # a bill that passed is not yet a rule
            return ('chip_bill', '미국'), None
        if re.search(curb + r'[^…⋯]{0,8}(?:서명|발효|시행|단행|돌입)', text):
            return ('chip_curb', '미국'), None
    if re.search(r'긴급[^…⋯]{0,6}(?:금리\s?)?(?:인하|인상)(?!\s?폭)|임시\s?(?:FOMC|금통위)[^…⋯]{0,8}(?:인하|인상)', text) and re.search(r'금리|FOMC|금통위', text):
        who = '한국은행' if re.search(r'한은|한국은행|금통위', text) else '미국 연준' if re.search(r'연준|FOMC|파월|美|미국', text) else None
        return (('rate_cut' if '인하' in text else 'rate_hike', who), None) if who else None
    tariff = re.search(r'관세[^…⋯]{0,8}(?:부과|인상|발효|서명)(?!\s?(?:시|땐|때))', text)
    first = next(iter(names(text)), None)
    if tariff and first and first[0] == '미국' and first[1] < tariff.start() and not re.match(r'\s?산(?=\s|에)', text[first[2]:]):   # not "중국, 미국산 자동차에 관세"
        head = text[:tariff.start()]   # only what stands before the word: "무연탄 관세 부과…한국은 15%" is no tariff on Korea
        goods = re.search(r'(?:반도체|자동차|철강|의약품|모든\s?(?:수입품|국가|나라)|전\s?세계)(?=\s?(?:에|산|제품|\d|관세|$))', head)
        where = [name for name, _, end in names(head) if name != '미국' and re.match(r'\s?(?:에|산|제품|상품|수입품)', head[end:])]
        what = {'모': '모든 나라', '전': '모든 나라'}.get(goods.group()[0], goods.group()) if goods else where[0] if len(set(where)) == 1 else None
        return (('tariff', what), None) if what else None
    return None


def _money(text):
    rating = re.search(r'(?:국가\s?)?신용등급[^…⋯,]{0,4}(?:강등|하향)', text)
    if rating:   # whose rating: the name right before the word, not the one that fell because of it
        head = text[max(0, rating.start() - 14):rating.start()]
        company = [match for match in COMPANY.finditer(head) if re.fullmatch(r'(?:의)?\s?', head[match.end():])]
        nation = [name for name, _, end in names(head) if re.fullmatch(r'(?:의)?\s?', head[end:])]
        subject = company[-1].group() if company else nation[-1] if nation else None
        return (('downgrade', subject), None) if subject else None
    if re.search(r'(?:서킷\s?브레이커|서킷브레이크)[^…⋯]{0,6}(?:발동|발령)', text):
        index = re.search(r'코스피|코스닥|나스닥|뉴욕\s?증시', text)
        return (('halt', index.group().replace('뉴욕증시', '뉴욕 증시')), None) if index else None
    if re.search(r'뱅크런(?!\s?(?:온다|우려))|(?:디폴트|모라토리엄|국가\s?부도)\s?(?:선언|발생)', text):
        nation = [name for name, _, _ in names(text)]
        return (('default' if '뱅크런' not in text else 'bank_run', nation[0]), None) if len(set(nation)) == 1 else None
    if re.search(r'비상\s?계엄(?:령)?\s?(?:전격\s?)?선포(?!문)', text) and re.search(r'한국|韓|국회|계엄사|(?<![가-힣])李', text):   # titles about Peru say so; ours seldom name the country
        return ('martial_law', '한국'), None
    if re.search(r'핵실험\s?(?:강행|실시|감행|단행)', text) and '북한' in {name for name, _, _ in names(text)}:
        return ('nuclear', '북한'), None
    return None


def event_of(title):
    """((kind, subject), actor) of a title that reports something as done, else None."""
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)|<[^>]*>", ' ', title)
    text = re.sub(r'[“”"]', '"', re.sub(r"['‘’]", ' ', text))
    text = re.sub(r'\s+', ' ', re.split(r'\s[|｜]\s?|｜', text)[0]).strip()
    if PAST.search(title) or DENIED.search(text):
        return None
    for clause in [text] if not NOT_YET.search(text) else [part for part in re.split(r'[…⋯]|\.{2,}', text) if not NOT_YET.search(part)]:
        plain = re.sub(r'\s+', ' ', clause.replace('"', ' ')).strip()
        for rule in (_strike, _truce, _policy, _money):
            found = rule(clause if rule is _strike else plain)
            if found:
                return found
    return None


def title_of(kind, subject, actor):
    if kind == 'strike':
        return f'{actor}, {subject} 공습'
    if kind == 'strike_more':
        return f'{actor}, {subject} 추가 공습'
    return {
        'truce': f'{subject}, 휴전 합의', 'trade_truce': f'{subject}, 무역휴전 연장', 'chip_curb': '미국, 반도체 수출통제 강화', 'chip_bill': '미국, 반도체 수출통제법 의회 통과',
        'rate_cut': f'{subject}, 긴급 금리 인하', 'rate_hike': f'{subject}, 긴급 금리 인상', 'tariff': f'미국, {subject} 관세 부과',
        'downgrade': f'{subject} 신용등급 강등', 'halt': f'{subject} 거래 일시 중단', 'bank_run': f'{subject}, 뱅크런 발생',
        'default': f'{subject}, 국가부도 선언', 'martial_law': '비상계엄 선포', 'nuclear': '북한, 핵실험',
    }[kind]


KINDS = ('strike', 'strike_more', 'truce', 'trade_truce', 'chip_curb', 'chip_bill', 'rate_cut', 'rate_hike', 'tariff', 'downgrade', 'halt', 'bank_run', 'default', 'martial_law', 'nuclear')
TITLE = re.compile(r'[가-힣A-Za-z0-9·, ]{4,30}')


def saved_rows(cache, now, back=OLD):
    """Every report already in the private cache, however it got there. Nothing is downloaded here."""
    oldest, rows = f'{now.astimezone(UTC) - back:%Y%m%d%H%M}', {}
    for path in sorted(Path(cache).glob('*.json')):
        if not re.fullmatch(r'\d{12}', path.stem) or path.stem < oldest:
            continue
        try:
            for row in json.loads(path.read_text('utf-8')):
                rows.setdefault(row['url'], row)
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return list(rows.values())


def big_event(rows, now, outlet, outlet_names):
    """The one event to show now, without its market numbers, or None."""
    told = defaultdict(list)
    for row in rows:
        seen, who = datetime.fromisoformat(row['seen']), outlet(row['host'])
        found = event_of(row['title']) if who and now - OLD <= seen <= now else None
        if found:
            told[found[0]].append((seen, who, found[1], row['url']))
    ready = {}
    for (kind, subject), reports in told.items():
        reports.sort(key=lambda item: item[0])
        start = 0   # reports after a long silence are counted on their own: one stray title a day before is not the start
        for index in range(1, len(reports)):
            if reports[index][0] - reports[index - 1][0] > QUIET:
                start = index
        recent, earlier = reports[start:], {who for _, who, _, _ in reports[:start]}
        since = recent[0][0]
        if len(earlier) >= 2 or now - since >= SHOWN or now - recent[-1][0] > QUIET:
            continue   # told before, a day old, or nobody writes about it any more
        if not any(len({who for seen, who, _, _ in recent if first <= seen <= first + CLUSTER}) >= MIN_OUTLETS for first, *_ in recent):
            continue
        actor = None
        if kind in ('strike', 'strike_more'):
            votes = Counter(name for _, name in {(who, name) for _, who, name, _ in recent if name})
            actor, count = votes.most_common(1)[0] if votes else (None, 0)
            if count < 2 or count * 2 <= sum(votes.values()) or frozenset((actor, subject)) in ROUTINE:
                continue   # who did it is not agreed on, or it happens every day
        links, used = [], set()
        for _, who, _, url in reversed(recent):
            if who not in used and url.startswith('https://'):
                used.add(who)
                links.append({'outlet': outlet_names[who], 'url': url.replace(':443/', '/')})
        if links:
            ready[kind, subject] = {'kind': kind, 'title': title_of(kind, subject, actor), 'since': _iso(since),
                                    'outlets': len({who for _, who, _, _ in recent}), 'links': links[:3]}
    for kind, subject in list(ready):
        if kind == 'strike_more':
            ready.pop(('strike', subject), None)
    return max(ready.values(), key=lambda item: (item['since'], item['outlets'])) if ready else None   # the newest one


def _iso(moment):
    return moment.astimezone(UTC).isoformat().replace('+00:00', 'Z')


LABELS = ('S&P500 선물', '나스닥100 선물', '공포지수 VIX', '유가 WTI')


def _signed(value):
    return f'{value:+.2f}%'.replace('-', '−')


def futures(now, fetch):
    """[(label, percent since the last US close, time of the quote)] for the two index futures that are trading now."""
    import polarmeter_evening_brief as evening
    if evening.in_roll_window(now.astimezone(evening.NY).date()):
        return []   # the continuous contract jumps when it rolls
    base_at, out = evening.close_at(evening.us_day_before(evening.target_session_for(now))), []
    for label, symbol in zip(LABELS, ('ES%3DF', 'NQ%3DF')):
        try:
            chart = fetch(evening.YAHOO_URL.format(symbol=symbol, range='1mo', interval='60m'))
            meta = chart['chart']['result'][0]['meta']
            base = evening.price_at(evening.hourly_bars(chart), base_at, evening.MAX_BASE_GAP_HOURS)
            price, seen = float(meta['regularMarketPrice']), datetime.fromtimestamp(float(meta['regularMarketTime']), UTC)
            if base and price > 0 and timedelta(0) <= now - seen <= FRESH_QUOTE and abs(price / base - 1) <= 0.2:
                out.append((label, (price / base - 1) * 100, seen))
        except (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError):
            continue
    return out


def market_now(signals, now, fetch):
    """What the market shows now: {'asOf', 'rows'} or None. Only fresh quotes; it does not say the event caused them."""
    rows = [(label, _signed(pct), seen) for label, pct, seen in futures(now, fetch)]
    for label, key in zip(LABELS[2:], ('vix', 'wti')):
        signal = signals.get(key) or {}
        value, pct = signal.get('value'), signal.get('changePct')
        if signal.get('status') not in ('ok', 'suspect') or not all(isinstance(n, (int, float)) and not isinstance(n, bool) for n in (value, pct)):
            continue
        try:
            seen = datetime.fromisoformat(str(signal.get('dataAsOf')).replace('Z', '+00:00'))
        except ValueError:
            continue
        if seen.tzinfo and timedelta(0) <= now - seen <= FRESH_QUOTE:
            rows.append((label, f'{value:.1f} ({_signed(pct)})' if key == 'vix' else _signed(pct), seen))
    if not rows:
        return None
    return {'asOf': _iso(min(seen for *_, seen in rows)), 'rows': [{'label': label, 'text': text} for label, text, _ in rows]}


def big_block(cache, snapshot, now, outlet, outlet_names, fetch):
    event = big_event(saved_rows(cache, now), now, outlet, outlet_names)
    return event and {**event, 'market': market_now(snapshot.get('signals') or {}, now, fetch)}


def check(block, check_links):
    """Refuse anything but our own title, counts, links to known newsrooms and plain numbers."""
    if block is None:
        return
    if set(block) != {'kind', 'title', 'since', 'outlets', 'links', 'market'} or block['kind'] not in KINDS or not TITLE.fullmatch(block['title']) \
            or type(block['outlets']) is not int or block['outlets'] < MIN_OUTLETS or not 1 <= len(block['links']) <= 3:
        raise ValueError('big news shape')
    datetime.fromisoformat(block['since'].replace('Z', '+00:00'))
    check_links(block['links'])
    if block['market'] is not None:
        rows = block['market']['rows']
        if set(block['market']) != {'asOf', 'rows'} or not 1 <= len(rows) <= len(LABELS) or any(
                set(row) != {'label', 'text'} or row['label'] not in LABELS or not re.fullmatch(r'[-+−\d.% ()]{2,24}', row['text']) for row in rows):
            raise ValueError('big news market')
        datetime.fromisoformat(block['market']['asOf'].replace('Z', '+00:00'))
