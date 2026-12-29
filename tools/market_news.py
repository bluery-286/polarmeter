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
import http.client
import io
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import market_news_big as big
import market_news_price as price
import market_news_us as us
from polarmeter_last_close_policy import session_close_reference

SCHEMA = 'polarmeter-market-news-v1'
BASE = 'https://data.gdeltproject.org/gdeltv2/'
UTC = timezone.utc
STEP = timedelta(minutes=15)
MAX_ZIP = 40_000_000
MAX_CSV = 200_000_000
FILE_SECONDS = 15     # one file, however slowly it drips
COLLECT_SECONDS = 30   # one collect(). Three of them must fit in the workflow's 180 seconds; what is cached stays, so the next run goes on from there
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
LABEL_END = re.compile('(?:' + REASON_END.pattern + r'|호실적|흑자|적자|동결|공식화|압승|완패|상장|사임|타결|결렬|규제|파산|해킹|중단|연장|서명|발효|체결|승인|유예|연기|철회|취소|무산|임박|본격화|해제)$')
SAME = (('앤스로픽', '앤트로픽'), ('외인', '외국인'), ('젠슨황', '젠슨 황'), ('수출규제', '수출통제'), ('수출 규제', '수출통제'), ('수출 통제', '수출통제'),
        ('반도체 규제', '반도체 수출통제'), ('증시안정펀드', '증안펀드'), ('發', '발 '), ('산타 랠리', '산타랠리'),
        ('미·중', '미중'), ('미ㆍ중', '미중'), ('한·미', '한미'), ('한ㆍ미', '한미'), ('무역 휴전', '무역휴전'))


def _fetch(stamp, opener=urllib.request.urlopen, english=False):
    """Rows from one 15-minute file: {'seen','host','url','title'}. None when the file is missing or broken."""
    name = f'{stamp:%Y%m%d%H%M%S}' + ('.gkg.csv.zip' if english else '.translation.gkg.csv.zip')
    try:
        request = urllib.request.Request(BASE + name, headers={'User-Agent': 'polarmeter-market-news'})
        until, blob = time.monotonic() + FILE_SECONDS, b''
        with opener(request, timeout=8) as reply:
            while part := reply.read1(1 << 20):   # what has arrived so far; read() waits for the whole piece and never looks at the clock
                blob += part
                if len(blob) > MAX_ZIP or time.monotonic() > until:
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
    except (OSError, urllib.error.URLError, zipfile.BadZipFile, zlib.error, http.client.HTTPException, EOFError, ValueError, IndexError, RuntimeError):
        return None
    rows, readable = [], 0
    for line in text.split('\n'):
        cells = line.split('\t')
        readable += len(cells) >= 27
        if len(cells) < 27 or not (us.outlet_en(cells[3]) if english else 'srclc:kor' in cells[25]):
            continue
        title = re.search(r'<PAGE_TITLE>(.*?)</PAGE_TITLE>', cells[26])
        if title:
            rows.append({'seen': stamp.replace(tzinfo=UTC).isoformat(), 'host': cells[3], 'url': cells[4],
                         'title': html.unescape(title.group(1))})
    return rows if readable else None   # an empty or reshaped file is a failure, not a quiet quarter hour


def _fetch_english(stamp):
    return _fetch(stamp, english=True)


def outlet(host):
    host = str(host).lower().removeprefix('www.')
    return next((key for key in OUTLETS if host == key or host.endswith('.' + key)), None)


def collect(start, end, cache, fetch=_fetch, workers=4, keep=outlet):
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

    until, lost = time.monotonic() + COLLECT_SECONDS, []

    def one(stamp):
        path = cache / f'{stamp:%Y%m%d%H%M}.json'
        try:
            saved = json.loads(path.read_text('utf-8'))
            if isinstance(saved, list) and all(isinstance(row, dict) and all(isinstance(row.get(key), str) for key in ('seen', 'host', 'url', 'title')) for row in saved):
                return saved
        except (OSError, ValueError):
            pass   # not there yet, or a broken copy: download it again
        # Past the time limit, or when a quarter is already missing (the caller drops the lot), stop asking.
        rows = None if time.monotonic() > until or len(lost) * 4 > len(stamps) else fetch(stamp)
        if rows is None:
            lost.append(stamp)
            return None
        rows = [row for row in rows if keep(row['host'])]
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
    ('conflict', 1, '지정학 긴장 완화', r'(?<!무역)(?<!관세)(?<!관세 )휴전|종전|(?:이란|중동|지정학)[^…⋯·,]{0,8}(?:완화|합의|타결|해소)'),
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


def _says_what(label):
    """Does a phrase say what happened, and not only who ("알파벳 쇼크") or that something did ("연장", "규제 우려")?"""
    rest = re.sub(r'젠슨\s?황', ' ', label)
    for pattern in [pattern for _, _, pattern in COMPANIES] + [pattern for _, pattern in PARTNERS]:
        rest = pattern.sub(' ', rest)
    words = [word for word in topics(rest) if word not in ('미국', '중국', '일본', '국내', '정부', '주가', '이중', '겹악재', '겹호재', '겹', '잇단', '연이은')]
    return bool(words) if rest != label else any(not LABEL_END.match(word) for word in words)


def _label(chunks, key, texts=()):   # texts: {(newsroom, title)}
    """The shortest common wording, cleaned, or None. Only a phrase that contains the topic word and says what happened."""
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
        if key in text and LABEL_END.search(text) and 2 <= len(text) <= 20 and not NOISE.search(text) and _says_what(text):
            options[text] += 1
    others = lambda text: [word for word in topics(text) if word != key and not LABEL_END.match(word)]
    for text in [text for text in options if others(text) and texts]:   # one newsroom's own detail is not what the others said
        if not all(len({who for who, title in texts if word in title}) >= 2 for word in others(text)):
            del options[text]
    if not options:
        return None
    spaced = Counter()   # "무역휴전" and "무역 휴전" are one wording
    for text, count in options.items():
        spaced[text.replace(' ', '')] += count
    options = {text: spaced[text.replace(' ', '')] for text in options}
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

    told = defaultdict(set)   # every (newsroom, title) of the day that names the topic, to check a detail against
    for row in rows:
        text = tidy(row['title'])
        for key in ranked[:12]:
            if key in text:
                told[key].add((outlet(row['host']), text))
    taken = set()
    for key in ranked:
        if votes[key] < minimum or len(out['causes']) == 2:
            break
        if not any(row['url'].startswith('https://') for row in links[key]):
            continue
        urls = {row['url'] for row in links[key]}
        if len(urls & taken) * 2 > len(urls):
            continue   # the same reports under another word
        label = labels.get(key) or _label(chunks[key], key, told[key])
        if not label:
            continue   # a word nobody can place, like "연장" alone, is no reason
        taken |= urls
        if all(label != item['label'] for item in out['causes']):
            out['causes'].append(entry(key, label, links[key]))
    if out['causes']:
        out['kind'] = 'reason'
    elif len({outlet(row['host']) for row in flow}) >= minimum:
        out['kind'] = 'flow'
        out['causes'] = [entry('flow', '외국인·기관 매도' if sign < 0 else '외국인·기관 매수', flow)]
    return out


