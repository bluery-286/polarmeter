"""US stocks in the news, read from English-language titles in the GDELT open news index.

Same rule as the Korean list in market_news.py: a newsroom's headline is never copied or translated. Only facts the titles
state (which company, up or down, how far, and a reason from a fixed list) go into a Korean sentence of our own.
Large companies only, and only when at least two newsrooms report the same direction. When they disagree, nothing is said.
"""
from __future__ import annotations

import re
from collections import Counter

# Newsrooms and market desks. Syndicators (aol, yahoo's copies) are left out so one story does not count twice.
OUTLETS_EN = {
    'cnbc.com': 'CNBC', 'investors.com': 'IBD', 'seekingalpha.com': '시킹알파', 'fool.com': '모틀리풀', 'morningstar.com': '모닝스타',
    'rttnews.com': 'RTT뉴스', '247wallst.com': '24/7월스트리트', 'investinglive.com': '인베스팅라이브', 'marketwatch.com': '마켓워치',
    'reuters.com': '로이터', 'bloomberg.com': '블룸버그', 'apnews.com': 'AP', 'wsj.com': '월스트리트저널', 'barrons.com': '배런스',
    'fortune.com': '포천', 'nypost.com': '뉴욕포스트', 'businessinsider.com': '비즈니스인사이더', 'businesstimes.com.sg': '비즈니스타임스',
    'nbcnews.com': 'NBC', 'cbsnews.com': 'CBS', 'latimes.com': 'LA타임스', 'cnn.com': 'CNN', 'nytimes.com': '뉴욕타임스',
}
# (public name, pattern). The name must stand right before the move word, so "Nvidia rival" never counts.
US_COMPANIES = tuple((name, re.compile(r'(?<![\w-])(?:' + pattern + r')(?![\w-])')) for name, pattern in (
    ('엔비디아', 'Nvidia|NVIDIA'), ('테슬라', 'Tesla'), ('애플', 'Apple'), ('마이크로소프트', 'Microsoft'), ('구글(알파벳)', 'Google Parent Alphabet|Alphabet|Google'),
    ('아마존', 'Amazon'), ('메타', 'Meta'), ('마이크론', 'Micron'), ('브로드컴', 'Broadcom'), ('AMD', 'AMD|Advanced Micro Devices'), ('인텔', 'Intel'),
    ('오라클', 'Oracle'), ('팔란티어', 'Palantir'), ('TSMC', 'TSMC|Taiwan Semiconductor'), ('넷플릭스', 'Netflix'), ('나이키', 'Nike'), ('쿠팡', 'Coupang'),
    ('앤트로픽', 'Anthropic'), ('스페이스X', 'SpaceX'), ('코어위브', 'CoreWeave'), ('델', 'Dell'), ('세일즈포스', 'Salesforce'), ('어도비', 'Adobe'),
    ('월마트', 'Walmart'), ('코스트코', 'Costco'), ('JP모건', r'JPMorgan(?: Chase)?'), ('보잉', 'Boeing'), ('일라이 릴리', r'Eli Lilly|Lilly'),
    ('디즈니', 'Disney'), ('우버', 'Uber'), ('쇼피파이', 'Shopify'), ('크라우드스트라이크', 'CrowdStrike'), ('마벨', 'Marvell'), ('퀄컴', 'Qualcomm'),
    ('비스트라', 'Vistra'), ('샌디스크', r'San[Dd]isk'), ('화이자', 'Pfizer'), ('페덱스', 'FedEx'), ('스타벅스', 'Starbucks'), ('코인베이스', 'Coinbase'),
))
_UP = (r'rises?|rose|gains?|gained|rall(?:y|ies|ied)|jump(?:s|ed)?|surges?|surged|soars?|soared|climbs?|climbed|pops?|popped|advances?|advanced|'
       r'higher|up|leaps?|leapt|spikes?|spiked|rebounds?|rebounded')
_DOWN = (r'falls?|fell|drops?|dropped|slides?|slid|sinks?|sank|plunges?|plunged|tumbles?|tumbled|slumps?|slumped|lower|down|skids?|dives?|dove|'
         r'loses?|lost|crash(?:es|ed)?|sells? off|sold off|dips?|dipped|retreats?|retreated')
