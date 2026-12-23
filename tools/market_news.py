"""Why the market moved, read from the GDELT open news index (https://www.gdeltproject.org).

GDELT's data may be used commercially and redistributed with a citation and link. The articles still belong to their
publishers, so nothing published here carries a headline or a body: only our own sentence, a short topic phrase,
how many outlets named it, outlet names and links to the originals. Collected titles stay in the private work cache.

A reason is shown only when several outlets name the same one in reports that agree with the index's direction.
Otherwise the public text says that no clear reason was found. No AI service and no API key is used.
"""
from __future__ import annotations

import argparse
import html
import io
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = 'polarmeter-market-news-v1'
BASE = 'https://data.gdeltproject.org/gdeltv2/'
UTC = timezone.utc
STEP = timedelta(minutes=15)
MAX_ZIP = 40_000_000
MAX_CSV = 200_000_000
MIN_OUTLETS = 3

# Newsrooms that cover the Korean market. Anything else is ignored, so blogs and copied posts cannot vote.
OUTLETS = {
    'edaily.co.kr': '이데일리', 'newspim.com': '뉴스핌', 'fnnews.com': '파이낸셜뉴스', 'etoday.co.kr': '이투데이',
    'heraldcorp.com': '헤럴드경제', 'chosun.com': '조선일보·조선비즈', 'donga.com': '동아일보', 'inews24.com': '아이뉴스24',
    'etnews.com': '전자신문', 'hani.co.kr': '한겨레', 'koreatimes.com': '한국일보 미주', 'munhwa.com': '문화일보',
    'kmib.co.kr': '국민일보', 'zdnet.co.kr': '지디넷코리아', 'ddaily.co.kr': '디지털데일리', 'mtn.co.kr': '머니투데이방송',
    'newstomato.com': '뉴스토마토', 'newsway.co.kr': '뉴스웨이', 'segye.com': '세계일보', 'busan.com': '부산일보',
    'mk.co.kr': '매일경제', 'hankyung.com': '한국경제', 'yna.co.kr': '연합뉴스', 'mt.co.kr': '머니투데이',
    'sedaily.com': '서울경제', 'asiae.co.kr': '아시아경제', 'joongang.co.kr': '중앙일보', 'khan.co.kr': '경향신문',
    'hankookilbo.com': '한국일보', 'ytn.co.kr': 'YTN', 'news1.kr': '뉴스1', 'newsis.com': '뉴시스',
    'ichannela.com': '채널A', 'pressian.com': '프레시안', 'dt.co.kr': '디지털타임스', 'ajunews.com': '아주경제',
}

UP = r'급등|상승|강세|반등|돌파|회복|랠리|껑충|상회|탈환|불기둥|오름세|↑|매수\s*사이드카'
DOWN = r'급락|하락|약세|붕괴|폭락|추락|뚝|내린|내려|밀려|털썩|하회|후퇴|패닉|출렁|내줘|내림세|↓|매도\s*사이드카|서킷'
KR = r'코스피|코스닥|국내\s?증시|한국\s?증시|삼전닉스|삼성전자|하이닉스|\d천피|오천피|\d000피'
US = r'뉴욕\s?증시|뉴욕\s?마감|나스닥|다우|S&P\s?500|월가|美\s?증시|미국\s?증시|미\s?증시'
INDEX = {'KR': re.compile(r'코스피|국내\s?증시|한국\s?증시|韓\s?증시|\d천피|오천피'), 'US': re.compile(US)}
NOT_NOW = r'전망|목표가|내년|\d{4}\s?결산|결산|확률|투자노트|머니\s?컨설팅|칼럼|사설|기고|공채|채용|장애인|신규\s?상장|ETF\s?시황'

# What a cut must not be: the move itself, who traded, a clock, a number, a filler.
NOISE = re.compile(
    r'코스피|코스닥|증시|지수|나스닥|다우|S&P|뉴욕|월가|삼성전자|하이닉스|삼전|닉스|외국인|외인|外人|투매|쌍끌|기관|개인|개미|투자자|매도|매수|매물|'
    r'팔자|사자|수급|사이드카|서킷|장중|장초반|오전|오후|초반|막판|마감|출발|개장|하루|이틀|사흘|나흘|거래일|개월|만에|연속|선까지|'
    r'급락|급등|하락|상승|약세|강세|폭락|폭등|붕괴|회복|반등|돌파|속보|종합|상보|특징주|시황|대형주|시총|원대|포인트|피$|^\d')