# Stocks in the news. The headline is written here from facts the titles agree on (which company, how far it moved, the
# reason or the event); a newsroom's own headline is never copied. Large listed companies only: a small stock that jumped
# today is exactly what this app must not point at.
# (public name, market, pattern)
COMPANIES = (
    ('삼성전자', 'KR', r'삼성전자(?!서비스)|삼전(?=[·ㆍ\s,닉]|$)'), ('SK하이닉스', 'KR', r'하이닉스|삼전닉스|(?<=[·ㆍ])(?:닉스|하닉)'), ('현대차', 'KR', r'현대차(?!증권)'),
    ('기아', 'KR', r'(?<![가-힣])기아(?=[,·ㆍ\s은는가…⋯]|$)'), ('LG에너지솔루션', 'KR', r'LG에너지솔루션|LG엔솔'), ('삼성SDI', 'KR', r'삼성SDI'),
    ('삼성바이오로직스', 'KR', r'삼성바이오로직스|삼바(?=[,\s])'), ('셀트리온', 'KR', r'셀트리온'), ('알테오젠', 'KR', r'알테오젠'),
    ('한화에어로스페이스', 'KR', r'한화에어로'), ('한화오션', 'KR', r'한화오션'), ('한화시스템', 'KR', r'한화시스템'), ('현대로템', 'KR', r'현대로템'),
    ('HD현대중공업', 'KR', r'HD현대중공업'), ('HD한국조선해양', 'KR', r'HD한국조선해양'), ('삼성중공업', 'KR', r'삼성중공업|삼성重'),
    ('두산에너빌리티', 'KR', r'두산에너빌리티|두산에너빌'), ('네이버', 'KR', r'(?:네이버|NAVER)(?!클라우드|웹툰|페이)'), ('카카오', 'KR', r'카카오(?!뱅크|페이|게임|모빌|엔터|톡|T)'),
    ('카카오뱅크', 'KR', r'카카오뱅크'), ('LG전자', 'KR', r'LG전자'), ('LG화학', 'KR', r'LG화학'), ('삼성전기', 'KR', r'삼성전기'), ('LG이노텍', 'KR', r'LG이노텍'),
    ('포스코홀딩스', 'KR', r'포스코홀딩스|POSCO홀딩스'), ('포스코퓨처엠', 'KR', r'포스코퓨처엠'), ('에코프로', 'KR', r'에코프로(?!비엠|머티)'), ('에코프로비엠', 'KR', r'에코프로비엠'),
    ('SK이노베이션', 'KR', r'SK이노베이션|SK이노'), ('SK텔레콤', 'KR', r'SK텔레콤|SKT'), ('KT', 'KR', r'(?<![A-Z])KT(?![A-Z&]|\s?위즈|스카이|알파|클라우드|SAT)'), ('한국전력', 'KR', r'한국전력|한전(?![가-힣])'),
    ('KB금융', 'KR', r'KB금융'), ('신한지주', 'KR', r'신한(?:지주|금융)'), ('고려아연', 'KR', r'고려아연'), ('크래프톤', 'KR', r'크래프톤'), ('하이브', 'KR', r'하이브(?!리드|로)'),
    ('한미반도체', 'KR', r'한미반도체'), ('대한항공', 'KR', r'대한항공'), ('삼성물산', 'KR', r'삼성물산'), ('GS건설', 'KR', r'GS건설'), ('현대건설', 'KR', r'현대건설'), ('LIG D&A', 'KR', r'LIG\s?D&A|LIG넥스원'),
    ('아모레퍼시픽', 'KR', r'아모레퍼시픽'), ('삼양식품', 'KR', r'삼양식품'), ('HMM', 'KR', r'HMM'),
    ('엔비디아', 'US', r'엔비디아'), ('테슬라', 'US', r'테슬라'), ('애플', 'US', r'애플(?!비|워치|코리아|뮤직|페이)'), ('마이크로소프트', 'US', r'마이크로소프트|(?<![A-Z])MS(?![A-Z])'),
    ('구글(알파벳)', 'US', r'구글|알파벳'), ('아마존', 'US', r'아마존'), ('메타', 'US', r'(?<![가-힣])메타(?=[,·ㆍ\s…⋯]|$)'), ('마이크론', 'US', r'마이크론'), ('브로드컴', 'US', r'브로드컴'),
    ('AMD', 'US', r'(?<![A-Z])AMD(?![A-Z])'), ('인텔', 'US', r'인텔(?!리)'), ('오라클', 'US', r'오라클'), ('팔란티어', 'US', r'팔란티어'), ('TSMC', 'US', r'TSMC'), ('넷플릭스', 'US', r'넷플릭스'),
    ('나이키', 'US', r'나이키'), ('쿠팡', 'US', r'쿠팡(?!플레이|이츠)'),
)
COMPANIES = tuple((name, market, re.compile(pattern)) for name, market, pattern in COMPANIES)
MOVE_UP = r'급등|폭등|강세|상승(?!률|세\s?꺾)|오름세|신고가|껑충|불기둥|↑'
MOVE_DOWN = r'급락|폭락|약세|하락|내림세|신저가|털썩|↓'
SHARE = re.compile(r'특징주|종목\s?NOW|주가|장\s?초반|장중|신고가|신저가|강세|약세|급등|급락|폭등|폭락|[↑↓]')
# "판매 20% 급감", "영업이익 상승", "목표가": a number that is not today's share price.
NOT_SHARE = re.compile(r'판매|점유율|매출|영업익|영업이익|순이익|수출(?!통제)|가격|요금|거래액|생산|전망|목표가|내년|올해|지난해|작년|지난달|[1-4]분기|상반기|하반기|\d+월|최근|한\s?달|일주일|이번\s?주|지난주|ETF|채권|회고|결산|왜\s?안|땐|때|고점|프리\s?마켓|애프터\s?마켓|개장\s?전|야간서|레버리지|ELS|ETN|시총|전날')
# Events, by wording that several newsrooms share. (public wording, tone, pattern)
EVENTS = (
    ('압수수색', -1, r'압수수색'), ('파업', -1, r'파업(?!\s?(?:철회|유보))'), ('리콜', -1, r'리콜'), ('유상증자', -1, r'유상증자|유증'),
    ('해킹·정보 유출', -1, r'해킹|정보\s?유출'), ('과징금', -1, r'과징금'), ('자사주 매입·소각', 1, r'자사주[^…⋯,]{0,10}(?:매입|소각)'),
    ('공급 계약', 1, r'공급\s?계약|공급계약'), ('수주', 1, r'수주(?!전|\s?실패|\s?불발)'), ('기술수출', 1, r'기술\s?수출|기술이전'), ('양산·출하 시작', 1, r'양산[^…⋯,]{0,6}(?:출하|시작|돌입)|첫\s?출하'),
    ('판매 감소', -1, r'판매[^…⋯·,]{0,10}(?:감소|급감|↓|뒷걸음)'), ('판매 증가', 1, r'판매[^…⋯·,]{0,10}(?:증가|급증|↑|신기록|최대)'),
    ('인수 추진', 0, r'인수(?!위|인계|기)'), ('합병', 0, r'합병'), ('회사 분할', 0, r'물적\s?분할|인적\s?분할'), ('공개매수', 0, r'공개\s?매수'), ('전기요금 동결', -1, r'전기요금[^…⋯,]{0,8}동결'),
    ('협력', 0, r'협력|맞손|손\s?잡|업무협약|MOU|동맹'),
)
EVENTS = tuple((label, tone, re.compile(pattern)) for label, tone, pattern in EVENTS)
PARTNERS = (('오픈AI', re.compile('오픈AI')), ('앤트로픽', re.compile('앤트로픽')), ('현대글로비스', re.compile('현대글로비스')), ('SK온', re.compile('SK온')))
WHY_CUT = re.compile(r'코스피|코스닥|증시|외국인|기관|개인|투자자|특징주|장\s?초반|장중|주가|하루|거래일|만에|동반|나란히|[?!]|\d+%|' + MOVE_UP + '|' + MOVE_DOWN)
# What a reason must sound like for a rise and for a fall. Anything else is left out rather than guessed.
WHY_SIDE = {1: re.compile(r'(?:훈풍|호재|기대감?|호실적|수주|공급\s?계약|증액|완화|협력|타결|통과|출시|상향|복귀|개선|흑자|배당|소각)$'),
            -1: re.compile(r'(?:우려|쇼크|충격|악재|부담|공포|리스크|불안|규제|통제|여파|부진|둔화|하향|적자|과징금|중단)$')}