_BETWEEN = r"(?:'s|’s)?(?:\s\([A-Z:. ]+\))?(?:\sparent)?(?P<stock>\s(?:stock|stocks|shares?))?(?:\s(?:is|are|was|were|just|also|extends its|extends|keeps going|still going|closes|closed|ends|ended|trading|further))*\s"
_MOVE = re.compile(_BETWEEN + r'(?:(?P<up>' + _UP + r')|(?P<down>' + _DOWN + r'))(?![\w-])(?P<rest>.*)', re.I)
# Not today's share price: opinion, long spans, before or after hours, options, funds, questions.
_NOT_NOW = re.compile(r"\?|predict|\bcould\b|\bshould\b|\bmay\b|\bwould\b|\bif\b|history|pre-?market|after[- ]hours|futures|overnight|ahead of the open|"
                      r"this (?:week|month|year|quarter)|in (?:a|one|\d+|two|three|six) (?:weeks?|months?|years?|decade)|over \w+ (?:weeks?|months?|years?)|since|"
                      r"\b20[23]\d\b|record high for|ETF|options?\b|price target|analysts? (?:sees?|says?|expects?)|here[’']s|to buy|a buy|\bvs\b|weekly|"
                      r"(?:last|\d+(?:st|nd|rd|th)) (?:week|month|year|quarter)|\b(?:January|February|March|April|June|July|August|September|October|November|December)\b|"
                      r"revenue|sales|profit|deals? up|prices?\b|% off|delivery|earbuds|poised|set to|open(?:s|ed)?\b|losing streak", re.I)
# Another session or another span, wherever it stands in the title.
_NOT_SESSION = re.compile(r"\?|pre-?market|after[- ]hours|post-?market|aftermarket|extended[- ](?:trading|hours)|late trading|earnings late|overnight|(?:early|midday|morning) trad\w*|intraday|at (?:the )?open\b|\bdays\b|market[- ]cap|\b(?:first|second|third|fourth|\w+th) place|"
                          r"after the (?:bell|close)|futures|\bYTD\b|year[- ]to[- ]date|History|(?<!-)\b(?:weeks?|weekly|months?|monthly|years?)\b|"
                          r"\b(?:from|off|below) (?:\S+ ){0,3}(?:highs?|peak|record)\b", re.I)
_LINK = r'as|after|on|amid|following|because|due to|and its'
_SPLIT = re.compile(r'\b(?:' + _LINK + r'|despite|while|but|ahead of|even)\b', re.I)
# The move word must end the thought: "Nvidia falls 8%", "Nvidia stock falls as ..."; not "Apple drops support", "stock loses steam".
_BARE = re.compile(r"^(?:\s(?:just|again|anew|today|sharply|further|modestly|slightly|anyway|(?:on )?(?:Mon|Tues|Wednes|Thurs|Fri)day))*\s?(?:$|[,;:.(|–—-]|"
                   r"(?:more than |nearly |over |about |almost |by |another |as much as )*\d+(?:\.\d+)?(?:%| percent)|(?:" + _LINK + r"|despite|while|but|and|ahead of)\b|to (?:a|an|its|the)\b|to \$)", re.I)