JOSA = re.compile(r'(에도|에서|으로|에게|까지|부터|에|의|은|는|이|가|을|를|로|와|과|도|만|발|發)$')
# Words that say "this is the reason" but do not say which one.
CARRIER = {'우려', '여파', '영향', '충격', '쇼크', '악재', '공포', '훈풍', '호재', '기대', '기대감', '소식', '부담', '리스크', '불안',
           '효과', '후폭풍', '직격탄', '강화', '완화', '확대', '축소', '둔화', '개선', '급증', '감소', '증가', '지속', '심리', '속', '덕에',
           '이슈', '가능성', '경계', '경계감', '불확실성', '투심', '악화', '재점화', '등', '및', '또', '대한', '관련', '동반', '일제히'}
# Too wide to be a topic alone. They may stand in a phrase next to something specific.
WIDE = {'미국', '美', '중국', '中', '일본', '日', '국내', '글로벌', '반도체', '반도체주', '기술주', '빅테크', 'AI', 'AI주', '시장', '주가', '정부', '대중',
        '업종', '종목', '투자', '경제', '정책', '실적', '금리', '물가', '환율', '유가', '트럼프', '연준', '관세', 'CPI', 'PCE', '이란', '중동', '지정학', '수출통제', '증안펀드', '긴축', '저가', '반발', '매수세', '주식', '실망', '오늘', '이번'}
REASON_END = re.compile(r'(?:우려|여파|영향|충격|쇼크|악재|공포|훈풍|호재|기대감?|소식|부담|리스크|불안|강화|완화|복귀|귀환|가결|통과|합의|인상|인하|부진|전망)')
LABEL_END = re.compile('(?:' + REASON_END.pattern + r'|호실적|흑자|적자|동결|공식화|압승|완패|상장|사임|타결|결렬|규제|파산|해킹|중단)$')
SAME = (('앤스로픽', '앤트로픽'), ('외인', '외국인'), ('젠슨황', '젠슨 황'), ('수출규제', '수출통제'), ('수출 규제', '수출통제'), ('수출 통제', '수출통제'),
        ('반도체 규제', '반도체 수출통제'), ('증시안정펀드', '증안펀드'), ('發', '발 '), ('산타 랠리', '산타랠리'))


def _fetch(stamp, opener=urllib.request.urlopen):
    """Rows from one 15-minute file: {'seen','host','url','title'}. None when the file is missing or broken."""
    name = f'{stamp:%Y%m%d%H%M%S}.translation.gkg.csv.zip'
    try:
        request = urllib.request.Request(BASE + name, headers={'User-Agent': 'polarmeter-market-news'})
        with opener(request, timeout=60) as reply:
            blob = reply.read(MAX_ZIP + 1)
        if len(blob) > MAX_ZIP:
            return None
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            info = archive.infolist()[0]
            if info.file_size > MAX_CSV:
                return None
            with archive.open(info) as part:
                data = part.read(MAX_CSV + 1)   # the size in the header can lie
            if len(data) > MAX_CSV:
                return None
            text = data.decode('utf-8', 'replace')
    except (OSError, urllib.error.URLError, zipfile.BadZipFile, IndexError, RuntimeError):
        return None
    rows, readable = [], 0
    for line in text.split('\n'):
        cells = line.split('\t')
        readable += len(cells) >= 27
        if len(cells) < 27 or 'srclc:kor' not in cells[25]:
            continue
        title = re.search(r'<PAGE_TITLE>(.*?)</PAGE_TITLE>', cells[26])
        if title:
            rows.append({'seen': stamp.replace(tzinfo=UTC).isoformat(), 'host': cells[3], 'url': cells[4],
                         'title': html.unescape(title.group(1))})
    return rows if readable else None   # an empty or reshaped file is a failure, not a quiet quarter hour


def outlet(host):
    host = str(host).lower().removeprefix('www.')
    return next((key for key in OUTLETS if host == key or host.endswith('.' + key)), None)