PRIVATE = re.compile(r'불륜|사생활|이혼|스캔들|성추|사망|투신|눈물')   # a person's private life is not a market reason here
SETTLED = re.compile(r'털었|털고|검거|재개|정상화|복구|불복|소송|손배|패소|승소|정지|철회|취소|무산|부인|기각|각하|무혐의|불기소|불송치|사실\s?없|잔고|누적|돌파|반사이익|예방|방지|대책|청약률|전망|기대|추진설')
MAX_STOCKS = 4   # for each market
SMALL_PCT = 0.5    # a stock that hardly moved is no news, whatever a title said during the day
ALONE_PCT = 3.0    # without a reason, only a large move is worth a line


def _why(text, sign):
    """The reason a title gives for a share price move, in a public wording, or None."""
    body = argument(text)
    if PRIVATE.search(body):
        return None
    for _, side, label, pattern in THEMES:
        if side == sign and label not in ('미국 기술주 약세', '미국 증시 강세') and pattern.search(body):
            return label
    options = []
    for piece in re.split(r'[…⋯]{1,3}\s?|\.{2,3}|,\s', body):
        for chunk in re.split(r'[ㆍ·]', re.split(r'(?<=\S)(?:에도|에|로|으로|속)(?=\s)', piece)[0]):
            chunk = re.sub(r'\s+', ' ', chunk).strip(' ,')
            if not any(pattern.search(chunk) for _, _, pattern in COMPANIES) and WHY_SIDE[sign].search(chunk) \
                    and not WHY_CUT.search(chunk) and _says_what(chunk) and 4 <= len(chunk) <= 18 and len(chunk.split()) >= 2:
                options.append(chunk)
    return _public(options[0]) if options else None


def _move(row, text, pattern):
    """(sign, whole percent or None) when a title is about today's share price of this company."""
    if not SHARE.search(row['title']) or NOT_SHARE.search(text):
        return None
    hit = pattern.search(text)
    head = re.match(r'([^\s,…⋯]{2,14}),', text)
    if head and not pattern.search(head[1]) and not INDEX['KR'].search(head[1]) and not INDEX['US'].search(head[1]):
        return None   # "휴림로봇, 삼성전기에 로봇 공급…23% 급등" is about the first company
    after = re.split(r'[…⋯]|\.{2,3}|;', text[hit.start():])[0]
    first = re.search(MOVE_UP + '|' + MOVE_DOWN, after)
    if first:   # "A 3%↓·B 5%↑": the next company's move is not A's
        after = after[:min((first.end() + m.start() for _, _, other in COMPANIES for m in [other.search(after[first.end():])] if m), default=len(after))]
    up, down = re.search(MOVE_UP, after), re.search(MOVE_DOWN, after)
    if bool(up) == bool(down):
        return None
    move = up or down
    others = [name for name, _, other in COMPANIES if other is not pattern and other.search(after[len(hit.group()):move.start()])]
    index = re.search(r'코스피|코스닥|지수|증시|환율|비트코인|ETF|株|주(?=\s)', after[len(hit.group()):move.start()])
    if index or others and not re.match(r'[·ㆍ]', after[len(hit.group()):]) and hit.group() != '삼전닉스':
        return None
    # The number counts only when it is this company's: the first one after the name, with a move word right behind it,
    # and no other company, index or range on the way.
    tail = after[len(hit.group()):]
    size = re.search(r'(?<![~∼～.\-\d])(\d{1,2})(?:\.\d+)?%대?\s?(?:' + MOVE_UP + '|' + MOVE_DOWN + ')', tail)
    between = tail[:size.start()] if size else ''
    if size and (re.search(r'\d%|[·ㆍ~∼～]\s?$|코스피|코스닥|지수|증시|나스닥|다우|환율|유가|금리', between)
                 or any(other.search(between) for _, _, other in COMPANIES)):
        size = None
    early = re.search(r'장\s?초반|장중|출발|개장|오전', row['title'])   # an early number is wrong by the close
    if early or hit.group() == '삼전닉스' or not size or not 1 <= int(size[1]) <= 30:
        return (1 if up else -1), None
    return (1 if up else -1), int(size[1])


COOPERATE = next(pattern for label, _, pattern in EVENTS if label == '협력')


def _partners_part(text):
    """The words of a title that can name who cooperates. "삼성전자 하락…현대차·구글, 자율주행 협력" is not about Samsung."""
    pieces = re.split(r'[…⋯]+|\.{2,3}|[;|]', text)
    at = next((i for i, piece in enumerate(pieces) if COOPERATE.search(piece)), None)
    if at is None:
        return ''

    everyone = [pattern for _, _, pattern in COMPANIES] + [pattern for _, pattern in PARTNERS]

    def named(piece):   # a company that only moved is not a side of the deal
        deal = next((part for part in re.split(r',\s*', piece) if COOPERATE.search(part)), '')
        if sum(bool(pattern.search(deal)) for pattern in everyone) >= 2:
            return deal   # "삼성전자, 현대차·구글 협력에 하락": both sides are already in these words
        kept = [part for part in re.split(r',\s*', piece) if COOPERATE.search(part) or not re.search(MOVE_UP + '|' + MOVE_DOWN, part)]
        kept = ', '.join(kept)
        return kept if any(pattern.search(kept) for pattern in everyone) else ''
    return named(pieces[at]) or (named(pieces[at - 1]) if at else '')