_AMBIGUOUS = re.compile(r'(?:loses?|lost|up|down|advances?|advanced|higher|lower|crash(?:es|ed)?)$', re.I)   # needs "stock" or a percentage
_OVER = re.compile(r'^\W*(?:(?!(?:' + _LINK + r'|despite|even)\b)\w+\s)?(?:fad|stall|end|cool|revers|evaporat|sputter|paus|halt|wip|eras|slow|los(?:es|t|ing)|runs? out|unwind|unravel|then|not)\w*', re.I)
_UP_WORD, _DOWN_WORD = (re.compile(r'\b(?:' + words + r')\b', re.I) for words in (_UP, _DOWN))
_NOT_NOW_HEAD = re.compile(r'\b(?:revenue|sales|profit|earnings|chip prices?|capex|market cap|bookings|backlog)\b', re.I)
_SIZE = re.compile(r'^\s?(?:more than |nearly |over |about |almost |by |another |as much as )?(\d{1,2})(?:\.\d+)?%(?! (?:off|this|in|since|over|from))', re.I)
_PREFIX = re.compile(r'^(?:stock market (?:today|midday|review)[^:]*:|why|watch[^:]*:|midday need to know:|breaking:)\s*', re.I)
# (sign the reason fits, 0 = either; public wording; pattern)
_REASONS = tuple((sign, label, re.compile(pattern, re.I)) for sign, label, pattern in (
    (0, '스페이스X 합병 무산', r'merger[^.;]*(?:fall|fail|end|collaps|called off)|failed merger'),
    (-1, '분기 보고서 제출 지연', r'(?:delay\w*|further)[^.;]*(?:10-Q|filing)|(?:10-Q|filing)[^.;]*delay'),
    (-1, '내부 통제 문제 공개', r'material (?:internal-control )?weakness'),
    (-1, '반도체 밀수 사건', r'smuggl'),
    (-1, '반도체 수출통제 위험', r'export[- ](?:control|curb|restriction|rule)|compliance rules|possible fines'),
    (-1, '오픈AI 매출 우려', r'OpenAI[^.;]*(?:revenue|report|stall|concern|worr)'),
    (1, '자사주 매입 제한 해제', r'buyback freedom|(?:expir|lift|end|eas)\w*[^.;]*buyback (?:restriction|limit)|buyback (?:restriction|limit)\w*[^.;]*(?:expir|lift|end|eas)'),
    (1, '자사주 매입', r'(?:buyback|repurchase)(?! (?:restriction|limit|ban))'),
    (1, '실적 호조', r'(?:strong|solid|better|beat|applaud|raised|robust)[^.;]*(?:results|earnings|guidance|quarter|Q\d)|(?:results|earnings|Q\d)[^.;]*(?:beat|momentum|gains)|Q\d beat'),
    (-1, '실적 실망', r'(?:weak|disappoint\w*|miss\w*|soft)[^.;]*(?:results|earnings|guidance|quarter|outlook|Q\d)|(?:results|earnings|guidance|outlook)[^.;]*(?:miss|disappoint|weak)'),
    (-1, 'AI 투자비 부담', r'(?:AI (?:spending|capex|investment)|capex)[^.;]*(?:worr|concern|question|fear)'),
    (-1, '보호예수 해제 부담', r'(?:IPO|share)?\s?lock-?up[^.;]*(?:expir|end|release)'),
    (0, '나스닥100 편입', r'(?:joins?|added to|to join)[^.;]*Nasdaq[- ]100'),
    (1, '새 AI 모델 호평', r'(?:praise|acclaim)[^.;]*(?:Gemini|Claude|Grok|Muse|AI model)|(?:Gemini|Claude|Grok|Muse|AI model)[^.;]*(?:praise|acclaim)'),
    (1, '유럽 자율주행 승인', r'(?:driving|FSD)[^.;]*\b(?:EU|Europe\w*)[^.;]*approv|\b(?:EU|Europe\w*)[^.;]*approv[^.;]*(?:driving|FSD)'),
    (1, '로보택시 기대', r'robotaxi'),
    (1, '중계권 확보', r'streaming rights'),
    (1, '투자의견 상향', r'(?:HSBC|Goldman|Morgan|Citi|Oppenheimer|Barclays|UBS|Jefferies|Wells Fargo|BofA|Bank of America|Deutsche|Bernstein|KeyBanc|Mizuho|Wedbush|Needham|Evercore|analyst)[^.;]*upgrade|upgrade\w*[^.;]*(?:to (?:buy|outperform|overweight)|(?:HSBC|Goldman|Morgan|Citi|Oppenheimer|Barclays|UBS|Jefferies|Wells Fargo|BofA|Bank of America|Deutsche|Bernstein|KeyBanc|Mizuho|Wedbush|Needham|Evercore|analyst))'),
    (-1, '투자의견 하향', r'(?:HSBC|Goldman|Morgan|Citi|Oppenheimer|Barclays|UBS|Jefferies|Wells Fargo|BofA|Bank of America|Deutsche|Bernstein|KeyBanc|Mizuho|Wedbush|Needham|Evercore|analyst)[^.;]*downgrade|downgrade\w*[^.;]*(?:to (?:hold|sell|neutral|underweight)|(?:HSBC|Goldman|Morgan|Citi|Oppenheimer|Barclays|UBS|Jefferies|Wells Fargo|BofA|Bank of America|Deutsche|Bernstein|KeyBanc|Mizuho|Wedbush|Needham|Evercore|analyst))'),
    (1, 'AI 쇼핑 제휴', r'AI shopping deal'),
    (-1, '물가 충격', r'hot inflation|sticky inflation'),
    (-1, '금리 인상 부담', r'(?:rate[- ]hike|raises? (?:interest )?rates)'),
))
# A reason that is denied, called off or fading is no reason. The labels in _ENDING say so themselves.
_NO = re.compile(r"\b(?:not|no|never|without|den(?:y|ies|ied)|halt\w*|collaps\w*|reject\w*|cancel\w*|scrap\w*|fail\w*|abandon\w*|ends?|ended|call\w* off|suspend\w*|block\w*|"
                 r"los(?:es|t|ing)|fad\w*|eas(?:e|es|ed|ing)|doubt\w*|unlikely|stall\w*|delay\w*|withdr\w*|terminat\w*|rul\w* out|hopes?|talks?|rumou?rs?|paus\w*|lift\w*|relax\w*|remov\w*|exempt\w*|waiv\w*|expir\w*|limits?|probe\w*|review\w*)\b|n['’]t\b", re.I)