def collect(start, end, cache, fetch=_fetch, workers=4):
    """Rows seen in [start, end]. Each file is downloaded once; only allowed outlets are kept in the cache."""
    cache = Path(cache)
    cache.mkdir(parents=True, exist_ok=True)
    oldest = f'{start.astimezone(UTC) - timedelta(days=4):%Y%m%d%H%M}'
    for old in cache.glob('*.json'):
        if old.stem < oldest:
            old.unlink()   # titles are kept only as long as they are needed
    first = start.astimezone(UTC).replace(second=0, microsecond=0, tzinfo=None)
    first = first.replace(minute=first.minute // 15 * 15)
    last = end.astimezone(UTC).replace(tzinfo=None)
    stamps = []
    while first <= last:
        stamps.append(first)
        first += STEP

    def one(stamp):
        path = cache / f'{stamp:%Y%m%d%H%M}.json'
        if path.exists():
            return json.loads(path.read_text('utf-8'))
        rows = fetch(stamp)
        if rows is None:
            return None
        rows = [row for row in rows if outlet(row['host'])]
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(rows, ensure_ascii=False), 'utf-8')
        temporary.replace(path)
        return rows

    with ThreadPoolExecutor(workers) as pool:
        parts = list(pool.map(one, stamps))
    unique = {}
    for part in parts:
        for row in part or ():
            unique.setdefault(row['url'], row)
    return list(unique.values()), {'files': len(stamps), 'missing': sum(part is None for part in parts)}


def tidy(title):
    title = re.sub(r'\[[^\]]*\]|\([^)]*\)|<[^>]*>', ' ', title)
    title = re.split(r'\s[|｜]\s?|｜', title)[0]
    title = re.sub(r'\s-\s[^-]{2,12}$', '', title)
    for old, new in SAME:
        title = title.replace(old, new)
    title = re.sub(r"['\"‘’“”]", '', title)
    return re.sub(r'\s+', ' ', title).strip()


# "금리 상승 부담에 코스피 하락": the rate rose, the index fell. The driver's own move is not the index's.
DRIVER_MOVE = re.compile(r'(?:금리|국채|수익률|유가|환율|원화|달러|물가|CPI|PCE|금값|관세)(?:(?!코스피|코스닥|증시|나스닥|다우|지수)[^…⋯·,]){0,6}?'
                         r'(?:' + UP + '|' + DOWN + ')')


def direction(title):
    """+1, -1, or 0 when a title reports both ways or neither. The last move word wins only after a turn word."""
    title = DRIVER_MOVE.sub(' ', title)
    turned = re.findall(r'(상승|하락|반등|약세|강세)\s?전환', title)
    if turned:
        return 1 if turned[-1] in ('상승', '반등', '강세') else -1
    up, down = list(re.finditer(UP, title)), list(re.finditer(DOWN, title))
    if up and down:
        turn = re.search(r'전환|반납|딛고|뒤집|끝|에도', title)
        if not turn:
            return 0
        return 1 if up[-1].start() > down[-1].start() else -1
    return 1 if up else -1 if down else 0


def topics(text):
    """Specific words of a reason: no filler, no move, no trader."""
    out = []
    for word in re.findall(r'[A-Za-z가-힣]+(?:[&.][A-Za-z]+)*|[美中日]', text):
        bare = JOSA.sub('', word) if len(word) > 2 else word
        if len(bare) < 2 and bare not in '美中日' or bare in CARRIER or NOISE.search(bare):
            continue
        out.append(bare)
    return out