def _event(text, pattern, event, label):
    """Is this title about this company doing or meeting the event, right now?"""
    hit, what = pattern.search(text), event.search(text)
    if not hit or not what or SETTLED.search(text) or re.search(r'배구|야구|농구|축구|KOVO|선발|감독', text):
        return False
    if label == '협력':
        return bool(pattern.search(_partners_part(text)))
    first = min((m.start() for _, _, other in COMPANIES for m in [other.search(text)] if m), default=0)
    # The company named first is the subject; "LG엔솔에 공급 계약" and "A와 B" make it the other side.
    return hit.start() == first and hit.start() < what.start() and not re.match(r'(?:에|에게|와|과|발)(?=\s)', text[hit.end():]) \
        and not re.search(r'코스피|코스닥|증시', text[:what.start()])


# An event line has to say what was made, bought or won, and how far a deal got. Both come from the titles themselves.
_MONEY = re.compile(r'(?:약\s?)?\d[\d,.]*\s?(?:조|억|兆|億|만)[\d,.조억만\s]*(?:여\s?)?(?:원|달러|유로)?(?:에|을|를|으로)?|(?:US)?\$\s?\d[\d,.]*(?:\s?(?:million|billion|trillion|mln|bln|mn|bn|[MB])\b)?|\d[\d,.]*\s?(?:million|billion|trillion|mln|bln|mn|bn)\b(?:\s?(?:달러|유로|USD|EUR))?', re.I)
_NOT_OBJECT = re.compile(r'^(?:세계|국내|업계|역대|사상|창사|이래|이후|최초|최대|최고|첫|조기|초대형|대형|대규모|규모|상당|본격|본격화|추진|검토|공식화|논의|협상|협의|임박|완료|마무리|시작|돌입|'
                         r'개시|성공|체결|계약|결정|의결|발표|확정|공시|단독|신규|추가|연속|동시|차세대|신제품|제품|기업|업체|회사|사업|그룹|본사|현지|글로벌|시장|공략|확대|강화|개발|생산|양산|출하|인수|인수전|합병|'
                         r'합병설|인수설|수주|공급|기술|기술수출|기술이전|압수수색|과징금|부과|경찰|검찰|공정위|중수청|블룸버그|로이터|머스크|일론|이르면|빠르면|내달|다음|연내|연말|올해|내년|이번|이틀|오늘|미국|美|미|미서|미국서|중국|'
                         r'中|일본|日|한국|韓|의혹|혐의|관련|공장|신공장|라인|생산라인|설비|시설|단지|캠퍼스|특별위|특별위원회|양사|지분|전량|잭팟|잭폿|빅딜|메가|딜|세기|million|billion|trillion|USD|EUR|달러|유로|엔|위안|AI|및|등|위해|통해|에서|으로|직원|주주|주가|강세|특징주)$')
_COUNTRY = re.compile(r'^(?:미국|멕시코|캐나다|브라질|칠레|페루|아르헨티나|콜롬비아|파나마|필리핀|싱가포르|인도네시아|인도|베트남|태국|말레이시아|캄보디아|라오스|미얀마|방글라데시|파키스탄|대만|홍콩|몽골|호주|뉴질랜드|유럽|영국|'
                      r'프랑스|독일|이탈리아|스페인|포르투갈|네덜란드|벨기에|스위스|오스트리아|스웨덴|노르웨이|덴마크|핀란드|폴란드|체코|헝가리|루마니아|불가리아|그리스|우크라이나|튀르키예|터키|러시아|카자흐스탄|우즈베키스탄|'
                      r'투르크메니스탄|사우디|사우디아라비아|UAE|아랍에미리트|카타르|쿠웨이트|오만|바레인|이라크|이란|이스라엘|요르단|이집트|리비아|알제리|모로코|나이지리아|앙골라|가나|케냐|탄자니아|모잠비크|에티오피아|남아공|'
                      r'중동|동남아|아시아|아프리카|남미|북미|중남미|해외|텍사스|루이지애나|조지아|테네시|애리조나|오하이오|인디애나|미시간|켄터키|앨라배마|캘리포니아|플로리다|뉴욕|알래스카|온타리오|퀘벡|'
                      r'美|中|日)$')
# "멕시코서" is where, not what. A few things end in the same letter.
_PLACE = re.compile(r'^(?!.*(?:센서|프로세서|보고서|계약서|각서|증서|문서|부서|도서)$)([가-힣]{2,}|UAE|美|中|日)서$')
_CRIME = re.compile(r'배임|횡령|기술\s?유출|담합|뇌물|탈세|분식회계|주가조작|시세조종|부당거래|내부거래|입찰비리|중대재해|사망\s?사고')
_STATES = {
    '인수': (('무산', r'무산|결렬|철회|불발|취소|좌초'), ('추진', r'추진|협상|협의|논의|임박|검토|막바지|단계|앞두|앞둔|나선|나서|타진|저울질|인수전|인수설|할\s?듯'), ('완료', r'완료|마무리|품었|품에')),
    '합병': (('결렬', r'결렬|무산|불발|철회|취소|좌초'), ('추진', r'추진|협상|협의|임박|검토|논의|막바지|단계|앞두|앞둔|나선|발표|가속|본격화'), ('완료', r'완료|마무리')),
    '분할': (('철회', r'철회|무산|취소'), ('연기', r'연기|미뤄|밀렸|밀려|늦춰|한\s?달\s?뒤'), ('추진', r'추진|검토|논의')),
}


def _state(kind, hits):
    """How far a deal got, when most newsrooms say the same. One newsroom is one vote, its most careful title."""
    order, said = [state for state, _ in _STATES[kind]] + [''], defaultdict(set)
    for row, text in hits:
        said[outlet(row['host'])].add(next((state for state, pattern in _STATES[kind] if re.search(pattern, text)), ''))
    votes = [min(states, key=order.index) for states in said.values()]
    state, count = Counter(votes).most_common(1)[0]
    if state and count * 2 > len(votes):
        return state
    return '추진' if kind in ('합병', '인수') or '추진' in votes else ''   # never sound settled when it may not be