_ENDING = {'스페이스X 합병 무산', '분기 보고서 제출 지연', '오픈AI 매출 우려', '자사주 매입 제한 해제', '보호예수 해제 부담'}
_KNOWN = set("""a an the its it is are was be been being will would to of in for on after as amid following because due and its that has have new more most than
    report reports reported reportedly expected expects expect quarterly annual filing filings 10-q late further delay delays delayed discloses disclosing disclosed material internal internal-control control
    weakness weaknesses strong solid better better-than-expected robust raised raises weak weaker soft disappointing disappoints disappoint missed misses miss fiscal quarter quarterly results result earnings
    guidance outlook forecast profit revenue beat beats beat-and-raise momentum gains analysts analyst applaud ai buyback buybacks repurchase repurchases restriction restrictions limit limits freedom expiration
    expires expire expired expiring lifted lift lifts ends end chips act stock share shares billion million program plan ipo lockup lock-up release joins join joining joined added nasdaq nasdaq-100 100 index
    praise praises acclaim gemini claude grok muse helium model models assisted driving self-driving full fsd supervised software system wins win winning won eu europe european approves approve approval approved
    robotaxi robotaxis launch expansion progress optimism world cup streaming rights shopping deal upgrade upgrades upgraded downgrade downgrades downgraded buy hold sell neutral outperform overweight
    underweight rating
    spending capex investment worry worries concern concerns fear fears question questions merger talk talks fall falls apart fail fails failed called off without agreement collapse collapses collapsed fallout
    partnership pact agreement with supply chip memory cloud nuclear power energy selection multiyear multi-year long-term price target targets protocols they're still overvalued unsupervised raising today day ceo uncertainty tech rally stocks rebound boost american-made""".split())