# Recurring drivers. Newsrooms word the same driver differently, so each one is counted once per outlet.
# (id, direction, public label, pattern)
_BAD = r'(?:급락|하락|약세|조정|부진|쇼크|충격|폭락|흔들|한파)'
_GOOD = r'(?:급등|상승|강세|반등|랠리|훈풍|호조|질주|날개|온기)'
_USTECH = r'(?:(?:美|미국|뉴욕)\s?(?:발|(?:발\s?)?(?:증시|반도체주?|기술주|AI주|빅테크|나스닥))|나스닥|빅테크|필라델피아\s?반도체|엔비디아|마이크론)'
THEMES = (
    ('export_control', -1, '미국의 반도체 수출통제', r'수출통제|칩\s?통제'),
    ('us_inflation', -1, '미국 물가 부담', r'(?:CPI|PCE|물가)[^…⋯·,]{0,6}(?:쇼크|충격|부담|우려|악재|공포)'),
    ('us_inflation', 1, '미국 물가 안도', r'(?:CPI|PCE|물가)[^…⋯·,]{0,6}(?:둔화|안도|안정|훈풍)'),
    ('rates', -1, '금리 부담', r'(?:금리|긴축|매파|국채)[^…⋯·,]{0,8}(?:상승|인상|부담|급등|우려|쇼크|공포|발작)|매파\s?(?:연준|발언)'),
    ('rates', 1, '금리 부담 완화', r'(?:금리|국채금리)[^…⋯·,]{0,6}(?:인하|안정|급락|하락|완화)'),
    ('ai_worry', -1, 'AI 투자 우려', r'AI(?!주)[^…⋯,]{0,12}(?:거품|버블|부채|우려|수익성|쇼크|투심|자금난|불안|공포|회의론|고평가)'),
    ('ai_hope', 1, 'AI 투자 기대', r'AI(?!주)[^…⋯,]{0,10}(?:우려\s?완화|우려\s?해소|훈풍|기대|낙관|호재)'),
    ('us_market', -1, '미국 기술주 약세', _USTECH + r'[^…⋯·,]{0,8}' + _BAD),
    ('us_market', 1, '미국 증시 강세', _USTECH + r'[^…⋯·,]{0,8}' + _GOOD),
    ('tariff', -1, '관세 우려', r'관세[^…⋯·,]{0,8}(?:우려|충격|쇼크|인상|부과|폭탄|위협|리스크)'),
    ('tariff', 1, '관세 부담 완화', r'관세[^…⋯·,]{0,8}(?:완화|유예|인하|타결|합의|해소)'),
    ('conflict', -1, '지정학 불안', r'(?:지정학|이란|중동|전쟁|호르무즈|북한|대만)[^…⋯·,]{0,8}(?:우려|충돌|리스크|긴장|공습|위기|불안|공포|격화)'),
    ('conflict', 1, '지정학 긴장 완화', r'휴전|종전|(?:이란|중동|지정학)[^…⋯·,]{0,8}(?:완화|합의|타결|해소)'),
    ('oil', -1, '유가 상승 부담', r'유가[^…⋯·,]{0,6}(?:급등|상승|부담|쇼크|충격)'),
    ('currency', -1, '원화 약세 부담', r'(?:환율[^…⋯·,]{0,6}(?:급등|부담|쇼크|우려)|원화\s?약세)'),
    ('support_fund', 1, '증안펀드 기대', r'증안펀드'),
    ('dip_buying', 1, '급락 뒤 저가 매수', r'저가\s?매수|반발\s?매수'),
)
THEMES = tuple((name, sign, label, re.compile(pattern)) for name, sign, label, pattern in THEMES)
# "despite X" is the opposite of a reason, and "after shaking off X" is about the day before.
# A clause about the move shrinking or a rebound inside the day argues for the other side.
OPPOSITE = re.compile(r'[^…⋯·,]*(?:낙폭|상승폭|오름폭|내림폭)[^…⋯·,]{0,6}(?:축소|만회|줄|반납)[^…⋯·,]*')
DESPITE = re.compile(r'[^…⋯,]*?(?:에도|딛고|불구하고|뚫고|이겨낸|올랐는데|했더니)(?=[\s…⋯,]|$)')
FLOW = {-1: re.compile(r'(?:외국인|외인|기관)[^…⋯]{0,14}(?:매도|팔자|이탈|투매|던지|순매도)'),
        1: re.compile(r'(?:외국인|외인|기관)[^…⋯]{0,14}(?:매수|사자|귀환|복귀|순매수)')}


def argument(title):
    return DESPITE.sub(' ', OPPOSITE.sub(' ', title))