def _object(hits, event):
    """(phrase, the hits that name it) for what an event is about, when three newsrooms name the same thing, or None."""
    whole = {}   # row number: its words before the event, cleaned
    places = set()   # words a title used as a place: "멕시코서", "텍사스에서"
    found = defaultdict(dict)   # phrase without spaces: {row number: the phrase as written}
    for number, (_, text) in enumerate(hits):
        body = text[:event.search(text).start()] + ' '
        for _, _, pattern in COMPANIES:   # with whoever stands beside it: "GS건설·포스코이앤씨" won it together
            body = re.sub(r'(?:[^\s,…⋯|]+[·ㆍ])?[A-Z]*(?:' + pattern.pattern + r')(?:[·ㆍ][^\s,…⋯|]+)?', ' | ', body)
        body = re.sub(r'\s규모(?:의)?(?=\s)|[美中日韓](?=[가-힣A-Za-z]{2})', ' ', body)
        body = re.sub(r'\d+\s?(?:척|건|가구|기|대|곳|%|단|세대|분기|월|일|년|차)(?:만에?|간)?(?=\s|$)', ' | ', _MONEY.sub(' ', body))
        for part in re.split(r'[^A-Za-z0-9가-힣美中日\s\-&+]', body):
            places.update(word[:-2] if word.endswith('에서') else word[:-1] for word in part.split() if _PLACE.match(word))
            words = [_PLACE.sub(r'\1', re.sub(r'(?<=..)(?:에서|으로|에게|에|을|를|은|는|의)$', '', word)) for word in part.split()]
            whole[number] = whole.get(number, '') + '|' + ''.join(words)
            for start in range(len(words)):
                for size in (1, 2, 3):
                    phrase = words[start:start + size]
                    if len(phrase) == size and not _NOT_OBJECT.match(phrase[0]) and not _NOT_OBJECT.match(phrase[-1]) and not NOISE.search(' '.join(phrase)) \
                            and 2 <= len(' '.join(phrase)) <= 18 and not any(len(word) < 2 for word in phrase):
                        found[''.join(phrase)][number] = ' '.join(phrase)


    def naming(key):   # "가스복합화력발전소" also names a "발전소"
        return [number for number, body in whole.items() if key in body]

    def newsrooms(key):
        return len({outlet(hits[number][0]['host']) for number in naming(key)})

    def where(key):   # nothing but places, or a place at the end: "텍사스", "미국 텍사스"
        return any(word in places or _COUNTRY.match(word) for phrase in found[key].values() for word in phrase.split()[-1:])

    named = [key for key in found if newsrooms(key) >= MIN_OUTLETS and key != 'LNG' and not where(key)]   # a cargo is not a ship, and a country is not what was won
    if not named:
        return None
    core = max(named, key=lambda key: (newsrooms(key), len(key), key))
    # Two newsrooms are enough to say more about the thing that three already name.
    longer = [key for key in found if core in key and not where(key) and newsrooms(key) >= 2 and newsrooms(key) * 2 >= newsrooms(core)]
    best = max(longer, key=lambda key: (len(key), newsrooms(key), key))
    return Counter(found[best].values()).most_common(1)[0][0], [hits[number] for number in naming(core)]


def _won(hits):
    """The amount at least two newsrooms give, never one end of a range ("55조~75조")."""
    found = defaultdict(set)
    for row, text in hits:
        text = re.sub(r'(?:이틀|사흘|누적|연간|이달|올해|합계|총)[^…⋯,\d]{0,6}[\d.,]+\s?(?:조|억)', ' ', text)   # a running total is not this deal
        text = re.sub(r'(?:매출액?|영업익|영업이익|순이익|순익|시총|시가총액|자산)[^…⋯,\d]{0,6}\d[\d,.]*\s?(?:조|억)(?:\s?\d[\d,.]*억)?', ' ', text)   # nor is the company's own size
        for amount in re.findall(r'(?<![~∼～\d])(?<![~∼～]\s)(?<!\d[.,])(?:\d[\d,.]*조\s?)?\d[\d,.]*(?:조|억)(?!\s?\d|\s?(?:원\s?)?[~∼～]|\s?여?\s?(?:달러|불|유로|엔|위안|파운드|루피|주(?![가-힣])|弗|美))', text):
            found[amount].add(outlet(row['host']))
    most = max(map(len, found.values()), default=0)
    best = [amount for amount, who in found.items() if len(who) == most]
    return f'{best[0]}원' if most >= 2 and len(best) == 1 else ''   # two amounts with equal support are no agreement


def _fine(text):
    """The words of a title around its fine and the amount beside it: another figure in the title is not the fine."""
    amount = r'\d[\d,.]*\s?(?:조|억)(?:\s?\d[\d,.]*억)?'
    after = re.search(r'과징금[^\d…⋯,]{0,10}' + amount + r'.{0,8}', text)
    before = re.search(r'(?:매출액?|영업익|영업이익|순이익|순익|시총|시가총액|자산)?[^\d…⋯,]{0,6}' + amount + r'[^\d…⋯,]{0,8}과징금', text)
    return (after or before or [''])[0]


def _event_line(label, event, hits, against=()):
    """(wording, the hits behind it) for an event, or None when the titles do not agree on what it is about.
    against: titles that say the same deal fell through or was denied. They are no support for the line, but they vote on its state."""
    texts = [text for _, text in hits]
    if label == '회사 분할':
        kind = next((f'{kind}분할' for kind in ('인적', '물적') if sum(kind in text for text in texts) * 2 > len(texts)), None)
        if not kind:
            return None
        state = _state('분할', hits)
        return f'{kind} {state}'.strip(), hits
    if label == '자사주 매입·소각':
        return f'{_won(hits)} {label}'.strip(), hits
    if label not in ('양산·출하 시작', '인수 추진', '합병', '수주', '공급 계약', '기술수출', '압수수색', '과징금'):
        return label, hits   # these words already say what happened
    money = _won(hits)
    if label == '합병':
        mates = {name: {outlet(row['host']) for row, text in hits if pattern.search(text)} for name, pattern in (*PARTNERS, ('스페이스X', re.compile('스페이스X')))}
        mate = max(mates, key=lambda name: len(mates[name]))
        mate = mate if len(mates[mate]) * 2 > len({outlet(row['host']) for row, _ in hits}) else None   # most newsrooms, not most titles
        state = _state('합병', [*hits, *(pair for pair in against if mate and mate in pair[1])])
        return (f'{_with(mate)} 합병 {state}'.strip(), hits) if mate else None
    if label == '압수수색':
        crimes = Counter(word for text in texts for word in {re.sub(r'\s', '', m) for m in _CRIME.findall(text)})
        crime = crimes.most_common(1)[0][0] if crimes else ''
        named = [(row, text) for row, text in hits if crime and crime in text.replace(' ', '')]
        former = [m[1] for _, text in named for m in [re.search(r'전\s(사장|대표|회장|임원)', text)] if m]   # not the company's own doing
        who = f'전 {former[0]} ' if len(former) * 2 > len(named) else ''
        return (f'{who}{crime} 의혹 압수수색', named) if len({outlet(row['host']) for row, _ in named}) >= MIN_OUTLETS else None
    if label == '과징금':
        money = _won([(row, _fine(text)) for row, text in hits])
        return (f'과징금 {money}', hits) if money else None
    thing = _object(hits, event)
    if not thing:
        return (f'{money} {label}', hits) if money and label in ('수주', '공급 계약') else None
    phrase, hits = thing
    if label == '인수 추진':
        state = _state('인수', [*hits, *(pair for pair in against if phrase.split()[-1] in pair[1])])
        return f'{phrase} 인수 {state}'.strip(), hits
    if label in ('수주', '공급 계약'):
        phrase = _with(phrase) if label == '공급 계약' and any(text.startswith(phrase + ',') for _, text in hits) else phrase
        return ' '.join(filter(None, (phrase, _won(hits), label))), hits
    if label == '양산·출하 시작':   # the first shipment is not mass production: say what most newsrooms say
        everyone = {outlet(row['host']) for row, _ in hits}
        making, sending = ({outlet(row['host']) for row, text in hits if word in text} for word in ('양산', '출하'))
        label = '양산 시작' if len(making) * 2 > len(everyone) else '첫 출하' if len(sending) * 2 > len(everyone) else label
    return f'{phrase} {label}', hits