# Only an upgrade or a downgrade may name a bank; "after JPMorgan reports weak earnings" is the bank's own news.
_BANKS = set("hsbc goldman sachs morgan stanley citi citigroup oppenheimer barclays ubs jefferies wells fargo bofa bank america deutsche bernstein keybanc mizuho wedbush needham evercore jpmorgan".split())
# "Strong memory chip earnings" are an industry's, not this company's.
_INDUSTRY = re.compile(r'\b(?:memory|chips?|cloud|nuclear|power|energy|software|stocks|tech|self-driving|robotaxis?|streaming|index|supply)\b', re.I)
_GOOD, _BAD = (re.compile(r'\b(?:' + words + r')', re.I) for words in ('strong|solid|better|beat|raised|robust|applaud', 'weak|disappoint|miss|soft|lower|cuts?\\b'))
_AFTER_SIZE = re.compile(r'^(?:\s(?:today|again|(?:on )?(?:Mon|Tues|Wednes|Thurs|Fri)day|to \$[\d.,]+))*\W*$', re.I)
_TURNED = re.compile(r'(?:,|\b(?:then|before|but)\b)\s*(?:then |but |and )?(?:revers|eras|wip|par(?:e|es|ed|ing)\b|fad|trim|giv|gave|clos|finish|end|stall|cool|slip|unwind)', re.I)
_WIDE = {'오픈AI 매출 우려', '물가 충격', '금리 인상 부담', '반도체 수출통제 위험', '반도체 밀수 사건'}   # may be about others and still move this stock
_ASIDE = re.compile(r'\b(?:despite|even as|even though|although|though|while|but)\b|\.\s', re.I)
_DEAL = r"(?:deal|partnership|pact|agreement)\b(?! (?:talk|hope|rumou?r))"
_BRANDS = {'Gemini': '구글(알파벳)', 'Claude': '앤트로픽', 'Muse': '메타', 'Grok': '스페이스X'}
MAX_US = 4
_CHIPS = ('엔비디아', 'AMD', 'TSMC', '브로드컴', '마이크론', '인텔', '마벨', '퀄컴')
ONLY_FOR = {'스페이스X 합병 무산': ('테슬라',), '반도체 수출통제 위험': _CHIPS, '반도체 밀수 사건': _CHIPS, '유럽 자율주행 승인': ('테슬라',),
            '로보택시 기대': ('테슬라', '구글(알파벳)', '우버')}


# One plain Korean sentence of our own for each reason; the reader need not open the English article to follow it.
_BECAUSE = {
    '스페이스X 합병 무산': '스페이스X와 합치는 협의가 끝났다는 소식에', '분기 보고서 제출 지연': '분기 보고서를 제때 내지 못한다는 보도에',
    '내부 통제 문제 공개': '회사 내부 관리에 큰 허점이 있다고 밝힌 뒤', '반도체 밀수 사건': '반도체를 몰래 빼돌린 사건이 알려지며',
    '반도체 수출통제 위험': '반도체 수출 규제에 걸릴 수 있다는 걱정에', '오픈AI 매출 우려': '오픈AI의 매출이 기대에 못 미친다는 보도에',
    '자사주 매입 제한 해제': '막혀 있던 자사주 매입을 다시 할 수 있게 되며', '자사주 매입': '회사가 자기 주식을 사들인다는 소식에',
    '실적 호조': '실적이나 앞으로의 전망이 좋았다는 소식에', '실적 실망': '실적이나 앞으로의 전망이 아쉬웠다는 소식에',
    'AI 투자비 부담': 'AI에 쓰는 돈이 너무 많다는 걱정에', '보호예수 해제 부담': '묶여 있던 주식이 시장에 풀린다는 부담에',
    '나스닥100 편입': '나스닥100 지수에 들어간다는 소식과 함께', '새 AI 모델 호평': '새로 내놓은 AI 모델이 좋은 평가를 받으며',
    '유럽 자율주행 승인': '유럽에서 운전 보조 기능이 승인됐다는 소식에', '로보택시 기대': '로보택시 사업에 거는 기대에',
    '중계권 확보': '큰 경기의 중계권을 따냈다는 소식에', '투자의견 상향': '증권사가 투자의견을 올렸다는 소식에',
    '투자의견 하향': '증권사가 투자의견을 내렸다는 소식에', 'AI 쇼핑 제휴': 'AI 쇼핑 도우미 회사와 손잡았다는 소식에',
    '물가 충격': '물가가 예상보다 높게 나왔다는 소식에', '금리 인상 부담': '금리가 오른 부담에',
}


def note(why, sign):
    moved = '올랐어요' if sign > 0 else '내렸어요'
    if not why:
        return f'여러 언론사가 주가가 {"오른" if sign > 0 else "내린"} 소식을 전했어요. 이유는 확인하지 못했어요.'
    because = _BECAUSE.get(why) or why.replace(' 계약', ' 계약을 맺었다는 소식에')
    return f'{because} {moved}.'


def outlet_en(host):
    host = str(host).lower().removeprefix('www.')
    return next((key for key in OUTLETS_EN if host == key or host.endswith('.' + key)), None)


def _with(name):
    last = name.split('(')[0][-1]
    closed = ('가' <= last <= '힣' and (ord(last) - 0xAC00) % 28) or last in 'LMN'
    return name + ('과' if closed else '와')