def reasons(title):
    """The pieces of a tidy title that are written as a reason."""
    found = []
    for piece in re.split(r'[…⋯·]{1,3}\s?|\.{2,3}|,\s|;\s|\s·\s', argument(title)):
        for match in re.finditer(r'(.{2,34}?)(?:에|로|으로|덕에|탓에|속)(?=\s|$)', piece):
            chunk = match.group(1).strip()
            if topics(chunk) and not re.search(r'만$|선$|\d', chunk):
                found.append(chunk)
        if REASON_END.search(piece) and topics(piece) and not re.search(KR + '|' + US, piece):
            found.append(piece.strip())
    return found


def _label(chunks, key):
    """The shortest common wording, cleaned. Only a phrase that contains the topic word is allowed."""
    options = Counter()
    for chunk in chunks:
        # "X 충격에 반도체주 약세" names X: keep the clause that holds the topic.
        chunk = next((part for part in re.split(r'(?<=\S)(?:에|로|으로)\s', chunk) if key in part), chunk)
        words = chunk.split()
        while words and (NOISE.search(words[0]) or not topics(words[0]) and JOSA.sub('', words[0]) not in CARRIER | WIDE):
            words.pop(0)
        while words and NOISE.search(words[-1]):
            words.pop()
        text = ' '.join(words)
        if len(text) > 3 and not text.endswith('물가'):
            text = re.sub(r'(에|로|으로|은|는|이|가|을|를|의)$', '', text)
        # A public label must read as a reason ("젠슨 황 복귀"), not as a cut piece ("엔비디아발 반도체주").
        if key in text and LABEL_END.search(text) and 2 <= len(text) <= 20 and not NOISE.search(text):
            options[text] += 1
    if not options:
        return f'{key} 관련 소식'
    # Agreement first, then the phrase that says more.
    return sorted(options, key=lambda text: (-options[text], -len(text), text))[0]


def cause(rows, market, sign, minimum=MIN_OUTLETS):
    """What the outlets name for a move in this direction.

    kind 'reason': at least `minimum` outlets name the same driver. kind 'flow': none do, but that many outlets
    name foreign or institutional trading, which says who moved the market and not why. Otherwise None.
    """
    noun = KR if market == 'KR' else US
    matched = []
    for row in rows:
        text = tidy(row['title'])
        if re.search(NOT_NOW, row['title']) or not re.search(noun, text) or direction(text) != sign:
            continue
        if market == 'KR' and re.search(US, text) and not re.search(r'코스피|코스닥|삼성전자|하이닉스|삼전닉스', text):
            continue
        if not INDEX[market].search(text):
            continue   # a report on one company or KOSDAQ is no vote on why the index moved
        matched.append((row, text))
    links, chunks, labels, flow = defaultdict(list), defaultdict(list), {}, []
    for row, text in matched:
        body = argument(text)
        for name, side, label, pattern in THEMES:
            if side == sign and pattern.search(body):
                if market == 'US' and name == 'us_market':
                    continue   # the US index falling is the move, not its reason
                links['*' + name].append(row)
                labels['*' + name] = label
        for chunk in dict.fromkeys(reasons(text)):
            for key in set(topics(chunk)):
                if key not in WIDE and not any(side == sign and pattern.search(key) for _, side, _, pattern in THEMES):
                    links[key].append(row)
                    chunks[key].append(chunk)
        if FLOW[sign].search(body):
            flow.append(row)
    votes = {key: len({outlet(row['host']) for row in found}) for key, found in links.items()}
    # Enough support comes first; then "the US market fell" gives way to whatever moved it, and a named event beats a
    # recurring driver at equal support: it says more.
    ranked = sorted(votes, key=lambda key: (votes[key] < minimum, key == '*us_market', -votes[key], key.startswith('*'), -len(links[key]), key))
    out = {'reports': len(matched), 'outlets': len({outlet(row['host']) for row, _ in matched}),
           'ranked': [(key, votes[key]) for key in ranked[:6]], 'causes': [], 'kind': None}

    def entry(key, label, found):
        picked, used = [], set()
        for row in sorted(found, key=lambda row: row['seen'], reverse=True):
            who = outlet(row['host'])
            if who not in used and row['url'].startswith('https://'):
                used.add(who)
                picked.append({'outlet': OUTLETS[who], 'url': row['url'].replace(':443/', '/')})
        return {'key': key.lstrip('*'), 'label': label, 'outlets': len({outlet(row['host']) for row in found}),
                'links': picked[:3]}

    taken = set()
    for key in ranked:
        if votes[key] < minimum or len(out['causes']) == 2:
            break
        if not any(row['url'].startswith('https://') for row in links[key]):
            continue
        urls = {row['url'] for row in links[key]}
        if len(urls & taken) * 2 > len(urls):
            continue   # the same reports under another word
        taken |= urls
        label = labels.get(key) or _label(chunks[key], key)
        if all(label != item['label'] for item in out['causes']):
            out['causes'].append(entry(key, label, links[key]))
    if out['causes']:
        out['kind'] = 'reason'
    elif len({outlet(row['host']) for row in flow}) >= minimum:
        out['kind'] = 'flow'
        out['causes'] = [entry('flow', '외국인·기관 매도' if sign < 0 else '외국인·기관 매수', flow)]
    return out