def _with(name):
    last = name[-1]
    closed = '가' <= last <= '힣' and (ord(last) - 0xAC00) % 28 or last in 'LMN'
    return name + ('과' if closed else '와')


def korean_moves(rows):
    """Names of the Korean companies whose share price a title talks about."""
    texts = [(row, tidy(row['title'])) for row in rows if row['url'].startswith('https://')]
    return [name for name, market, pattern in COMPANIES if market == 'KR'
            and any(pattern.search(text) and _move(row, text, pattern) for row, text in texts)]


def _official(moves, days):
    """(percent, the reports that fit it) for the session the newest report is about, or None. Titles say what moved a
    stock; how far and which way comes from the official prices, because a title's number is only that hour's."""
    dated = [(price.session_of(move[0]['seen'], days), move) for move in moves]
    session = max(dated, key=lambda pair: pair[1][0]['seen'], default=(None, None))[0]   # None: today's quote is late, and yesterday's must not stand in
    percent = days.get(session)
    if percent is None or abs(percent) < SMALL_PCT:
        return None
    sign = 1 if percent > 0 else -1
    told = [move for day, move in dated if day == session]
    agree = [move for move in told if move[2][0] == sign]
    return (percent, agree) if len(agree) * 2 > len(told) else None


def stocks_today(rows, limit=2 * MAX_STOCKS, official=None):
    """Large companies in the news with a headline of our own. A price move needs one newsroom that says so in the title,
    and for a Korean company the official price as well ({name: {day: percent}}); an event needs three."""
    official = official or {}
    rows = [(row, tidy(row['title'])) for row in rows if row['url'].startswith('https://')]
    out = []

    def entry(name, market, headline, tone, found):
        links, used = [], set()
        for row in sorted(found, key=lambda row: row['seen'], reverse=True):
            who = outlet(row['host'])
            if who not in used:
                used.add(who)
                links.append({'outlet': OUTLETS[who], 'url': row['url'].replace(':443/', '/')})
        return {'name': name, 'market': market, 'headline': headline, 'tone': tone, 'outlets': len(used), 'links': links[:3]}

    for name, market, pattern in COMPANIES:
        found = [(row, text) for row, text in rows if pattern.search(text)]
        moves = [(row, text, move) for row, text in found for move in [_move(row, text, pattern)] if move]
        if market == 'KR':
            known = _official(moves, official.get(name) or {})
            if known:
                percent, moves = known
                sign = 1 if percent > 0 else -1
                whys = Counter(why for _, text, _ in moves for why in [_why(text, sign)] if why)
                if whys or abs(percent) >= ALONE_PCT:
                    headline = f"{name} {abs(percent):.1f}% {'상승' if sign > 0 else '하락'}" + (f', {whys.most_common(1)[0][0]}' if whys else '')
                    out.append(((bool(whys), len({outlet(row['host']) for row, _, _ in moves})), entry(name, market, headline, sign, [row for row, _, _ in moves])))
                    continue
            moves = []
        signs = {move[0] for _, _, move in moves}
        if len(signs) == 1:   # newsrooms that disagree on the direction say nothing
            sign = signs.pop()
            whys = Counter(why for _, text, _ in moves for why in [_why(text, sign)] if why)
            sizes = sorted(move[1] for _, _, move in moves if move[1])
            verb = '상승' if sign > 0 else '하락'
            size = f'{sizes[len(sizes) // 2]}%대 ' if sizes else ''
            if sizes and sizes[-1] - sizes[0] > 1:
                size = ''   # different hours of the day: no number rather than a wrong one
            if whys or size:
                headline = f'{name} {size}{verb}' + (f', {whys.most_common(1)[0][0]}' if whys else '')
                out.append(((bool(whys), len({outlet(row["host"]) for row, _, _ in moves})), entry(name, market, headline, sign, [row for row, _, _ in moves])))
                continue
        best = None
        for label, tone, event in EVENTS:
            hits = [(row, text) for row, text in found if _event(text, pattern, event, label)]
            count = len({outlet(row['host']) for row, _ in hits})
            if count >= MIN_OUTLETS and (best is None or count > best[0]):
                best = count, label, tone, hits
        if best:
            count, label, tone, hits = best
            if label == '협력':
                sides = [_partners_part(text) for _, text in hits]
                mates = Counter(other for side in sides for other, _, p in COMPANIES if other != name and p.search(side))
                mates.update(other for side in sides for other, p in PARTNERS if p.search(side))
                mate = next((other for other, n in mates.most_common(1) if n * 2 > len(hits)), None)
                if not mate:
                    continue   # "cooperation" with nobody named says nothing
                label = f'{_with(mate)} 협력'
            else:
                event = next(pattern for known, _, pattern in EVENTS if known == label)
                against = [pair for pair in found if pair not in hits and event.search(pair[1]) and re.search(r'무산|불발|결렬|철회|취소|좌초|부인|사실\s?없', pair[1])]
                line = _event_line(label, event, hits, against)
                if not line:
                    continue   # "양산 시작" of nobody knows what says nothing
                label, hits = line
                count = len({outlet(row['host']) for row, _ in hits})
            if len(name) + len(label) + 2 > 48:
                continue   # check() would refuse the whole file
            out.append(((False, count), entry(name, market, f'{name}, {label}', tone, [row for row, _ in hits])))
    picked, used = [], []
    for _, item in sorted(out, key=lambda pair: (-pair[0][0], -pair[0][1], pair[1]['name'])):
        tail = item['headline'].split(', ', 1)[-1]
        same = tail.endswith(' 협력') and any(item['links'] == other['links'] for other in picked)   # both sides of one deal
        if used.count(tail) < 2 and not same:   # one reason must not fill the list
            used.append(tail)
            picked.append(item)
    return picked[:limit]


# Public file -------------------------------------------------------------------------------------------------------