def _elsewhere(part, pattern):
    part = re.sub(r'^\W*(?:(?:and|but|while)\s)?', '', part, flags=re.I)
    return any(other.match(part) for _, other in US_COMPANIES if other is not pattern) or bool(re.match(r'(?:Nasdaq|Dow|S&P)\b', part))


def _plain(words, name, extra=frozenset()):
    """Only words we know, so nobody else can be the subject: "after Rivian lockup expiration" is not about Tesla."""
    own = dict(US_COMPANIES)[name]
    words = own.sub(' ', words)
    return all(word in _KNOWN or word in extra or re.fullmatch(r'q[1-4]|\$?[\d.,]+[bmk%]?|\d+-year', word) for word in re.findall(r"[\w$%.,&-]+", re.sub(r"['’](?:s|re)\b", '', words.lower())) if word.strip('.,-'))


def read_move(title, pattern):
    """(sign, whole percent or None, the text after the move word), or None. In doubt, None."""
    text = re.split(r'\s\|\s', title)[0]
    if _NOT_SESSION.search(text):
        return None
    text = _PREFIX.sub('', text).strip()
    for hit in pattern.finditer(text):
        # Clause by clause: "Dow Rises As Nvidia Stock Continues To Rally" is read at Nvidia, not at the Dow.
        found = _MOVE.match(text[hit.end():])
        if not found:
            continue
        before, rest = text[:hit.start()], found['rest']
        clause = re.split(r';', rest)[0]
        head = _SPLIT.split(clause, maxsplit=1)[0]
        size = _SIZE.match(rest)
        if _NOT_NOW.search(head) or _NOT_NOW.search(before) or _NOT_NOW_HEAD.search(re.split(r'[;:]', before)[-1]) or re.search(r'\bwhen\b', before, re.I) or _OVER.match(clause):
            return None
        # "rallies 3%, closes lower": the opposite word, unless that part of the title is about somebody else.
        other_way = _DOWN_WORD if found['up'] else _UP_WORD
        parts = head.split(',')
        tail = parts[0][size.end():] if size and size.end() <= len(parts[0]) else ''
        if other_way.search(parts[0]) or not _AFTER_SIZE.match(tail) or _TURNED.search(clause) or any(part.strip(' .') and not _elsewhere(part, pattern) for part in parts[1:]) \
                or any(other_way.search(part) for part in re.split(r'\b(?:before|then|but)\b', clause, flags=re.I)[1:]):
            return None
        if not _BARE.match(rest) or (not found['stock'] and _AMBIGUOUS.match(found['up'] or found['down']) and not size):
            return None
        whole = int(size[1]) if size and 1 <= int(size[1]) <= 40 and not re.search(r'intraday|midday|at the open', title, re.I) else None
        return (1 if found['up'] else -1), whole, clause
    return None