# Public file -------------------------------------------------------------------------------------------------------

QUIET_PCT = 0.5
MARKETS = {
    # market: (index key, public name, local clock, collection start from the session day's 00:00 UTC, length)
    'KR': ('kospi', '코스피', timedelta(hours=9), timedelta(hours=-1, minutes=-30), timedelta(hours=13)),
    'US': ('sp500', 'S&P 500 ETF', timedelta(hours=-5), timedelta(hours=20), timedelta(hours=10)),
}


def _parse(value):
    text = str(value).strip()
    if re.fullmatch(r'\d{8}|\d{4}-\d{2}-\d{2}', text):
        # The Korean exchange feed gives only the session date: take that day's 15:30 KST close.
        try:
            return datetime.strptime(text.replace('-', ''), '%Y%m%d').replace(hour=6, minute=30, tzinfo=UTC)
        except ValueError:
            return None
    try:
        moment = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    return moment.astimezone(UTC) if moment.tzinfo else None


def _public(label):
    for old, new in (('美', '미국 '), ('中', '중국 '), ('日', '일본 ')):
        label = label.replace(old, new)
    return re.sub(r'\s+', ' ', label).strip()


FACTS = {
    'KR': (('kosdaq', '코스닥', 'pct'), ('usd_krw', '원/달러', 'won'), ('soxx', '미국 반도체 ETF', 'pct')),
    'US': (('nasdaq100', '나스닥100 ETF', 'pct'), ('soxx', '미국 반도체 ETF', 'pct'), ('us10y', '미국 10년물 금리', 'rate')),
}


def _signed(value):
    return f'{value:+.2f}%'.replace('-', '−')


def facts(market, signals):
    out = []
    for key, name, style in FACTS[market]:
        signal = signals.get(key) or {}
        value, pct = signal.get('value'), signal.get('changePct')
        if signal.get('status') != 'ok' or not all(isinstance(n, (int, float)) and not isinstance(n, bool) for n in (value, pct)):
            continue
        text = {'pct': _signed(pct), 'won': f'{value:,.0f}원 ({_signed(pct)})', 'rate': f'{value:.2f}%'}[style]
        out.append({'label': name, 'text': text})
    return out


def upcoming(snapshot, now):
    out = []
    for event in (snapshot.get('macroEvents') or {}).values():
        following = (event or {}).get('nextRelease') or {}
        when = _parse(following.get('scheduledAt'))
        if when and when > now and following.get('label'):
            out.append({'at': when.isoformat().replace('+00:00', 'Z'), 'label': '미국 ' + str(following['label'])[:30]})
    return sorted(out, key=lambda item: item['at'])[:3]


def summary(kind, causes, sign, pct, market='KR', early=False):
    """One sentence in our own words. It never says more than the count supports."""
    verb = '오른' if sign > 0 else '내린'
    if kind == 'reason':
        subject = '코스피가' if market == 'KR' else '미국 증시가'
        return f"언론사 {causes[0]['outlets']}곳이 {subject} {verb} 이유로 꼽았어요."
    if kind == 'flow':
        return f"{causes[0]['label']}가 컸다는 기사는 많지만, 왜 그랬는지는 뚜렷하지 않아요."
    if abs(pct) < QUIET_PCT:
        return '크게 움직이지 않은 날이에요.'
    if early:
        return '아직 여러 언론사가 함께 꼽은 이유가 없어요. 기사가 모이면 다시 확인해요.'
    return '여러 언론사가 함께 꼽은 뚜렷한 이유를 찾지 못했어요.'