QUIET_PCT = 0.5
STOCK_HOURS = 14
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
        value, pct, move = signal.get('value'), signal.get('changePct'), signal.get('change')
        if signal.get('status') != 'ok' or not all(isinstance(n, (int, float)) and not isinstance(n, bool) for n in (value, pct)):
            continue
        text = {'pct': _signed(pct), 'won': f'{value:,.0f}원 ({_signed(pct)})', 'rate': f'{value:.2f}%' + (f' ({_signed(move)}p)' if isinstance(move, (int, float)) else '')}[style]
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


# Which industry moved with the KOSPI. It is not a reason, so it never becomes a cause; it only fills the sentence that would
# otherwise say that nothing was found (2026-12-29: three newsrooms named chip stocks and the app said nothing).
SECTORS = (('반도체주', '반도체'), ('자동차주', '자동차'), ('2차전지주', '(?:2차\\s?전지|이차전지|배터리)'), ('바이오주', '(?:제약\\s?·?\\s?)?바이오'),
           ('방산주', '방산'), ('조선주', '조선'), ('금융주', '(?:금융|은행|증권)'), ('원전주', '원전'))
_SECTOR_LIST = r'(?:주|株)?(?:\s?[·,]\s?[가-힣A-Z0-9]{2,6}){0,2}(?:주|株)(?:들|도|가|이|는)?\s?(?:일제히\s?|동반\s?|나란히\s?)?'
_ABROAD = re.compile(r'(?<![가-힣])(?:美|미국|미\s|뉴욕|中|중국|日|일본|대만|유럽|EU|글로벌|해외)\s?,?\s?[가-힣A-Z0-9]+(?:주|株)?(?:\s?[·,]\s?[가-힣A-Z0-9]+(?:주|株)?)*')   # a whole foreign list, "美 반도체·자동차주"
# The KOSPI is the subject: "코스피 1% 상승", "코스피, 5200선 붕괴", or a remark handed to it, "공습에도 반등…코스피,".
_INDEX_MOVE = {side: re.compile(rf'(?:{INDEX["KR"].pattern})(?:\s?·\s?코스닥)?\s?,?(?:(?!코스닥)[^…⋯,]){{0,16}}?(?:{words})|^(?:[^…⋯,]*에도\s?)?(?:{words})\s?[…⋯]\s?(?:{INDEX["KR"].pattern}),')
               for side, words in ((1, UP), (-1, DOWN))}
_OTHER_DAY = re.compile(r'전일|전날|어제|그제|지난\s?(?:주|달|해|\d|월|화|수|목|금)|작년|올해|올\s?들어|주간|월간|연간|이번\s?주|한\s?주|\d+\s?(?:일|주|달|개월|년)\s?전')   # not this session
# Only a plain statement counts: it opens its clause (so "유럽 자동차주" does not) and nothing but a particle, a mark or the
# index follows the move (so "약세 해소" and "강세 예상" do not). Any looser mention of the opposite still silences it.
_OPENS = r'(?:^|(?<=[…⋯"\'“”‘’\]])|(?<=코스피,)|(?<=코스닥,))\s*'
_ENDS = r'(?=\s*(?:$|에(?!도)|속|[…⋯,·"\'“”‘’\[(]|코스피))'
_UNSURE = re.compile(r'[?？]|이어질|주목|기대|전망|예상|예측|가능성|관측|우려')
_SECTOR_MOVE = {1: r'(?:강세|급등|상승|반등|랠리|질주|↑)', -1: r'(?:약세|급락|하락|폭락|추락|↓)'}
SECTORS = tuple((name, {side: re.compile(_OPENS + pattern + _SECTOR_LIST + move + _ENDS) for side, move in _SECTOR_MOVE.items()},
                 {side: re.compile(pattern + r'[^…⋯,]{0,12}?' + move) for side, move in _SECTOR_MOVE.items()}) for name, pattern in SECTORS)


def led(rows, sign, minimum=MIN_OUTLETS):
    """(industry, outlets) when enough KOSPI reports of this direction say one industry moved the same way, else None.

    One report that says the opposite of the same industry is enough to stay silent: the day turned, or a title was misread.
    """
    same, against = defaultdict(set), set()
    for row in rows:
        text = tidy(row['title'])
        if re.search(NOT_NOW, row['title']) or _OTHER_DAY.search(text) or _UNSURE.search(text) or not INDEX['KR'].search(text):
            continue
        # Only the clauses about this market say where the index went, and a title that also has it moving the other way is unclear.
        text = '…'.join(part for part in re.split('[…⋯]', text) if not re.search(US, part))
        whole = _ABROAD.sub('외국', text)
        against |= {name for name, _, mention in SECTORS if mention[-sign].search(whole)}   # "반도체주 약세에도" is still a report of the opposite
        if _INDEX_MOVE[-sign].search(text) or re.search('보합|혼조|횡보|제자리', text):
            continue
        body = _ABROAD.sub('외국', argument(text))
        for name, move, _ in SECTORS:
            if move[sign].search(body) and _INDEX_MOVE[sign].search(move[sign].sub(' ', text)):   # the index's own move, without the industry's
                same[name].add(outlet(row['host']))
    found = sorted(((len(who), name) for name, who in same.items() if name not in against and len(who) >= minimum), key=lambda x: (-x[0], x[1]))
    return (found[0][1], found[0][0]) if found else None


def led_text(name, outlets, sign):
    return f"뚜렷한 이유는 아직 모이지 않았어요. 언론사 {outlets}곳은 {name} {'강세' if sign > 0 else '약세'}를 함께 전했어요."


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


def session_of(market, snapshot, now):
    """The local date of the market's last session, from its index quote. None when the quote cannot say."""
    key, _, clock, _, _ = MARKETS[market]
    signal = (snapshot.get('signals') or {}).get(key) or {}
    as_of, pct = _parse(signal.get('dataAsOf')), signal.get('changePct')
    # After a long weekend the last close is marked stale; it is still the last session (the US card vanished on 2026-12-28).
    kept = signal.get('status') == 'stale' and session_close_reference(key, signal, now) is not None
    if not (signal.get('status') == 'ok' or kept) or as_of is None or isinstance(pct, bool) or not isinstance(pct, (int, float)) or now - as_of > timedelta(days=5):
        return None
    return (as_of + clock).date()   # an after-hours New York quote is past midnight in UTC


def market_block(market, snapshot, now, cache, fetch=_fetch):
    key, name, _, offset, length = MARKETS[market]
    session = session_of(market, snapshot, now)
    if session is None:
        return None
    pct = snapshot['signals'][key]['changePct']
    start = datetime(session.year, session.month, session.day, tzinfo=UTC) + offset
    end = min(now, start + length)
    if end <= start:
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
    industry = led(rows, sign) if market == 'KR' and kind is None and abs(pct) >= QUIET_PCT else None
    if industry:
        text = led_text(*industry, sign)
    return {'market': market, 'index': name, 'session': session.isoformat(), 'changePct': round(float(pct), 2),
            'kind': kind, 'summary': text, 'causes': causes, 'facts': facts(market, snapshot['signals']), 'reports': reports, 'outlets': outlets,
            'checkedThrough': end.isoformat().replace('+00:00', 'Z')}