def read_reason(clause, sign, name):
    """A reason from the fixed list, or a named deal partner, in the words that say why. In doubt, None."""
    link = re.search(r'\b(?:' + _LINK + r')\b', clause, re.I)
    if not link:
        return None
    body = _ASIDE.split(clause[link.start():], maxsplit=1)[0]
    others = [public for public, pattern in US_COMPANIES if public != name and pattern.search(body)]
    for side, label, pattern in _REASONS:
        if side not in (0, sign) or not pattern.search(body) or (label in ONLY_FOR and name not in ONLY_FOR[label]):
            continue
        if label not in _ENDING and _NO.search(body):
            return None
        end = re.compile(r'[\w-]*').match(body, pattern.search(body).end()).end()   # to the end of the word
        if label.startswith('실적') and (_INDUSTRY.search(body) or _GOOD.search(clause[link.start():]) and _BAD.search(clause[link.start():])):
            return None   # somebody else's, or good and bad at once
        extra = _BANKS if label.startswith('투자의견') else {'spacex'} if label == '스페이스X 합병 무산' else frozenset()
        rest = re.split(r'[;|]|\.\s', body[end:])[0]   # "Goldman Downgrades AMD", "Weak Earnings Hit Intel": the words after it may name somebody else
        if label not in _WIDE and (not _plain(body[:end], name, extra) or not _plain(rest, name, extra)):
            return None
        if any(re.search(brand, body) and owner != name for brand, owner in _BRANDS.items()):
            return None
        return label
    named = {public for public, pattern in US_COMPANIES if public != name and pattern.search(clause)}   # "alongside Micron's rally on an Apple deal"
    if sign > 0 and len(others) == 1 == len(named) and not _NO.search(body):
        other = next(pattern.pattern for public, pattern in US_COMPANIES if public == others[0])
        gap = r"(?:\s(?!(?:signs?|strikes?|inks?|wins?|lands?|announces?|makes?|and)\b)[\w.$-]+){0,3}\s"   # "Apple Supply Deal", not "Intel signs deal"
        deal = re.search('(?:' + other + ')' + gap + '(?i:' + _DEAL + ')', body) \
            or re.search(r'(?i:' + _DEAL + r')\s(?i:with)\s(?:' + other + ')', body)
        if deal and not re.search(r'\b(?:report\w*|possible|potential|near\w*|could|may|might|expect\w*|seek\w*|delay\w*)\b', body, re.I) and _plain(re.sub(other, ' ', re.split(r'[;|]|\.\s', body)[0]), name):   # all of it: "Apple Deal With OpenAI" is not Nvidia's
            return f'{_with(others[0])} 계약'
    return None


def headline(name, sign, size, why):
    return f"{name} {f'{size}%대 ' if size else ''}{'상승' if sign > 0 else '하락'}" + (f', {why}' if why else '')


def ours(item):
    """True when a US line is exactly what this file writes, so a newsroom's own words can never slip through."""
    found = re.fullmatch(re.escape(item['name']) + r' (?:(\d{1,2})%대 )?(상승|하락)(?:, (.+))?', item['headline'])
    if not found or type(item['tone']) is not int or item['tone'] != (1 if found[2] == '상승' else -1) or item['outlets'] < 2:
        return False
    why = found[3] or ''
    known = why in _BECAUSE or why in {f'{_with(name)} 계약' for name, _ in US_COMPANIES}
    return (not why or known) and item.get('note') == note(why, item['tone'])


def us_stocks(rows, close_iso):
    """rows: {'seen','host','url','title'} of one session. Only titles seen after the close give the size."""
    rows = [row for row in rows if outlet_en(row['host']) and row['url'].startswith('https://')]
    out = []
    for name, pattern in US_COMPANIES:
        moves = []
        for row in rows:
            got = read_move(row['title'], pattern)
            if got:
                moves.append((row, *got))
        late = [move for move in moves if move[0]['seen'] >= close_iso]
        signs = {move[1] for move in moves}
        if len(signs) != 1:   # a turn during the day, or earnings after the close: no line rather than a wrong one
            continue
        if len(late) == len(moves):   # only after the close: that may be an earnings reaction, not the session's move
            continue
        sign, same = signs.pop(), moves
        whys = Counter(why for _, _, _, clause in same for why in [read_reason(clause, sign, name)] if why)
        who = {outlet_en(move[0]['host']) for move in same}
        if len(who) < 2:   # one newsroom, or one misread title, is not enough
            continue
        sizes = sorted(move[2] for move in late if move[2]) if late else []
        size = sizes[len(sizes) // 2] if sizes and sizes[-1] - sizes[0] <= 1 else None
        why = whys.most_common(1)[0][0] if whys else ''
        links, taken = [], set()
        for row, *_ in sorted(same, key=lambda move: (not why or read_reason(move[3], sign, name) != why, move[0]['seen'])):
            key = outlet_en(row['host'])
            if key not in taken:
                taken.add(key)
                links.append({'outlet': OUTLETS_EN[key], 'url': row['url'].replace(':443/', '/'), 'lang': 'en'})
        out.append(((bool(why), len(who), bool(size)), {'name': name, 'market': 'US', 'headline': headline(name, sign, size, why), 'tone': sign, 'outlets': len(who), 'links': links[:3], 'note': note(why, sign)}))
    out.sort(key=lambda pair: (-pair[0][0], -pair[0][1], -pair[0][2], pair[1]['name']))
    return [item for _, item in out[:MAX_US]]