def market_block(market, snapshot, now, cache, fetch=_fetch):
    key, name, clock, offset, length = MARKETS[market]
    signal = (snapshot.get('signals') or {}).get(key) or {}
    as_of, pct = _parse(signal.get('dataAsOf')), signal.get('changePct')
    if signal.get('status') != 'ok' or as_of is None or isinstance(pct, bool) or not isinstance(pct, (int, float)):
        return None
    session = (as_of + clock).date()   # an after-hours New York quote is past midnight in UTC
    start = datetime(session.year, session.month, session.day, tzinfo=UTC) + offset
    end = min(now, start + length)
    if end <= start or now - as_of > timedelta(days=5):
        return None
    rows, files = collect(start, end, cache, fetch)
    if files['missing'] * 4 > files['files'] or not rows:
        return None   # a quarter of the index is absent: silence is safer than "no reason found"
    sign = 1 if pct > 0 else -1
    if abs(pct) < QUIET_PCT:
        kind, causes, reports, outlets = None, [], 0, 0
    else:
        found = cause(rows, market, sign)
        kind, causes, reports, outlets = found['kind'], found['causes'], found['reports'], found['outlets']
    causes = [{'label': _public(item['label']), 'outlets': item['outlets'], 'links': item['links']} for item in causes]
    text = summary(kind, causes, sign, pct, market, early=end < start + length - timedelta(hours=2))
    return {'market': market, 'index': name, 'session': session.isoformat(), 'changePct': round(float(pct), 2),
            'kind': kind, 'summary': text, 'causes': causes, 'facts': facts(market, snapshot['signals']), 'reports': reports, 'outlets': outlets,
            'checkedThrough': end.isoformat().replace('+00:00', 'Z')}


def build(snapshot, now, cache, fetch=_fetch):
    blocks = [market_block(market, snapshot, now, cache, fetch) for market in MARKETS]
    result = {'schema': SCHEMA, 'generatedAt': now.astimezone(UTC).isoformat().replace('+00:00', 'Z'),
              'source': {'name': 'The GDELT Project', 'url': 'https://www.gdeltproject.org/'},
              'markets': [block for block in blocks if block], 'next': upcoming(snapshot, now)}
    check(result)
    return result


def check(result):
    """Refuse to publish anything outside the agreed shape: no headline, no body, https links to known outlets only."""
    if set(result) != {'schema', 'generatedAt', 'source', 'markets', 'next'} or result['schema'] != SCHEMA or not result['markets']:
        raise ValueError('market news shape')
    for block in result['markets']:
        if set(block) != {'market', 'index', 'session', 'changePct', 'kind', 'summary', 'causes', 'facts', 'reports', 'outlets',
                          'checkedThrough'} or block['market'] not in MARKETS or block['kind'] not in ('reason', 'flow', None):
            raise ValueError('market news block')
        if bool(block['causes']) != bool(block['kind']) or len(block['causes']) > 2:
            raise ValueError('market news causes')
        for item in block['causes']:
            if set(item) != {'label', 'outlets', 'links'} or not 2 <= len(item['label']) <= 26 \
                    or item['outlets'] < MIN_OUTLETS or not 1 <= len(item['links']) <= 3:
                raise ValueError('market news cause')
            for link in item['links']:
                host = urllib.parse.urlsplit(link['url'])
                if set(link) != {'outlet', 'url'} or host.scheme != 'https' or host.username or host.password \
                        or OUTLETS.get(outlet(host.hostname or '')) != link['outlet']:
                    raise ValueError('market news link')


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--snapshot', required=True)
    parser.add_argument('--cache', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    snapshot = json.loads(Path(args.snapshot).read_text('utf-8'))
    result = build(snapshot, datetime.now(UTC), args.cache)
    Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=1, allow_nan=False), 'utf-8')
    for block in result['markets']:
        print(block['market'], block['session'], block['changePct'], block['kind'], [item['label'] for item in block['causes']])


if __name__ == '__main__':
    main()