def us_stocks(session, now, cache, fetch):
    """The last US session's stocks from English titles. None when too many files are missing."""
    if not session:
        return None
    day = datetime(session.year, session.month, session.day, tzinfo=ZoneInfo('America/New_York'))
    start, close = day.replace(hour=9, minute=30).astimezone(UTC), day.replace(hour=16).astimezone(UTC)
    if now <= start:
        return None
    rows, files = collect(start, min(now, start + timedelta(hours=19)), Path(cache) / 'en', fetch, keep=us.outlet_en)
    return None if files['missing'] * 4 > files['files'] else us.us_stocks(rows, close.isoformat())


def build(snapshot, now, cache, fetch=_fetch, fetch_english=_fetch_english, prices=None, quotes=None):
    blocks = [market_block(market, snapshot, now, cache, fetch) for market in MARKETS]
    shown = [block for block in blocks if block]
    rows, files = collect(now - timedelta(hours=STOCK_HOURS), now, cache, fetch)
    korean = [] if files['missing'] * 4 > files['files'] else stocks_today(rows, 2 * len(COMPANIES), (prices or price.official_moves)(korean_moves(rows)))
    try:
        abroad = us_stocks(session_of('US', snapshot, now), now, cache, fetch_english)   # the English files do not need the Korean ones
    except Exception as error:   # an extra list must never stop the reasons and the Korean stocks
        print(f'us stocks: {type(error).__name__}', file=sys.stderr)
        abroad = None
    if abroad is None:   # Korean titles stand in only when the English ones could not be read, not when those disagreed
        abroad = [item for item in korean if item['market'] == 'US']
    stocks = abroad[:MAX_STOCKS] + [item for item in korean if item['market'] == 'KR'][:MAX_STOCKS]
    try:   # after the collecting above, the cache holds the last four days
        event = big.big_block(cache, snapshot, now, outlet, OUTLETS, quotes or price.fetch_json)
        big.check(event, _check_links)
    except Exception as error:   # an extra card must never stop the rest
        print(f'big news: {type(error).__name__}', file=sys.stderr)
        event = None
    result = {'schema': SCHEMA, 'generatedAt': now.astimezone(UTC).isoformat().replace('+00:00', 'Z'),
              'source': {'name': 'The GDELT Project', 'url': 'https://www.gdeltproject.org/'},
              'markets': shown, 'stocks': stocks, 'next': upcoming(snapshot, now), 'big': event}
    check(result)
    return result


def _check_links(links):
    for link in links:
        host = urllib.parse.urlsplit(link['url'])
        english = link.get('lang') == 'en'   # the app marks these as English articles
        known = us.OUTLETS_EN.get(us.outlet_en(host.hostname or '')) if english else OUTLETS.get(outlet(host.hostname or ''))
        if set(link) - {'lang'} != {'outlet', 'url'} or ('lang' in link) != english or host.scheme != 'https' or host.username or host.password \
                or known != link['outlet']:
            raise ValueError('market news link')


def check(result):
    """Refuse to publish anything outside the agreed shape: no headline, no body, https links to known outlets only."""
    if set(result) != {'schema', 'generatedAt', 'source', 'markets', 'stocks', 'next', 'big'} or result['schema'] != SCHEMA or not result['markets']:
        raise ValueError('market news shape')
    if len({block['market'] for block in result['markets']}) != len(result['markets']):
        raise ValueError('market news twice')
    for block in result['markets']:
        if set(block) != {'market', 'index', 'session', 'changePct', 'kind', 'summary', 'causes', 'facts', 'reports', 'outlets',
                          'checkedThrough'} or block['market'] not in MARKETS or block['kind'] not in ('reason', 'flow', None):
            raise ValueError('market news block')
        words = {summary(block['kind'], block['causes'], sign, pct, block['market'], early) for sign in (1, -1) for pct in (0, 9) for early in (True, False)}
        if block['market'] == 'KR' and block['kind'] is None and abs(block['changePct']) >= QUIET_PCT:
            words |= {led_text(name, count, 1 if block['changePct'] > 0 else -1) for name, _, _ in SECTORS for count in range(MIN_OUTLETS, len(OUTLETS) + 1)}
        if block['summary'] not in words or any(set(fact) != {'label', 'text'} or fact['label'] not in {name for _, name, _ in FACTS[block['market']]}
                                                or not re.fullmatch(r'[-+−\d.,%원p() ]{1,40}', fact['text']) for fact in block['facts']):
            raise ValueError('market news words')
        if bool(block['causes']) != bool(block['kind']) or len(block['causes']) > 2:
            raise ValueError('market news causes')
        for item in block['causes']:
            if set(item) != {'label', 'outlets', 'links'} or not 2 <= len(item['label']) <= 26 \
                    or item['outlets'] < MIN_OUTLETS or not 1 <= len(item['links']) <= 3:
                raise ValueError('market news cause')
            _check_links(item['links'])
    big.check(result['big'], _check_links)
    markets = {name: market for name, market, _ in COMPANIES} | {name: 'US' for name, _ in us.US_COMPANIES}
    if any(sum(item['market'] == side for item in result['stocks']) > MAX_STOCKS for side in ('KR', 'US')) or len({item['name'] for item in result['stocks']}) != len(result['stocks']):
        raise ValueError('market news stocks')
    for item in result['stocks']:
        if set(item) - {'note'} != {'name', 'market', 'headline', 'tone', 'outlets', 'links'} or not 1 <= len(item.get('note', '-')) <= 60 or markets.get(item['name']) != item['market'] \
                or not item['headline'].startswith(item['name']) or not len(item['name']) < len(item['headline']) <= 48 \
                or type(item['tone']) is not int or item['tone'] not in (-1, 0, 1) or not 1 <= len(item['links']) <= 3 or item['outlets'] < len(item['links']):
            raise ValueError('market news stock')
        _check_links(item['links'])
        english = [link.get('lang') == 'en' for link in item['links']]
        if any(english) != all(english) or ('note' in item) != any(english) or (any(english) and not us.ours(item)) \
                or re.search(r' (상승|하락)(?:,|$)', item['headline']) and item['tone'] != (1 if re.search(r' 상승(?:,|$)', item['headline']) else -1):
            raise ValueError('market news stock words')
        if item['market'] == 'KR' and re.search(r' (상승|하락)(?:,|$)', item['headline']) \
                and not re.match(re.escape(item['name']) + r' \d{1,2}\.\d% (?:상승|하락)(?:, |$)', item['headline']):
            raise ValueError('market news stock price')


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
    print('big', result['big'] and (result['big']['title'], result['big']['outlets']))


if __name__ == '__main__':
    main()
