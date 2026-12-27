#!/usr/bin/env python3
"""Fetch public RSS headlines for PolarMeter B1 cached-news QA.

Contract:
- server/worker side only; app clients never call RSS providers directly
- headline/source/published_at/url only
- no article body, image scraping, or paid API
"""
from __future__ import annotations

import argparse
import copy
import email.utils
import hashlib
import html
import ipaddress
import json
import os
import re
import sys
import unicodedata
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET
from polarmeter_news_fact_semantics import mask_negated_moves, has_supply_recovery_fact, has_divergent_index_moves, inflation_release, factual_market_tone, inflation_surprise_why
from polarmeter_macro_preview_policy import expired_us_cpi_preview

WORKSPACE = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = WORKSPACE / 'testflight/news-rss-probe-latest.json'
DEFAULT_TIMEOUT = 8
USER_AGENT = 'PolarMeter-B1-NewsCache/0.1 (+https://bluery-286.github.io/polarmeter/support.html)'
MAX_NEWS_AGE_HOURS = 24
DEFAULT_NEWS_TTL_MINUTES = 30
NEWS_RECOMMENDED_SCHEDULE = '30min_weekdays_60min_weekends_public_headline_cache'

CRITICAL_NEWS_KEYWORDS = [
    # 지정학 완화/악화 — 시장 위험선호와 유가·변동성에 직접 연결되는 이벤트
    '이란', '중동', '휴전', '종전', '전쟁 종료', '협상 타결', '평화 협정', '합의 시사',
    '군사 충돌', '공습', '확전', '제재 해제', '전쟁',
    'iran', 'ceasefire', 'truce', 'armistice', 'peace deal', 'iran deal', 'deal coming soon',
    'war risk', 'airstrike', 'escalation', 'sanctions lifted',
    # 중앙은행/매크로 서프라이즈
    '긴급 금리', '금리 인하 시사', '빅스텝', 'cpi surprise', 'fomc emergency', 'emergency rate',
    # 개장 방향을 선행하는 지수 급변
    '나스닥 선물', 's&p futures', 'nasdaq futures', 'dow futures', '갭업', '갭다운',
]

CRITICAL_MARKET_MOVE_PATTERNS = [
    re.compile(r'(나스닥|S&P500|S&P 500|코스피|코스닥)[^\n]{0,24}?(?<![\d.])(2\.\d+|[3-9](?:\.\d+)?|[1-9]\d(?:\.\d+)?)%[^\n]{0,12}(상승|급등|하락|급락|폭락)', re.I),
    re.compile(r'(nasdaq|s&p\s*500|dow)[^\n]{0,24}(jumps?|surges?|rallies|plunges?|crashes?|drops?)[^\n]{0,24}?(?<![\d.])(2\.\d+|[3-9](?:\.\d+)?|[1-9]\d(?:\.\d+)?)%', re.I),
    # 2026-11-24: "Nvidia Stock Rises 28% After Jensen Huang Reinstated" was a STANDARD card. A double-digit move
    # in an index heavyweight, or a 1,000-point Dow day, moves the whole market temperature.
    re.compile(r'(nvidia|apple|microsoft|alphabet|google|amazon|meta|tesla|broadcom|tsmc)[^\n]{0,30}'
               r'(soar\w*|surg\w*|jump\w*|ris(?:e|es)|rose|rall\w*|plung\w*|crash\w*|tumbl\w*|fall\w*|fell|sink\w*|sank|slid\w*)'
               r'[^\n]{0,16}?\b([1-9]\d)(?:\.\d+)?\s*(?:%|percent)', re.I),
    re.compile(r'(엔비디아|애플|마이크로소프트|구글|아마존|메타|테슬라|브로드컴|TSMC)[^\n]{0,20}?([1-9]\d)(?:\.\d+)?%[^\n]{0,8}(폭등|급등|폭락|급락|상승|하락)', re.I),
    re.compile(r'(\bdow\b|다우)[^\n]{0,30}?\b(1,?\d{3})\s*(?:-\s*)?(points?|포인트)', re.I),
]

EXCLUDED_SOURCE_HINTS = [
    '프리미엄콘텐츠',
    'premium content',
    'blog',
    # 2026-11-18 quality check: machine-translated digests and crypto/prediction-market outlets
    # took the slots of the KOSPI and Wall Street close reports.
    'vietnam.vn',
    'laodong',  # QA 2026-11-21 N6: Laodong.vn translation of an Iran oil story was the day's #1 card
    'roundtable.io',
    'mezha',
    '코인리더스',
    '토큰포스트',
    '블루밍비트',
    'coinreaders',
    'tokenpost',
    'bloomingbit',
]

# Crypto prices and prediction-market odds are not the stock-market temperature the app shows, and the
# app never says "확률" about the market (2026-11-18: "추가 인상 확률 62%", "비트코인 23% 하락").
PREDICTION_MARKET_PATTERN = re.compile(
    r'예측\s*시장|폴리마켓|칼시|확률\s*\d+(?:\.\d+)?\s*%|\[금리·물가\s*예측\]|'
    r'\b(?:polymarket|kalshi|prediction\s+markets?)\b',
    re.I,
)
CRYPTO_PATTERN = re.compile(
    r'비트코인|이더리움|가상자산|가상화폐|암호화폐|스테이블\s*코인|코인\s*시장|'
    r'\b(?:bitcoin|btc|ethereum|crypto\w*|stablecoins?)\b',
    re.I,
)
# A crypto headline that reports an official macro release still carries that release (fact contract:
# "美 PCE 예상 하회에 비트코인 8만5,000달러 돌파").
MACRO_RELEASE_MENTION_PATTERN = re.compile(r'\b(?:CPI|PCE|PPI|FOMC|payrolls)\b|소비자물가|비농업|고용지표|금리\s*(?:결정|인상|인하|동결)\s*(?:발표|결정)', re.I)
# One company raising money is not the market's temperature (11-18: "스페이스X…400억 달러 자산담보부 채권
# 발행 착수" took one of the app's three chip-story places from the US close).
SINGLE_COMPANY_FINANCING_PATTERN = re.compile(
    r'(?:자산담보부|회사채|전환사채|영구채|채권)\s*발행|자금\s*조달|유상증자|\bABS\b|'
    r'\b(?:bond\s+(?:sale|offering|issue)|raises?\s+\$?\d|debt\s+offering|share\s+sale)\b',
    re.I,
)
INDEX_OR_POLICY_MENTION_PATTERN = re.compile(r'코스피|코스닥|나스닥|다우|증시|지수|국채|정부|중앙은행|한국은행|연준|\b(?:kospi|nasdaq|dow|s&p|treasury|fed)\b', re.I)
# A war, strike or sanction story reaches the market only through energy, shipping, trade, chips,
# rates or a ceasefire. Without one of those links it is world news, not market temperature
# (2026-11-18: UK sanctions on West Bank settlement firms).
GEOPOLITICAL_EVENT_PATTERN = re.compile(
    r'제재|공격|전쟁|교전|미사일|드론|폭격|정착촌|국방|군사|병력|무기|'
    r'\b(?:sanctions?|troops|soldiers|military|missiles?|drones?|airstrikes?|attacks?|war|defen[cs]e\s+minister)\b',
    re.I,
)
GEOPOLITICAL_MARKET_LINK_PATTERN = re.compile(
    r'유가|원유|석유|브렌트|WTI|이란|중동|OPEC|오펙|가스|LNG|LPG|송유관|정유|해협|호르무즈|홍해|수에즈|유조선|선박|화물선|해운|운임|항로|공급|'
    r'수출|수입|관세|반도체|환율|증시|주가|코스피|코스닥|나스닥|금리|휴전|종전|평화|협상|정상회담|은행|금융|'
    r'\b(?:oil|crude|brent|wti|iran|opec|middle\s+east|gas|lng|pipelines?|tankers?|shipping|freight|strait|hormuz|red\s+sea|suez|tariffs?|exports?|'
    r'chips?|semiconductors?|markets?|stocks?|ceasefire|peace|talks|summit|banks?)\b',
    re.I,
)
# Praise, assessment or anecdote about a strike is commentary, not a new supply event (Kerch bridge, 11-18).
GEOPOLITICAL_COMMENTARY_PATTERN = re.compile(r'사례로\s*꼽|창의성|칭찬|극찬|높이\s*평가|교훈')
# Soldiers moving through a pipeline is a battlefield tactic, not an attack on energy supply
# (2026-11-18 CBS: "battled through underground gas pipeline to launch attack" -> "송유관 공격 소식").
MILITARY_PIPELINE_TACTIC_PATTERN = re.compile(
    r'\b(?:troops|soldiers|forces|fighters)\b.{0,60}\b(?:through|inside|via)\b.{0,30}\bpipelines?\b'
    r'|(?:병력|부대|군인|병사).{0,30}(?:송유관|가스관).{0,10}(?:통해|안으로|속으로|따라)',
    re.I,
)
# "Today"/"tonight" in an old headline describes a session that is already over (11-18: TradingView
# "Will S&P 500 Open Up or Down Today?" from the previous morning).
TODAY_WORD_PATTERN = re.compile(r'\b(?:today|tonight|this\s+morning)\b|오늘|금일', re.I)
STALE_TODAY_MAX_AGE_HOURS = 14.0
# Template translations of English titles that keep no fact of the source (11-18: "Bill Ackman Cut His
# Microsoft Stake" -> "S&P500 흐름은 대표지수 온도 변수", "Gold holds steady…" -> "연준 뉴스는 금리 변동성
# 확인 포인트"). Such a card says nothing the reader can check, so it is not published.
GENERIC_TRANSLATION_PATTERN = re.compile(r'(?:변수|포인트)$|^연준·금리 신호는 달러와 환율 부담을 바꿀 수 있음$')
# A translation may not turn a resumption into a disruption, or rising yields into relief (11-18:
# "Iraq and Turkey resume oil flows" -> "송유관 공급 차질 우려", "Why Bond Yields Keep Climbing Despite
# Falling Oil" -> "유가 하락은…완화 신호").
SOURCE_RESUMPTION_PATTERN = re.compile(r'\b(?:resum\w*|restart\w*|restor\w*|reopen\w*|back\s+online)\b', re.I)
SOURCE_YIELDS_UP_PATTERN = re.compile(r'\byields?\b.{0,24}\b(?:climb\w*|rise|rises|rising|rose|jump\w*|surge\w*|spike\w*|soar\w*)\b', re.I)


def english_translation_defect(item: dict[str, Any]) -> str | None:
    if item.get('language') != 'en':
        return None
    source = str(item.get('originalHeadline') or '')
    display = str(item.get('displayHeadline') or '')
    # A number counts as a source fact, but not the "500" of an index name ("S&P500 상승 전망은…변수").
    display_numbers = re.sub(r's\s*&?\s*p\s*500|nasdaq\s*100|나스닥\s*100|코스피\s*200', '', display, flags=re.I)
    if GENERIC_TRANSLATION_PATTERN.search(display) and not re.search(r'\d', display_numbers):
        return 'GENERIC_TRANSLATION_NO_SOURCE_FACT'
    if SOURCE_RESUMPTION_PATTERN.search(source) and re.search(r'차질|중단|우려|공격|피격', display):
        return 'TRANSLATION_CONTRADICTS_SOURCE'
    if SOURCE_YIELDS_UP_PATTERN.search(source) and not re.search(r'금리|국채|수익률', display):
        return 'TRANSLATION_CONTRADICTS_SOURCE'
    return None

EXCLUDED_HEADLINE_HINTS = [
    'treasury to begin minting $1 gold trump coin',
    'cpi aero',  # a company name, not the CPI release (11-18)
    '랭킹뉴스',  # ranked listicles ("하반기 반도체 하락률 TOP 5")
    '목표가',
    '목표 주가',
    '목표주가',
    '추천주',
    '특징주',
    '상한가',
    '리딩방',
    '무료추천',
    '회원전용',
    '[고래사냥]',
    '내일장',
    '고래 종목',
    '공모주 청약',
    'buy ',
    ' buy',
    'sell ',
    ' sell',
    'price target',
    'target price',
    'free cash flow',
    'capital gains',
    'cap gains',
    'tax-free',
    'should you actually buy',
    'best semiconductor etf to buy',
    'better s&p 500 etf',
    'voo vs. spy',
    'better stock',
    'dividend stock',
    'income investors',
    'stock buys',
    'one fund that compounds',
    'median earner needs',
    'outperforming the broader market',
    'these stocks instead',
    'nontech holdings',
    'could be really good news for your',
    'roth ira',
    'social security',
    'tax breaks',
    'annuity',
    'retirement',
    'retiree',
    'retirees',
    'bond ladder',
    'cash and bond ladder',
    'your portfolio',
    'for your portfolio',
    'lock in yields',
    'lock in 5%',
    'yield investors',
    'yield strategy',
    'income etf',
    '커버드콜 etf',
    '월분배',
    '월 분배',
    'etf 상장',
    'fang income etf',
    'robinhood traders',
    'piling into',
    'bull run',
    'too good to be true',
    'dividend stocks',
    '주요공시',
    '중복상장',
    '상장규정',
    '시행세칙',
    '칼럼',
    '오피니언',
    '정치논리',
    'ipo',
    'm&a',
    '집값',
    '부동산',
    '아파트',
    'gtx',
]


MARKET_IMPACT_THRESHOLD = 45.0

MARKET_LINKAGE_PATTERNS = [
    re.compile(r'(코스피|코스닥|나스닥|S&P\s*500|S&P500|SP500|다우|VIX)', re.I),
    re.compile(r'(환율|원/달러|원달러|달러|금리|연준|FOMC|10년물|Treasury|yield)', re.I),
    re.compile(r'(유가|WTI|원유|중동|이란|전쟁|휴전|제재|관세|수출규제|공급망)', re.I),
    re.compile(r'(외국인\s*(투자자|기관)|기관\s*(순매수|순매도)|순매수|순매도|급락|급등|폭락|반등|하락|상승|서킷브레이커|사이드카)', re.I),
]

FOREIGN_FLOW_MARKET_PATTERN = re.compile(
    r'((외국인|기관)\s*(투자자|순매수|순매도|매수세|매도세|수급|자금)'
    r'|(외국인|기관).{0,8}(순매수|순매도|매수세|매도세|수급))',
    re.I,
)

MAGNITUDE_PATTERNS = [
    re.compile(r'\d+(?:\.\d+)?\s*(%|bp|bps|조|억|달러|원|원/달러|p|포인트)', re.I),
    re.compile(r'(급등|급락|폭등|폭락|돌파|최대|최저|사상|역대|긴급|충격|랠리|selloff|plunge|surge|record)', re.I),
]

SOURCE_QUALITY_PENALTY_PATTERNS = [
    re.compile(r'(팝업스토어|팝업\s*스토어|가봤더니|팬덤|브랜드\s*캠페인|맛집|신제품|편의점|성수|외국인\s*잡아|협찬|광고|프로모션)', re.I),
]

LOW_INFORMATION_QUOTE_HEADLINE_PATTERNS = [
    re.compile(r'^\s*[A-Za-z가-힣0-9&·.\- ]{2,40}\s*\(\s*\d{6}\s*\)\s*$', re.I),
    re.compile(r'^\s*[A-Za-z가-힣][A-Za-z가-힣0-9&·.\- ]{1,39}\s*[\[(]\s*[A-Z]{1,5}\s*[\])]\s*$', re.I),
]

ENTERTAINMENT_HOMONYM_PATTERNS = [
    re.compile(r'(한터차트|써클차트|멜론차트|음원\s*차트|아이돌|걸그룹|보이그룹|신곡|앨범|컴백|콘서트|팬덤|글로벌\s*존재감)', re.I),
]

ENTERTAINMENT_MARKET_OVERRIDE_PATTERNS = [
    re.compile(r'(주가|증시|코스피|코스닥|실적|매출|영업이익|시가총액|상장|투자|주식|채권|환율|금리)', re.I),
    re.compile(r'(연준\s*(?:의장|총재|위원|은행|회의|정책)|fed|fomc)', re.I),
]

INVESTMENT_ADVICE_PATTERNS = [
    re.compile(r'(목표\s*(?:주가|가)|추천주|상한가|공모주|청약|매수|매도|price\s+target|target\s+price|should\s+you\s+buy|which\s+stock)', re.I),
]

CIVIC_LIFESTYLE_POLICY_PATTERNS = [
    re.compile(r'(관광객|관광\s*지원|지역\s*관광|여행\s*지원|축제\s*보조|지역\s*축제|전통시장\s*행사)', re.I),
    re.compile(r'(버스\s*요금|버스요금|지하철\s*요금|지하철요금|택시비|교통비\s*지원|요금\s*할인\s*지원)', re.I),
    re.compile(r'(지역화폐|생활비\s*지원|명절\s*지원|관리비\s*지원|주거\s*바우처|청년\s*임대)', re.I),
    re.compile(r'(가스비\s*할인|전기료\s*지원|전기요금\s*지원|난방비\s*지원)', re.I),
]

LOCAL_WELFARE_DONATION_PATTERNS = [
    re.compile(r'(이웃\s*돕기|불우\s*이웃|취약\s*계층|저소득층|독거\s*노인|사랑의\s*열매|적십자)', re.I),
    re.compile(r'(성금|후원금|후원\s*물품|물품\s*기탁|쌀\s*기탁|연탄|김장|장학금|자원봉사|나눔\s*행사)', re.I),
    re.compile(r'(복지관|복지\s*센터|외국인\s*센터|주민\s*센터|행정복지\s*센터|군청|구청|새마을)', re.I),
    re.compile(r'([가-힣]+읍|[가-힣]+면|[가-힣]+군).{0,20}(기탁|성금|후원|나눔|봉사)', re.I),
    re.compile(r'(기탁|성금|후원|나눔|봉사).{0,20}([가-힣]+읍|[가-힣]+면|[가-힣]+군)', re.I),
]

CIVIC_POLICY_MARKET_OVERRIDE_PATTERNS = [
    re.compile(r'(코스피|코스닥|나스닥|S&P\s*500|S&P500|SP500|VIX|증시|주가|상장|실적|매출|영업이익|가이던스|컨센서스)', re.I),
    re.compile(r'(소비\s*지수|소매\s*판매|내수|CPI|물가|인플레이션|유통업|숙박업|항공주|여행주|면세점|수혜\s*섹터)', re.I),
    re.compile(r'(산업용|기업|생산|제조업|수출|무역|관세|세제|법인세|자본이득세|공급망|물류|항만|에너지\s*가격)', re.I),
    re.compile(r'(외국인\s*(투자자|기관)|순매수|순매도|기관\s*(순매수|순매도))', re.I),
]

RETAIL_FUEL_PRICE_PATTERNS = [
    re.compile(r'(주유소|기름값|휘발유|경유|유류세|유류비|운전자)', re.I),
]

RETAIL_FUEL_MARKET_OVERRIDE_PATTERNS = [
    re.compile(r'(WTI|브렌트|Brent|원유\s*선물|정유주|에너지주|OPEC|호르무즈|중동|이란|CPI|물가|인플레이션)', re.I),
]

MARKET_QUOTE_PAGE_PATTERNS = [
    re.compile(r'(?:e-?mini\s+)?s&p\s*500\s+futures?.{0,40}price\s+trend\s+today.{0,20}quotes?\s*&\s*news', re.I),
    re.compile(r'(?:nasdaq|dow\s+jones|s&p\s*500).{0,40}(?:price\s+trend\s+today|quotes?\s*&\s*news|stock\s+quote)', re.I),
]

SINGLE_COMPANY_LISTING_PATTERNS = [
    re.compile(r'(이전\s*상장|이전상장|상장\s*예비\s*심사|상장예비심사|상장\s*예심|코스피\s*이전)', re.I),
    re.compile(r'(최(?:소|저)\s*입찰가\s*요건|minimum\s*bid|규정\s*준수.{0,20}(연장|기간)|compliance.{0,24}(extension|period)|180일.{0,20}연장|상장\s*폐지|delist(?:ing|ed)?)', re.I),
    re.compile(r'(나스닥|뉴욕|미국).{0,12}(상장|adr|주식예탁증서)|(?:adr|주식예탁증서).{0,16}(발행|상장)', re.I),
    re.compile(r'(나스닥|뉴욕|미국).{0,8}(택한|택했다|선택한).{0,24}(하이닉스|삼성|기업|회사)|(?:하이닉스|삼성|기업|회사).{0,24}(나스닥|뉴욕|미국).{0,8}(택한|택했다|선택한)', re.I),
    re.compile(r'코스닥.{0,16}(데뷔|입성)|(?:데뷔|입성).{0,16}코스닥', re.I),
    re.compile(r'(나스닥|뉴욕|미국).{0,20}(데뷔|입성|오프닝\s*벨|시대\s*열)|(?:데뷔|입성|오프닝\s*벨).{0,24}(나스닥|뉴욕|미국)', re.I),
    re.compile(r'(하이닉스|삼성).{0,80}(JFK|공항|상장\s*열기|상장\s*행사)|(JFK|공항|상장\s*열기|상장\s*행사).{0,80}(하이닉스|삼성)', re.I),
]

LISTING_MARKET_OVERRIDE_PATTERNS = [
    re.compile(r'(코스닥\s*지수|코스닥시장\s*전체|지수\s*편출입|수급\s*충격|외국인\s*수급|기관\s*수급)', re.I),
]

SCIENCE_TECH_NONMARKET_PATTERNS = [
    re.compile(r'(DNA|유전자|연구진|논문|실험|기술\s*개발|개발했다|제조\s*혁신|바이오\s*제조|물에서)', re.I),
]

SCIENCE_TECH_MARKET_OVERRIDE_PATTERNS = [
    re.compile(r'(실적|매출|영업이익|수출|가이던스|컨센서스|주가|증시|ETF|SOXX|SMH|엔비디아|NVIDIA|삼성전자|하이닉스|마이크론)', re.I),
]

LOW_IMPACT_POLICY_NOISE_PATTERNS = [
    re.compile(r'(산지\s*전용|인허가|허가\s*완화)', re.I),
]

LOW_IMPACT_POLICY_MARKET_OVERRIDE_PATTERNS = [
    re.compile(r'(주가|증시|수급|실적|매출|영업이익|수출|관세|공급망|대규모\s*투자|투자\s*계획)', re.I),
]

LOCAL_SEMICONDUCTOR_POLICY_NOISE_PATTERNS = [
    re.compile(r'(노조|노노\s*갈등|탈퇴|임단협|쟁의|노사\s*갈등).{0,40}(삼성|하이닉스|반도체)|(삼성|하이닉스|반도체).{0,40}(노조|노노\s*갈등|탈퇴|임단협|쟁의|노사\s*갈등)', re.I),
    re.compile(r'(호남|광주|전남|전북|경북|경남|지역갈등|여의도\s*정치|정면충돌|특혜|직권남용|이천시|산단|소부장\s*거점|고졸\s*인재|인재\s*선순환|계약학과|고교|특성화고|마이스터고|충북반도체고|대학|교직원|학생|교육|연수|예산\s*축소).{0,48}(반도체|소부장|주력주|조선|방산|원전)|(반도체|소부장|주력주|조선|방산|원전).{0,48}(호남|광주|전남|전북|경북|경남|지역갈등|여의도\s*정치|정면충돌|특혜|직권남용|이천시|산단|소부장\s*거점|고졸\s*인재|인재\s*선순환|계약학과|고교|특성화고|마이스터고|충북반도체고|대학|교직원|학생|교육|연수|예산\s*축소)', re.I),
    re.compile(r'(청와대|회의|점검회의|간담회|현장\s*방문|추진단|협의체|지자체|기관|민주당|국민의힘|기자수첩).{0,48}(반도체|소부장|클러스터)|(반도체|소부장|클러스터).{0,48}(청와대|회의|점검회의|간담회|현장\s*방문|추진단|협의체|지자체|기관|민주당|국민의힘|기자수첩)', re.I),
    re.compile(r'(반도체\s*영토|계약학과|인재\s*선순환|AI[·\s]*반도체에\s*밀린)', re.I),
]

LOCAL_SEMICONDUCTOR_POLICY_MARKET_OVERRIDE_PATTERNS = [
    re.compile(r'(주가|증시|코스피|코스닥|지수|수급|외국인|기관|실적|매출|영업이익|수출|업황|가이던스|컨센서스|생산\s*차질|공급\s*차질|가동\s*중단)', re.I),
]

THEME_OR_OPINION_NOISE_PATTERNS = [
    re.compile(r'(더\s*오른다|매력도\s*높아지는|시점\s*올\s*것|코스닥의\s*봄|내\s*계좌|개미들|감감무소식|ETF는\s*감감무소식|전쟁용\s*반도체\s*카드|승자의\s*저주|패권\s*전쟁\s*시대|두\s*번째\s*심장|대한민국\s*두\s*번째\s*심장|호남이|돼야\s*한다|코스닥\s*30주년|도전의\s*역사|삼전닉스|탕후루)', re.I),
    re.compile(r'코스피.{0,28}(1\s*만|10,000|10000|[89]\s*천|[89],000)|(?:1\s*만|10,000|10000|[89]\s*천|[89],000).{0,28}코스피', re.I),
    re.compile(r'(Prediction:|Could\s+Crush|Should\s+You\s+Actually|Smarter\s+Buy|Best\s+.+\s+To\s+Buy)', re.I),
]

SINGLE_COMPANY_NARRATIVE_NOISE_PATTERNS = [
    re.compile(r'(K-?놀부전|소금과\s*도둑질|성장\s*비결|한\s*코스닥\s*상장사|가봤더니|비결은\?)', re.I),
    re.compile(r'(주식창|새파랗게\s*질린|온통\s*파란|안\s*보려고\s*해요|반도체\s*비중\s*축소\s*권고|반도체\s*관심도\s*감소|과연\s*고점)', re.I),
    re.compile(r'(용인\s*반도체.*기자수첩|민주당은\s*하나의\s*답|경남\s*주력주|조선[·\s]*방산[·\s]*원전\s*숨고르기|경북.*반도체\s*영토)', re.I),
]

SINGLE_COMPANY_NARRATIVE_MARKET_OVERRIDE_PATTERNS = [
    re.compile(r'(코스피|코스닥\s*지수|나스닥|S&P\s*500|S&P500|SP500|다우|증시|지수|수급|외국인|기관)', re.I),
    re.compile(r'(실적\s*(?:충격|호조|부진)|가이던스|컨센서스|반도체\s*(?:업황|섹터|업종).{0,24}(급락|급등|하락|상승|약세|강세))', re.I),
]

CORPORATE_CRIME_NONMARKET_PATTERNS = [
    re.compile(r'(기술|영업\s*비밀|자료|정보).{0,24}(유출|넘긴|빼돌|절취|실형|징역|구속|재판|기소)', re.I),
    re.compile(r'(실형|징역|구속|재판|기소|횡령|배임).{0,24}(반도체|기술|임원|연구원|직원)', re.I),
]

CORPORATE_CRIME_MARKET_OVERRIDE_PATTERNS = [
    re.compile(r'(주가|증시|지수|실적|매출|영업이익|수출|공급망|가이던스|컨센서스|거래\s*정지)', re.I),
]

POLITICAL_CONTEXT_NONMARKET_PATTERNS = [
    re.compile(r'(midterm|midterms|election|elections|대선|총선|중간\s*선거|선거|정치권|politics)', re.I),
]

POLITICAL_CONTEXT_MARKET_OVERRIDE_PATTERNS = [
    re.compile(r'(stocks?|market|s&p\s*500|sp500|nasdaq|dow|futures?|yield|treasury|rate\s*decision|rate\s*cut|rate\s*hike|증시|시장|지수|선물|국채|수익률|금리\s*(인하|인상|동결|결정))', re.I),
]


def is_market_warning_commentary(text: str) -> bool:
    return bool(re.search(
        r'(warns?|warning|threatens?|could\s+trigger|jeopardiz(?:e|es|ed|ing)).{0,80}'
        r'(stock[-\s]?market|stocks?|equities|market|economy|s&p\s*500|nasdaq).{0,80}'
        r'(slump|sell-?off|crash|plunge|risk|jeopardiz(?:e|es|ed|ing)|recession|downturn)|'
        r'(stock[-\s]?market|stocks?|equities|market|economy).{0,80}'
        r'(slump|sell-?off|crash|plunge|jeopardiz(?:e|es|ed|ing)|downturn).{0,80}'
        r'(warns?|warning|could\s+trigger|threatens?)',
        text,
        re.I,
    ))


def is_outlook_commentary(text: str) -> bool:
    if is_market_warning_commentary(text):
        return False
    market = re.search(r'(코스피|코스닥|나스닥|s&p|sp500|다우|증시|지수|시장|wall street|stocks?)', text, re.I)
    outlook = re.search(r'(전망|분석|예상|내다봤|가능|목표치|could|prediction|forecast|target|targets|강세장이면|숨고르기)', text, re.I)
    future_or_conditional = re.search(r'(향후|내년|올해|까지|10년|2026|강세장이면|가능|could|prediction|forecast|target|targets|숨고르기)', text, re.I)
    fresh_market_wrap = re.search(r'(마감|개장|선물|프리뷰|급등\s*마감|상승\s*마감|하락\s*마감|약세\s*출발|강세\s*출발)', text, re.I)
    return bool(market and outlook and future_or_conditional and not fresh_market_wrap)


def is_civic_lifestyle_policy(text: str) -> bool:
    return any(pattern.search(text) for pattern in CIVIC_LIFESTYLE_POLICY_PATTERNS)


def is_local_welfare_donation(text: str) -> bool:
    return any(pattern.search(text) for pattern in LOCAL_WELFARE_DONATION_PATTERNS)


def has_civic_policy_market_override(text: str) -> bool:
    return any(pattern.search(text) for pattern in CIVIC_POLICY_MARKET_OVERRIDE_PATTERNS)


def is_retail_fuel_price_story(text: str) -> bool:
    return any(pattern.search(text) for pattern in RETAIL_FUEL_PRICE_PATTERNS) and not any(
        pattern.search(text) for pattern in RETAIL_FUEL_MARKET_OVERRIDE_PATTERNS
    )


def is_market_quote_page(text: str) -> bool:
    return any(pattern.search(text) for pattern in MARKET_QUOTE_PAGE_PATTERNS)


def is_single_company_listing_story(text: str) -> bool:
    return any(pattern.search(text) for pattern in SINGLE_COMPANY_LISTING_PATTERNS) and not any(
        pattern.search(text) for pattern in LISTING_MARKET_OVERRIDE_PATTERNS
    )


def is_source_headline_nonmarket_noise(text: str) -> bool:
    north_korea_fx = bool(re.search(
        r'(북한|north\s*korea).{0,32}(환율|달러|currency|exchange\s*rate)|'
        r'(환율|달러|currency|exchange\s*rate).{0,32}(북한|north\s*korea)',
        text,
        re.I,
    )) and not bool(re.search(
        r'(코스피|코스닥|한국\s*증시|국내\s*증시|kospi|kosdaq|south\s+korea.{0,24}(stocks?|market))',
        text,
        re.I,
    ))
    facility_expansion = bool(re.search(
        r'(maker|manufacturer|contractor|company|업체|제조사).{0,96}'
        r'(open|opens|opening|build|builds|building|construct|건설|신설|설립).{0,96}'
        r'(shipyard|factory|plant|facility|조선소|공장|시설)|'
        r'(shipyard|factory|plant|facility|조선소|공장|시설).{0,96}'
        r'(open|opens|opening|build|builds|building|construct|건설|신설|설립)',
        text,
        re.I,
    ))
    direct_market_anchor = bool(re.search(
        r'(stocks?|shares?|market|index|indices|s&p|nasdaq|dow|kospi|kosdaq|oil|crude|wti|'
        r'inflation|cpi|pce|interest\s*rate|fed|treasury|yield|earnings|revenue|semiconductor|chip|'
        r'supply\s*chain|증시|지수|주가|유가|원유|물가|금리|연준|실적|반도체|공급망)',
        text,
        re.I,
    ))
    return north_korea_fx or (facility_expansion and not direct_market_anchor)


def is_science_tech_nonmarket_story(text: str) -> bool:
    return any(pattern.search(text) for pattern in SCIENCE_TECH_NONMARKET_PATTERNS) and not any(
        pattern.search(text) for pattern in SCIENCE_TECH_MARKET_OVERRIDE_PATTERNS
    )


def is_corporate_crime_nonmarket_story(text: str) -> bool:
    return any(pattern.search(text) for pattern in CORPORATE_CRIME_NONMARKET_PATTERNS) and not any(
        pattern.search(text) for pattern in CORPORATE_CRIME_MARKET_OVERRIDE_PATTERNS
    )


def is_political_context_nonmarket_story(text: str) -> bool:
    return any(pattern.search(text) for pattern in POLITICAL_CONTEXT_NONMARKET_PATTERNS) and not any(
        pattern.search(text) for pattern in POLITICAL_CONTEXT_MARKET_OVERRIDE_PATTERNS
    )


def is_theme_or_opinion_noise(text: str) -> bool:
    return any(pattern.search(text) for pattern in THEME_OR_OPINION_NOISE_PATTERNS)


def is_single_company_narrative_noise(text: str) -> bool:
    return any(pattern.search(text) for pattern in SINGLE_COMPANY_NARRATIVE_NOISE_PATTERNS) and not any(
        pattern.search(text) for pattern in SINGLE_COMPANY_NARRATIVE_MARKET_OVERRIDE_PATTERNS
    )


def is_narrow_company_result_noise(text: str) -> bool:
    company_result = re.search(
        r'^[\s"\'‘’“”\[\]]*[가-힣A-Za-z0-9&.()·\s]{2,28},.{0,96}(사상\s*최대\s*매출|매출|영업이익|영업적자|순이익|실적)',
        text,
        re.I,
    )
    broad_market_context = re.search(
        r'(업종|섹터|항공주|은행주|자동차주|시장\s*전반|증시|지수|코스피|코스닥|나스닥|s&p|sp500|dow|다우|업계\s*전반)',
        text,
        re.I,
    )
    return bool(company_result and not broad_market_context and not has_bellwether_company_context(text))


def is_personal_finance_story(text: str) -> bool:
    return re.search(
        r'(retirement|retiree|retirees|bond\s+ladder|cash\s+and\s+bond\s+ladder|portfolio|annuity|social\s+security|roth\s+ira|tax-?free|cap\s+gains|capital\s+gains|income\s+investors|income\s+etf|fang\s+income\s+etf|yield\s+strategy|robinhood\s+traders|piling\s+into|bull\s+run|too\s+good\s+to\s+be\s+true|dividend\s+stocks|lock\s+in\s+(?:yields?|5%)|for\s+your\s+portfolio|underperforming\s+trades|trades\s+could\s+yield\s+big\s+returns|big\s+returns\s+over\s+next\s+six\s+months|boost\s+portfolio|\bsvol\b|vix\s+futures\s+curve.{0,64}(?:yield|income)|cut.{0,40}yield\s+in\s+half|은퇴|연금|개인\s*포트폴리오|예금\s*만기|적금\s*만기|갱신\s*전에|\d0대\s*(?:갱신|가입|예금|적금|노후)|노후\s*자금)',
        text,
        re.I,
    ) is not None


def is_low_impact_policy_noise(text: str) -> bool:
    return any(pattern.search(text) for pattern in LOW_IMPACT_POLICY_NOISE_PATTERNS) and not any(
        pattern.search(text) for pattern in LOW_IMPACT_POLICY_MARKET_OVERRIDE_PATTERNS
    )


def is_local_semiconductor_policy_noise(text: str) -> bool:
    return any(pattern.search(text) for pattern in LOCAL_SEMICONDUCTOR_POLICY_NOISE_PATTERNS) and not any(
        pattern.search(text) for pattern in LOCAL_SEMICONDUCTOR_POLICY_MARKET_OVERRIDE_PATTERNS
    )


def is_market_history_or_obituary(text: str) -> bool:
    if not re.search(r'(별세|부고|향년|dies|died|dead|remembered|obituary)', text, re.I):
        return False
    return not re.search(r'(코스피|코스닥|나스닥|S&P\s*500|S&P500|다우|증시|선물|환율|유가|금리\s*(인상|인하|동결)|급등|급락|상승|하락|혼조)', text, re.I)

LISTED_COMPANY_MARKET_CONTEXT_PATTERNS = [
    re.compile(r'(실적|매출|영업이익|수출|가이던스|어닝|컨센서스|업종|섹터|주가|증시|코스피|코스닥|상승|하락|급등|급락)', re.I),
]

BELLWETHER_COMPANY_PATTERNS = [
    re.compile(r'(엔비디아|NVIDIA|NVDA|애플|Apple|AAPL|마이크로소프트|Microsoft|MSFT|알파벳|구글|Alphabet|Google|GOOG|GOOGL)', re.I),
    re.compile(r'(아마존|Amazon|AMZN|메타|Meta|META|테슬라|Tesla|TSLA|브로드컴|Broadcom|AVGO|마이크론|Micron|Intel|인텔|TSMC|AMD)', re.I),
    re.compile(r'(삼성전자|Samsung\s+Electronics|SK\s*하이닉스|하이닉스)', re.I),
]

BELLWETHER_COMPANY_MARKET_CONTEXT_PATTERNS = [
    re.compile(r'(실적|매출|영업이익|수익|가이던스|전망|어닝|컨센서스|수출|AI\s*칩|HBM|반도체)', re.I),
    re.compile(r'(주가|시총|대장주|급등|급락|상승|하락|강세|약세|반등|차익실현)', re.I),
    re.compile(r'(earnings?|revenue|sales|profit|guidance|outlook|forecast|shares?|stock|market\s*cap|chip|chips)', re.I),
    re.compile(r'(rally|rallies|rebound|rebounds|gains?|jumps?|surge|surges|drops?|dropped|falls?|slump|plunge|tumbles?|weakens?|sell-?off)', re.I),
]

SINGLE_BRAND_EVENT_PATTERNS = [
    re.compile(r'(팝업스토어|팝업\s*스토어|가봤더니|팬덤|브랜드\s*캠페인|맛집|신제품|편의점|성수)', re.I),
]


def has_bellwether_company_context(text: str) -> bool:
    return any(pattern.search(text) for pattern in BELLWETHER_COMPANY_PATTERNS) and any(
        pattern.search(text) for pattern in BELLWETHER_COMPANY_MARKET_CONTEXT_PATTERNS
    )

def isolated_company_enforcement(headline: str) -> bool:
    """A named-company legal event needs evidence before getting macro reach.

    Do not suppress policy-wide sanctions, bank/systemic risk, withdrawals, or
    explicit index/sector impact. Use source facts, not generated explanations.
    """
    company = re.search(r'바이낸스|코인베이스|\b(?:binance|coinbase|company|firm|platform|exchange)\b|기업|회사|업체|거래소|플랫폼', headline, re.I)
    legal = re.search(r'검찰\s*조사|수사|기소|벌금|법원|\b(?:probe|investigation|prosecutors?|indictment|fine|fined|lawsuit)\b', headline, re.I)
    broad = re.search(r'금융시장|금융시스템|은행|뱅크런|전염|도미노|유동성|출금\s*(?:중단|쇄도)|자금\s*경색|증시|코스피|코스닥|나스닥|업종|산업\s*전반|시장\s*전반|\b(?:bank|banks|systemic|contagion|liquidity|withdrawals?|nasdaq|dow)\b|s&p|stock\s*market|sector[- ]wide|industry[- ]wide', headline, re.I)
    return bool(company and legal and not broad and not has_bellwether_company_context(headline))


def market_impact_components(headline: str, source_name: str, matched_rules: list[dict[str, Any]], age_hours: float) -> dict[str, Any]:
    text = f'{headline} {source_name}'
    lower = text.lower()
    has_market_linkage = any(pattern.search(text) for pattern in MARKET_LINKAGE_PATTERNS)
    has_magnitude = any(pattern.search(text) for pattern in MAGNITUDE_PATTERNS)
    has_listed_company_context = any(pattern.search(text) for pattern in LISTED_COMPANY_MARKET_CONTEXT_PATTERNS)
    has_bellwether_context = has_bellwether_company_context(text)
    single_brand_event = any(pattern.search(text) for pattern in SINGLE_BRAND_EVENT_PATTERNS)
    local_welfare_donation = is_local_welfare_donation(text)
    civic_lifestyle_policy = is_civic_lifestyle_policy(text)
    civic_market_override = has_civic_policy_market_override(text)
    categories = {rule['category'] for rule in matched_rules}

    if local_welfare_donation:
        return {
            'marketLinkage': 0.0,
            'breadth': 0.0,
            'magnitude': 0.0,
            'timeSensitivity': 0.0,
            'sourceQualityPenalty': -40,
            'investmentAdvicePenalty': 0,
            'marketImpactScore': 0.0,
            'hasListedCompanyContext': has_listed_company_context,
            'hasBellwetherCompanyContext': has_bellwether_context,
            'singleBrandEvent': single_brand_event,
            'civicLifestylePolicy': civic_lifestyle_policy,
            'civicPolicyMarketOverride': civic_market_override,
            'localWelfareDonation': True,
        }

    if 'central_bank' in categories or 'macro' in categories:
        market_linkage = 90 if has_market_linkage else 78
        breadth = 92
    elif 'geopolitics_supply' in categories:
        market_linkage = 84 if has_market_linkage else 72
        breadth = 88
    elif 'market_event' in categories:
        market_linkage = 86 if has_market_linkage else 68
        breadth = 82
    elif 'semiconductor_bridge' in categories:
        market_linkage = 76 if has_market_linkage else 58
        breadth = 72 if has_listed_company_context else 55
    elif 'bellwether_company' in categories:
        market_linkage = 78 if has_bellwether_context else 38
        breadth = 70 if has_bellwether_context else 25
    else:
        market_linkage = 55 if has_market_linkage else 20
        breadth = 40

    if has_bellwether_context:
        market_linkage = max(market_linkage, 78)
        breadth = max(breadth, 68)

    if civic_lifestyle_policy and not civic_market_override:
        breadth = min(breadth, 10)
        market_linkage = min(market_linkage, 16)
    elif civic_lifestyle_policy and civic_market_override:
        breadth = min(breadth, 62)
        market_linkage = min(max(market_linkage, 58), 70)

    if single_brand_event and not has_listed_company_context and not has_bellwether_context:
        breadth = min(breadth, 12)
        market_linkage = min(market_linkage, 18)
    elif (has_listed_company_context or has_bellwether_context) and single_brand_event:
        breadth = max(breadth, 50)
        market_linkage = max(market_linkage, 58)

    magnitude = 72 if has_magnitude else 35 if has_market_linkage else 10
    isolated_enforcement = isolated_company_enforcement(headline)
    if isolated_enforcement:
        market_linkage = min(market_linkage, 45)
        breadth = min(breadth, 25)
        magnitude = min(magnitude, 35)
    if age_hours <= 6:
        time_sensitivity = 82
    elif age_hours <= 12:
        time_sensitivity = 68
    elif age_hours <= 24:
        time_sensitivity = 50
    else:
        time_sensitivity = 20

    source_penalty = -10 if any(pattern.search(text) for pattern in SOURCE_QUALITY_PENALTY_PATTERNS) and not has_listed_company_context else 0
    if civic_lifestyle_policy and not civic_market_override:
        source_penalty -= 18
    elif civic_lifestyle_policy and civic_market_override:
        source_penalty -= 10
    advice_penalty = -12 if any(pattern.search(text) for pattern in INVESTMENT_ADVICE_PATTERNS) else 0
    score = market_linkage * 0.40 + breadth * 0.35 + magnitude * 0.15 + time_sensitivity * 0.10 + source_penalty + advice_penalty
    return {
        'marketLinkage': round(market_linkage, 1),
        'breadth': round(breadth, 1),
        'magnitude': round(magnitude, 1),
        'timeSensitivity': round(time_sensitivity, 1),
        'sourceQualityPenalty': source_penalty,
        'investmentAdvicePenalty': advice_penalty,
        'marketImpactScore': round(max(0.0, min(100.0, score)), 1),
        'hasListedCompanyContext': has_listed_company_context,
        'hasBellwetherCompanyContext': has_bellwether_context,
        'singleBrandEvent': single_brand_event,
        'civicLifestylePolicy': civic_lifestyle_policy,
        'civicPolicyMarketOverride': civic_market_override,
        'localWelfareDonation': local_welfare_donation,
        'isolatedCompanyEnforcement': isolated_enforcement,
    }

ENGLISH_HEADLINE_PATTERNS = [
    (re.compile(r'^How\s+(.+?)\s+Pays\s+Friday\s+Income\s+on\s+the\s+S&P\s+500\s+With\s+a\s+0DTE\s+Covered\s+Call\s+Strategy$', re.I), r'\1, 0DTE 커버드콜 전략으로 S&P500 금요일 인컴을 지급한다는 기사'),
    (re.compile(r'^Prediction:\s*This\s+Unstoppable\s+(.+?)\s+Could\s+Crush\s+the\s+S&P\s+500\s+Over\s+the\s+Next\s+10\s+Years$', re.I), r'전망: 강세를 보이는 \1가 향후 10년 S&P500을 앞설 수 있다는 분석'),
    (re.compile(r'^Prediction:\s*(.+?)\s+Could\s+Crush\s+the\s+S&P\s+500\s+Over\s+the\s+Next\s+10\s+Years$', re.I), r'전망: \1가 향후 10년 S&P500을 앞설 수 있다는 분석'),
    (re.compile(r'^(.+?)\s+vs\.\s+(.+?):\s+Which\s+(.+?)\s+Is\s+the\s+Smarter\s+(.+?)\?$', re.I), r'\1와 \2 비교: 어느 \3이 더 나은 \4일까?'),
    (re.compile(r'^(.+?)\s+vs\.\s+(.+?):\s+Does\s+(.+?)\s+Beat\s+(.+?)\?$', re.I), r'\1와 \2 비교: \3이 \4을 앞설까?'),
    (re.compile(r'^Buckle Up:\s*(.+?)\s+Volatility\s+Incoming!?$', re.I), r'주의: \1 변동성 확대 가능성'),
    (re.compile(r'^(.+?)\s+ETF\s+Had\s+the\s+Greatest\s+5-Year\s+Return\s+of\s+All\s+Major\s+Stock\s+Market\s+ETFs\.\s+Should\s+You\s+Actually\s+Buy\s+These\s+Stocks\s+Instead\?$', re.I), r'최근 5년 수익률 상위 \1 ETF 관련 주식 매수 권유성 헤드라인'),
]

ENGLISH_TO_KOREAN_GLOSSARY = [
    ('Stock Market', '주식시장'),
    ('Major Stock Market', '주요 증시'),
    ('Semiconductor ETF', '반도체 ETF'),
    ('Semiconductor', '반도체'),
    ('Equal Weight', '동일가중'),
    ('Cap-Weighted', '시가총액가중'),
    ('Cap Weighted', '시가총액가중'),
    ('Capital Gains', '양도차익'),
    ('Cap Gains', '양도차익'),
    ('Tax-Free', '비과세'),
    ('S&P 500', 'S&P500'),
    ('Nasdaq', '나스닥'),
    ('Portfolio', '포트폴리오'),
    ('Volatility', '변동성'),
    ('Repositioning', '포지션 재조정'),
    ('Incoming', '다가오는'),
    ('Smarter', '더 나은'),
    ('Chip Bet', '반도체 선택'),
    ('ETF', 'ETF'),
    ('Stocks', '주식'),
    ('Market', '시장'),
    ('Wall Street', '월가'),
    ('Strategist', '전략가'),
    ('SpaceX', '스페이스X'),
    ('AI', 'AI'),
]


def hormuz_transit_reopening_signal(text: str) -> bool:
    transport = r'(shipping\s+traffic|traffic|transit|vessels?|tankers?|ships?|선박|통행|운항)'
    reopen = r'(pick(?:s|ed|ing)?\s+up|increase(?:s|d|ing)?|rise(?:s|n)?\s+again|resume(?:s|d|ing)?|reopen(?:s|ed|ing)?|recover(?:s|ed|ing)?|return(?:s|ed|ing)?|재개|회복|증가|늘)'
    route = r'(hormuz|strait|호르무즈|해협)'
    return bool(re.search(
        route + r'.{0,56}' + transport + r'.{0,56}' + reopen + r'|'
        + transport + r'.{0,56}' + route + r'.{0,56}' + reopen + r'|'
        + transport + r'.{0,56}' + reopen + r'.{0,56}' + route + r'|'
        + reopen + r'.{0,56}' + transport + r'.{0,56}' + route,
        text,
        re.I,
    ))


FORCED_ENGLISH_HEADLINE_TRANSLATIONS = [
    (re.compile(r'spx:\s*s&p\s*500\s+drops?\s+0\.2%.*ai\s+worries.*not\s+for\s+meta', re.I), 'AI 우려 재부각에 S&P500 0.2% 하락, 메타는 예외'),
    (re.compile(r's&p\s*500.*nasdaq\s+futures?\s+climb.*dow\s+futures?\s+fall.*jobs\s+report', re.I), '고용지표 앞두고 S&P500·나스닥 선물 상승, 다우 선물 하락'),
    (re.compile(r'strait\s+of\s+hormuz\s+tanker\s+traffic\s+erodes\s+further.*oil\s+prices?\s+rise', re.I), '호르무즈 해협 유조선 통행 더 감소, 유가 상승'),
    (re.compile(r'short[-\s]?term\s+capital\s+rotation.*cooling\s+inflation.*mid[-\s]?game\s+battle.*ai\s+rally', re.I), '물가 둔화 속 단기 자금 순환, AI 랠리 향방 주목'),
    (re.compile(r'us\s+futures?\s+edge\s+lower.*chip\s+stock\s+weakness.*iran\s+tensions', re.I), '반도체주 약세·이란 긴장에 미국 지수 선물 하락'),
    (re.compile(r'us\s+stock\s+market\s+today.*dow\s+jones\s+rises.*s&p\s*500\s+and\s+nasdaq\s+fall.*chip\s+stocks?\s+slide.*ai\s+jitters', re.I), '다우 상승, S&P500·나스닥 하락…AI 불안에 반도체주 약세'),
    (re.compile(r's&p\s*500.*nasdaq.*dow\s+futures?\s+edge\s+higher.*fed\s+rate\s+decision', re.I), 'S&P500·나스닥·다우 선물 상승, 연준 금리 결정 대기'),
    (re.compile(r'us\s+pre[-\s]?market.*nasdaq\s+futures?\s+rebound\s+over\s+100\s+points.*micron\s+rises?\s+over\s+4%.*semiconductor\s+sector\s+rallies.*gold\s+falls?\s+below\s+\$?4,?100', re.I), '나스닥 선물 100포인트 넘게 반등, 마이크론 4% 넘게 상승·반도체 강세, 금값 4,100달러 아래'),
    (re.compile(r'dow\s+jones\s+us\s+stock\s+market\s+today.*dow\s+jumps\s+0\.23%.*oil\s+prices?\s+surge.*tech\s+shares?\s+retreat', re.I), '다우 0.23% 상승, 유가 급등·기술주 하락으로 신호 엇갈림'),
    (re.compile(r'why\s+is\s+us\s+stock\s+market\s+up\s+today.*dow\s+jones.*nasdaq.*s&p\s*500\s+edge\s+higher.*ai\s+chips?.*inflation\s+rally.*fed\s+rate\s+hike', re.I), '다우·나스닥·S&P500 상승, AI칩 강세 속 물가·금리 인상 부담'),
    (re.compile(r'asian\s+shares?\s+mostly\s+decline.*south\s+korea.?s\s+kospi\s+down\s+6\.6%.*oil\s+prices?\s+slip', re.I), '아시아 증시 대체로 하락, 코스피 6.6% 하락·유가도 하락'),
    (re.compile(r'u\.?s\.?\s+stocks?\s+rise\s+within\s+0\.5%\s+of\s+their\s+record.*oil\s+prices?\s+keep\s+climbing', re.I), '유가 상승 속 미국 증시, 사상 최고치 0.5% 이내로 상승'),
    (re.compile(r'dallas\s+fed\s+president\s+logan\s+calls?\s+for.*modestly.*higher\s+interest\s+rates?', re.I), '로건 댈러스 연은 총재, 소폭 금리 인상 필요 주장'),
    (re.compile(r'maker\s+of\s+drone\s+boats?.*iran\s+war.*open\s+new\s+texas\s+shipyard', re.I), '이란전에 쓰인 무인 보트 제조사, 텍사스에 새 조선소 건설'),
    (re.compile(r'us\s+markets\s+today.*dow.*s&p\s*500.*nasdaq\s+futures\s+indicate\s+mixed\s+open.*tsmc.*netflix.*earnings', re.I), '다우·S&P500·나스닥 선물 혼조, TSMC·넷플릭스 실적 주목'),
    (re.compile(r's&p\s*500\s+and\s+nasdaq\s+stuck.*market\s+rotation.*magnificent\s+seven.*chip\s+stocks', re.I), '매그니피센트7·반도체주 순환매 속 S&P500·나스닥 정체'),
    (re.compile(r's&p\s*500\s+forecast.*spx\s+struggles.*ai\s+jitters.*resilient\s+retail\s+sales', re.I), '소매판매 호조에도 AI 불안으로 S&P500 약세'),
    (re.compile(r'exchange[-\s]?traded\s+funds\s+lower.*equity\s+futures\s+mixed.*pre[-\s]?bell.*semiconductor\s+stock\s+weakness', re.I), '미국 주식 ETF 하락, 반도체 약세 속 개장 전 지수 선물 혼조'),
    (re.compile(r'why\s+is\s+us\s+stock\s+market\s+up\s+today.*dow\s+jones.*nasdaq.*s&p\s*500\s+edge\s+higher.*apple.*paypal.*intel.*micron\s+sinks?.*us[-\s]?iran', re.I), '미·이란 긴장 속 다우·나스닥·S&P500 상승, 애플·페이팔 강세와 인텔·마이크론 약세'),
    (re.compile(r'fed\s+chairman\s+kevin\s+warsh.*testimony.*senate\s+banking\s+committee.*economy.*interest\s+rates', re.I), '워시 연준 의장, 상원 청문회서 경제·금리 입장 제시'),
    (re.compile(r'dow\s+futures\s+climb.*s&p\s*500\s+futures\s+slip.*nasdaq\s+futures\s+drop.*tsmc.*netflix', re.I), '다우 선물 상승, S&P500·나스닥 선물은 TSMC·넷플릭스 실적 앞두고 하락'),
    (re.compile(r'oil\s+is\s+facing\s+a\s+supply\s+crunch.*war\s+in\s+iran.*only\s+problem', re.I), '이란 전쟁 외 공급 문제도 겹치며 원유 공급 부족 우려'),
    (re.compile(r'oil\s+prices?\s+tick\s+higher.*u\.?s\.?\s+reinstates\s+iran\s+blockade', re.I), '미국의 이란 봉쇄 재개에 유가 소폭 상승'),
    (re.compile(r'nasdaq\s+futures\s+lag.*global\s+chip\s+weakness', re.I), '세계 반도체 약세에 나스닥 선물 부진'),
    (re.compile(r'nasdaq\s+rises?\s+0\.62%.*philadelphia\s+semiconductor\s+index\s+falls?\s+over\s+2%', re.I), '나스닥 0.62% 상승, 필라델피아 반도체지수는 2% 넘게 하락'),
    (re.compile(r'dow\s+jones.*nasdaq.*s&p\s*500\s+rises?.*paypal\s+soars?.*gold\s*&\s*silver\s+fall', re.I), '페이팔 급등에 다우·나스닥·S&P500 상승, 금·은은 하락'),
    (re.compile(r'new\s+york\s+fed\s+president\s+williams.*inflation\s+has\s+peaked.*rates?.*well\s+positioned', re.I), '윌리엄스 뉴욕 연은 총재, 물가 정점 지났고 금리는 적절한 수준'),
    (re.compile(r'oil\s+prices?\s+surge\s+5%.*stocks?\s+tumble.*trump\s+says\s+iran\s+ceasefire\s+is.*over', re.I), '유가 급등과 이란 휴전 불안은 미국 지수 부담'),
    (re.compile(r'indigo\s+shares?\s+fall.*spicejet\s+down.*trump.*iran\s+ceasefire\s+remarks?', re.I), '이란 휴전 발언 뒤 항공주 하락은 중동 리스크 재평가 신호'),
    (re.compile(r'kevin\s+warsh\s+plans?\s+to\s+stop\s+scripting\s+the\s+fed.{0,80}wild\s+ride\s+for\s+traders?', re.I), '연준 인사 발언은 금리 변동성 부담'),
    (re.compile(r'july\s+rate\s+hike\s+from\s+the\s+fed.*odds\s+are\s+rising', re.I), '연준 7월 금리 인상 가능성이 커졌다는 분석'),
    (re.compile(r'tech\s+rebound\s+lifts\s+dow\s+to\s+record.*oil\s+prices?\s+edge\s+up', re.I), '미국 지수는 반등했지만 유가도 올라 신호 엇갈림'),
    (re.compile(r'this\s+strategist\s+sees\s+the\s+s&p\s*500\s+hitting\s+8,?500.*one\s+thing\s+changed\s+her\s+mind', re.I), 'S&P500 8,500 전망은 지수 기대 재평가'),
    (re.compile(r'nasdaq\s*100\s+forecast.*ndx\s+falls?.*ai\s+chip\s+worries.*spacex\s+joins\s+the\s+index', re.I), 'AI 칩 우려와 스페이스X 편입은 나스닥100 부담'),
    (re.compile(r'central\s+bank\s+of\s+central\s+banks\s+warns\s+ai\s+frenzy\s+could\s+trigger\s+stock[-\s]?market\s+slump\s+and\s+jeopardize\s+economy', re.I), 'AI 과열이 주식시장 급락과 경기 부담을 부를 수 있다는 중앙은행권 경고'),
    (re.compile(r'forget\s+ai\s+software.*autonomous\s+weapons', re.I), 'AI 소프트웨어보다 자율무기 투자에 자금이 몰린다는 분석'),
    (re.compile(r'us\s+markets\s+plunge.*dow\s+jones.*s&p\s*500.*nasdaq.*iran.*risk-off', re.I), '이란 위협에 위험회피 확산, 다우·S&P500·나스닥 급락'),
    (re.compile(r'wall\s+street\s+dips?\s+amid\s+rising\s+us[-\s]?iran\s+tensions?', re.I), '미·이란 긴장 고조에 미국 증시 약세 부담'),
    (re.compile(r'first\s+trillion-dollar\s+etf.*elon\s+musk', re.I), '첫 1조달러 ETF가 시장 관심을 독점한다는 분석'),
    (re.compile(r'catastrophe\s+bonds.*uncorrelated.*macroeconomic\s+uncertainty', re.I), '거시 불확실성 속 비상관 자산으로 주목받는 재해채권'),
    (re.compile(r'xdte.*friday\s+income.*s&p\s*500.*0dte\s+covered\s+call', re.I), 'XDTE가 S&P500 0DTE 커버드콜로 주간 인컴을 지급하는 방식'),
    (re.compile(r's&p\s*500\s+lost\s+40%.*real\s+terms', re.I), 'S&P500이 실질 기준 장기 부진을 겪을 수 있다는 경고'),
    (re.compile(r'sp500\s+climbs.*futures\s+rise.*yields\s+ease', re.I), '선물 상승과 금리 완화에 S&P500이 상승 시도'),
    (re.compile(r's&p\s*500\s+selloff.*inflation\s+risk.*equity\s+multiples', re.I), '인플레이션 위험이 주가 밸류에이션을 누른다는 분석'),
    (re.compile(r'marvell.*join\s+s&p\s*500', re.I), '마벨, S&P500 지수 편입 예정'),
    (re.compile(r'2x\s+super\s+micro\s+etf.*soared', re.I), '2배 슈퍼마이크로 ETF가 단기간 급등'),
    (re.compile(r'buy\s+everything\s+ai.*aiq', re.I), 'AI 투자 열기는 기술주 쏠림을 보여주는 참고 신호'),
    (re.compile(r'energy\s+stocks\s+are\s+back.*iye', re.I), '에너지주 반등에 IYE ETF 강세'),
    (re.compile(r'tech\s+frenzy.*mgk\s+dip', re.I), '대형 기술주 조정 매수세가 이어진다는 분석'),
    (re.compile(r'equity\s+futures\s+higher.*us\s+attacks\s+on\s+iran', re.I), '이란 관련 긴장 속 미국 주가지수 선물 상승'),
    (re.compile(r'tech\s+rebound\s+lifts\s+wall\s+street.*asia.*europe', re.I), '기술주 반등에 미국 증시 선물 강세, 아시아 혼조·유럽 상승'),
    (re.compile(r'nasdaq.*s&p\s*500\s+futures\s+catch\s+breath.*fed\s+decision', re.I), '연준 결정 앞두고 미국 지수 선물이 숨 고르는 흐름'),
    (re.compile(r's&p\s*500.*nasdaq.*dow.*end\s+higher.*trump\s+signals\s+iran\s+deal', re.I), '트럼프가 이란 합의를 시사하자 S&P500·나스닥·다우 상승 마감'),
    (re.compile(r'us\s+stock\s+market\s+today.*dow\s+jumps.*s&p\s*500.*nasdaq\s+rebound', re.I), '다우 상승, S&P500·나스닥 반등 — 반도체주 회복세'),
    (re.compile(r'us\s+stock\s+market\s+today.*wall\s+street\s+rebounds.*oil\s+slides.*s&p\s*500.*nasdaq\s+rise', re.I), '유가 하락과 이란 긴장 완화 속 S&P500·나스닥 반등'),
    (re.compile(r'nasdaq.*s&p\s*500.*dow\s+futures\s+mixed.*iran.*escalation.*lifts?\s+oil\s+prices?', re.I), '이란·중동 긴장에 유가 상승 부담, 미국 지수 선물은 혼조'),
    (re.compile(r'oil\s+prices?\s+rise.*stock\s+futures\s+inch\s+higher.*iran.*airstrikes?', re.I), '미·이란 공방에 유가 상승 부담, 지수 선물은 소폭 상승'),
    (re.compile(r'top\s+brokers\s+lift\s+s&p\s*500\s+targets.*forecast\s+gains', re.I), '브로커들이 S&P500 목표치를 상향한 전망성 기사'),
    (re.compile(r'reduce\s+reliance\s+on\s+strait\s+of\s+hormuz', re.I), '호르무즈 의존도 축소 논의는 에너지 공급망 부담을 낮출 수 있음'),
    (re.compile(r'u\.s\.\s+and\s+iran\s+begin\s+peace\s+talks.*strait\s+of\s+hormuz', re.I), '미·이란 대화는 호르무즈 불확실성과 유가 부담을 낮출 수 있음'),
    (re.compile(r'oil\s+rises\s+amid\s+uncertainty\s+over\s+strait\s+of\s+hormuz', re.I), '호르무즈 불확실성은 국제유가와 물가 부담을 키움'),
    (re.compile(r'markets\s+feel\s+relief.*us\s+and\s+iran\s+agree\s+to\s+a\s+ceasefire.*violent', re.I), '휴전 합의에도 미·이란 충돌 불안은 시장 부담'),
    (re.compile(r'shares\s+to\s+open\s+higher\s+despite\s+renewed\s+us[-\s]?iran\s+tensions', re.I), '미·이란 긴장에도 증시는 상승 출발 예상'),
    (re.compile(r'while\s+the\s+world\s+scrambles\s+for\s+oil.*china\s+sits\s+on\s+full\s+tanks', re.I), '중국 원유 재고는 글로벌 유가 부담을 덜 수 있는 완화 신호'),
    (re.compile(r'mines,\s+logistics\s+and\s+deep\s+uncertainty\s+threaten\s+a\s+middle\s+east\s+oil\s+rebound', re.I), '물류·불확실성은 중동 원유 공급 회복을 늦추는 부담 신호'),
    (re.compile(r'iran\s+war\s+gets\s+hot\s+again.*trump.*iran.*oil', re.I), '이란 전쟁 긴장 재고조는 원유 리스크 부담'),
    (re.compile(r'ai\s+surge.*asian\s+stocks.*records.*iran\s+war.*oil\s+shock', re.I), 'AI 강세 속에도 이란 전쟁·유가 충격 부담 남음'),
    (re.compile(r'exchange-traded\s+funds\s+rise.*us\s+equities\s+advance', re.I), '미국 증시 상승에 ETF 전반 강세'),
    (re.compile(r'stocks\s+supported\s+by\s+a\s+rebound\s+in\s+chipmakers\s+and\s+ai\s+stocks', re.I), '반도체·AI주 반등이 증시를 지지'),
]


def source_index_direction(text: str) -> str | None:
    subject = r'(shares?|stocks?|markets?|indices|index|s&p\s*500|sp500|nasdaq|dow|kospi|kosdaq|증시|지수|코스피|코스닥|나스닥|다우|주가)'
    down = (r'(decline|declines|declined|fall|falls|falling|drop|drops|slip|slips|lower|tumble|plunge|하락|급락|약세|폭락|'
            r'correction\s+territory|bear\s+market|\brout\b|erasedgains|조정\s*국면|상승분\s*(?:전부\s*|전액\s*)?반납)')
    up = r'(rise|rises|rising|gain|gains|higher|climb|climbs|rally|rebound|상승|급등|강세|반등)'
    # QA 2026-11-22: "wiped out all its year-to-date gains" is a fall; the word "gains" in it is not a rise.
    text = re.sub(r'\bgains?\s+(?:are\s+|were\s+|have\s+been\s+)?(?:erased|wiped(?:\s+out)?|vanish\w*|evaporat\w*|gone)\b|'
                  r'\b(?:erase[sd]?|wipe[sd]?\s+out|gives?\s+back|gave\s+back)\s+(?:[\w-]+\s+){0,4}gains?\b', 'erasedgains', text, flags=re.I)
    text = re.sub(r'상승분\s*(?:전부\s*|전액\s*)?반납', '상승분반납 하락', text)
    if re.search(subject + r'.{0,56}' + down + r'|' + down + r'.{0,56}' + subject, text, re.I):
        return 'negative'
    if re.search(subject + r'.{0,56}' + up + r'|' + up + r'.{0,56}' + subject, text, re.I):
        return 'positive'
    return None


OIL_DOWN_SOURCE = re.compile(
    r'\b(?:soft\w*|lower|weak\w*|cheap\w*|falling|declining)\s+(?:(?:brent|wti|global|world|crude)\s+)?(?:oil|crude)\b|'
    r'\b(?:oil|crude)\s+(?:prices?\s+)?(?:fall\w*|fell|drop\w*|eas\w+|slid\w*|slide\w*|declin\w*|slump\w*|retreat\w*|tumbl\w*|plung\w*|sink\w*|sank|lower|soft\w*)\b',
    re.I,
)
OIL_UP_SOURCE = re.compile(
    r'\b(?:higher|rising|surging|soaring|elevated)\s+(?:(?:brent|wti|global|world|crude)\s+)?(?:oil|crude)\b|'
    r'\b(?:oil|crude)\s+(?:prices?\s+)?(?:rise\w*|rose|jump\w*|surg\w*|climb\w*|gain\w*|spik\w*|soar\w*|rall\w*|higher)\b',
    re.I,
)
NEGATED_ATTACK_SOURCE = re.compile(r'\b(?:foil\w*|thwart\w*|avert\w*|prevent\w*|intercept\w*|den(?:y|ies|ied)|false\s+reports?|no\s+attack)\b', re.I)
EARNINGS_SOURCE = re.compile(r'\b(?:profits?|earnings|revenue|net\s+income|quarterly\s+results?)\b', re.I)
INFLATION_SOURCE = re.compile(r'\b(?:inflation|cpi|pce|prices?|costs?|deflation)\b', re.I)
US_SOURCE = re.compile(r'\b(?:u\.?s\.?|us|usa|america\w*|fed|federal\s+reserve|wall\s+street|dow|nasdaq|s&p|treasur\w*|washington)\b', re.I)
NON_US_PLACE = re.compile(
    r'\b(?:india\w*|vietnam\w*|china|chinese|japan\w*|indonesia\w*|philippin\w*|thai\w*|malaysia\w*|pakistan\w*|'
    r'bangladesh\w*|turk\w*|egypt\w*|nigeria\w*|kenya\w*|south\s+africa\w*|brazil\w*|mexic\w*|argentin\w*|'
    r'canad\w*|austral\w*|britain|british|uk|euro\w*|german\w*|france|french|korea\w*|sri\s+lanka\w*)\b',
    re.I,
)
BYLINE_PROMO_SOURCE = re.compile(
    r'^[A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,2}:\s+(?:The\s+)?(?:[A-Z][\w&.-]*\s+){1,3}(?:Institute|Foundation|Academy|Group|Capital|Advisors?|Wealth)\b'
)


def translation_preserves_source_facts(source: str, translated: str, source_name: str = '') -> bool:
    """A generated Korean line may summarize, never reverse or relocate, the source."""
    if not translation_keeps_direction_place_and_event(source, translated, source_name):
        return False
    source_direction = source_index_direction(source)
    translated_direction = source_index_direction(translated)
    if source_direction and translated_direction != source_direction:
        return False
    source_rate_direction = re.search(
        r'\b(interest\s+rates?|fed\s+rate|rates?)\b.{0,28}(higher|rise|rises|rising|hike)|'
        r'(higher|rise|rises|rising|hike).{0,28}\b(interest\s+rates?|fed\s+rate|rates?)\b',
        source,
        re.I,
    )
    if source_rate_direction and not re.search(r'(금리).{0,24}(인상|상승|높|올)|(인상|상승|높|올).{0,24}(금리)', translated, re.I):
        return False
    source_percentages = re.findall(r'\d+(?:\.\d+)?%', source)
    if source_percentages and any(value not in translated for value in source_percentages):
        return False
    if re.search(r'(이란|중동|호르무즈)', translated, re.I) and not re.search(r'(iran|middle\s*east|hormuz|war|tension)', source, re.I):
        return False
    if re.search(r'(발언|말했|주장)', translated, re.I) and not re.search(r'(says?|said|speech|comments?|calls?\s+for|remarks?|testimony|warns?|pledges?|plans?)', source, re.I):
        return False
    if re.search(r'(tanker|ship|vessel)\s+traffic.{0,32}(erodes?|falls?|declines?|drops?)', source, re.I):
        if not re.search(r'(유조선|선박).{0,24}(통행|운항).{0,24}(감소|하락|줄)|(통행|운항).{0,24}(감소|하락|줄)', translated, re.I):
            return False
    return True

def translation_keeps_direction_place_and_event(source: str, translated: str, source_name: str = '') -> bool:
    if BYLINE_PROMO_SOURCE.search(source or ''):
        # "Name Surname: The X Institute on ..." is a column or promotion, not a market event.
        return False
    oil_down = bool(OIL_DOWN_SOURCE.search(source)) and not OIL_UP_SOURCE.search(source)
    oil_up = bool(OIL_UP_SOURCE.search(source)) and not OIL_DOWN_SOURCE.search(source)
    if oil_down and re.search(r'유가.{0,6}(상승|급등|올라|오름)|유가도\s*올', translated):
        return False
    if oil_up and re.search(r'유가.{0,6}(하락|급락|내려|완화)', translated):
        return False
    if NEGATED_ATTACK_SOURCE.search(source) and re.search(r'공격\s*소식|피격|공격.{0,4}발생', translated):
        return False
    if EARNINGS_SOURCE.search(source) and re.search(r'공격\s*소식|공급\s*차질', translated) and not re.search(r'이익|실적|순익|매출', translated):
        return False
    # Oil and fuel moves may be summarized as a cost/inflation burden; anything else needs a price source.
    if '물가' in translated and not INFLATION_SOURCE.search(source) and not re.search(r'\b(?:oil|crude|fuel|gasoline|diesel|energy|opec)\b', source, re.I):
        return False
    if '미국' in translated and not US_SOURCE.search(source):
        if NON_US_PLACE.search(source) or NON_US_PLACE.search(source_name or '') or re.search(r'\.(?:vn|in|pk|ph|bd|ng|ke|tr)\b', source_name or '', re.I):
            return False
    return True


MARKET_RELEVANCE_RULES = [
    {
        'category': 'central_bank',
        'label': '중앙은행',
        'keywords': ['fed', 'fomc', '연준', '한국은행', '기준금리', '금리', 'treasury', 'yield'],
        'tags': ['금리'],
        'target': 'bridge',
        'relatedFactors': ['macro'],
        'why': '금리가 높아지면 돈 빌리는 부담이 커져 주식에는 부담이 됩니다. 그래서 금리 뉴스는 미국·한국 온도에 같이 영향을 줍니다.',
    },
    {
        'category': 'macro',
        'label': '매크로',
        'keywords': ['cpi', 'pce', '고용', '실업', 'gdp', 'pmi', '환율', '원달러', '원/달러', '달러', 'dollar', '유가', 'wti', 'oil'],
        'tags': ['매크로'],
        'target': 'bridge',
        'relatedFactors': ['macro'],
        'why': '환율·물가·고용·유가는 돈의 흐름과 기업 비용을 바꿉니다. 숫자가 크게 바뀌면 시장 분위기도 흔들릴 수 있어요.',
    },
    {
        'category': 'market_event',
        'label': '시장이벤트',
        'keywords': ['코스피', 'kospi', '코스닥', 'kosdaq', '나스닥', 'nasdaq', 'dow jones', 's&p', 'sp500', 's&p500', 'vix', '급락', '폭락', '급등', '반등', '상승', '하락', '순매수', '순매도', 'sidecar', '서킷브레이커'],
        'tags': ['지수'],
        'target': 'market',
        'relatedFactors': ['indices', 'news'],
        'why': '대표 지수와 외국인 수급은 시장이 실제로 오르는지 밀리는지 보여주는 직접 신호입니다.',
    },
    {
        'category': 'semiconductor_bridge',
        'label': '반도체',
        'keywords': ['반도체', 'semiconductor', 'chip', 'chips', 'hbm', 'ai', 'soxx', 'smh', '엔비디아', 'nvidia', '마이크론', 'micron', '인텔', 'intel', 'amd', '삼성전자', '하이닉스'],
        'tags': ['반도체'],
        'target': 'bridge',
        'relatedFactors': ['indices', 'news'],
        'why': '반도체는 미국 기술주와 한국 대표주를 잇는 업종입니다. 이쪽 뉴스는 두 시장 온도 차이를 설명할 때 씁니다.',
    },
    {
        'category': 'bellwether_company',
        'label': '대표기업',
        'keywords': ['엔비디아', 'nvidia', 'nvda', '애플', 'apple', 'aapl', '마이크로소프트', 'microsoft', 'msft', '구글', 'alphabet', 'google', '아마존', 'amazon', 'meta', '메타', '테슬라', 'tesla', '브로드컴', 'broadcom', '마이크론', 'micron', '인텔', 'intel', 'tsmc', 'amd', '삼성전자', '하이닉스'],
        'tags': ['대표기업'],
        'target': 'bridge',
        'relatedFactors': ['indices', 'news'],
        'why': '지수 비중이 큰 대표기업 뉴스는 개별 종목 판단이 아니라 지수·섹터 온도에 번질 수 있는 단서로 봅니다.',
    },
    {
        'category': 'geopolitics_supply',
        'label': '정책·공급망',
        'keywords': ['관세', '수출규제', '중동', '이란', '휴전', '종전', '합의', '전쟁', '제재', '공급망', '에너지', '원유', 'iran', 'ceasefire', 'truce', 'war risk', 'airstrike', 'escalation', 'hormuz', 'middle east', 'strait'],
        'tags': ['정책', '공급망'],
        'target': 'global',
        'relatedFactors': ['macro', 'news'],
        'why': '전쟁·제재·공급 문제는 유가와 기업 비용을 바꿉니다. 그래서 시장 분위기가 갑자기 조심스러워질 수 있습니다.',
    },
]


def is_local_non_oil_infrastructure(text: str) -> bool:
    """A heating/water/data pipe is not evidence of an oil supply incident."""
    local_pipe = re.search(
        r'\b(?:heating|district\s+heating|water|sewage|data|software)\s+pipelines?\b|'
        r'난방관|상수도관|하수도관|데이터\s*파이프라인', text, re.I,
    )
    # Utility identity and pipe name may be separated in the original headline
    # (for example, drinking water ... Krishna pipeline shutdown).
    water_utility_pipe = (
        re.search(r'\b(?:(?:drinking|potable|municipal|tap)[\s-]+water|waste[\s-]*water)\b', text, re.I)
        and re.search(r'\bpipelines?\b', text, re.I)
    )
    # QA 2026-11-22: "Kalyan-Dombivli Water Crisis: 24-Hour MIDC Shutdown …, Residents Blame Tanker Lobby" read
    # '원유 공급 가동 중단 소식' from shutdown + tanker. Water tankers and a water cut are a town's water supply.
    water_supply_story = re.search(r'\bwater\s+(?:crisis|shortages?|supply|cuts?|tankers?|outages?)\b|단수|급수\s*(?:중단|차질)', text, re.I)
    explicit_market = re.search(
        r'원유|송유관|유가|정유|유전|\b(?:oil|crude|refiner\w*|oilfield|lng)\b|'
        r'natural\s+gas|천연가스|전국\s*공급|national\s+supply|wholesale|수출|exports?|'
        r'\b(?:global|international|european)\s+(?:gas|energy|supply)|\bgas\s+(?:prices?|futures?)\b|가스\s*(?:가격|선물)', text, re.I,
    )
    return bool((local_pipe or water_utility_pipe or water_supply_story) and not explicit_market) or local_gas_utility_incident(text)


def local_gas_utility_incident(text: str) -> bool:
    """QA 2026-11-21 N7: "Elizabethtown residents no longer need to conserve natural gas after pipeline
    damage" is a town's gas service, not an oil supply incident. Residents/customers/conserve/leak/service
    words with no oil, export or national-market word mark a local utility story."""
    local = re.search(
        r'\b(?:residents?|customers?|households?|neighbou?rhoods?|townships?|county|city|village|'
        r'conserve|gas\s+leaks?|service\s+(?:restored|outage)|boil\s+water)\b|주민|가구|도시가스|가스\s*누출|공급\s*재개',
        text, re.I)
    gas_pipe = re.search(r'\b(?:natural\s+)?gas\b.{0,60}\bpipelines?\b|\bpipelines?\b.{0,60}\b(?:natural\s+)?gas\b|가스관', text, re.I)
    market = re.search(
        r'원유|송유관|유가|정유|유전|\b(?:oil|crude|refiner\w*|oilfield|lng|exports?|wholesale|prices?|futures?)\b|'
        r'national\s+supply|전국\s*공급|수출|가스\s*(?:가격|선물)|\b(?:europe|european|global)\b', text, re.I)
    return bool(local and gas_pipe and not market)


def is_energy_supply_headline(text: str) -> bool:
    if is_local_non_oil_infrastructure(text):
        return False
    return bool(re.search(r'유가|원유|송유관|정유시설|유전|유조선|oil|crude|pipeline|refiner|oilfield|\btankers?\b', text, re.I)
                or re.search(r'(?:호르무즈|hormuz).{0,40}(?:통항|해협|선박|피격|공격|봉쇄|vessel|ship|attack|blockade)|(?:통항|선박|피격|공격|봉쇄|vessel|ship|attack|blockade).{0,40}(?:호르무즈|hormuz)', text, re.I))


def energy_supply_state(headline: str) -> str:
    text = headline.lower()
    energy = is_energy_supply_headline(text)
    if not energy:
        return 'unknown'
    states = []
    for clause in re.split(r'에도|지만|반면|\bbut\b|\bwhile\b|\bhowever\b|\bas\b|[;…]', re.sub(r'struck\s+a\s+deal', 'agreement', text)):
        # Plan S4: holding off / calling off an attack is de-escalation, not a disruption.
        denied = re.search(
            r'사실무근|부인|오보|공격.{0,8}없|차질.{0,8}없|den(?:y|ies|ied)|no\s+(?:attack|disruption)|'
            r'(?:공격|타격|보복|공습).{0,8}(?:자제|보류|연기|철회|유예|중단\s*시사)|'
            r'(?:holds?|held)\s+off|refrain(?:s|ed)?|call(?:s|ed)?\s+off|cease-?fire|휴전',
            clause,
        )
        recovery_in_progress = re.search(
            r'복구(?:\s*작업)?\s*(?:중|진행\s*중|예정|시도)|'
            r'정상화\s*(?:중|진행\s*중|예정|시도)|'
            r'(?:재가동|수송\s*회복|운송\s*회복)\s*(?:중|예정|시도|기대|가능|계획|전망)|'
            r'(?:recovery|restoration)\s*(?:work\s*)?(?:underway|in\s+progress|planned|attempt)|'
            r'(?:attempting|planning)\s+to\s+(?:restore|resume|reopen)',
            clause,
        )
        unconfirmed_recovery = re.search(
            r'(?:복구|정상화|재가동|수송\s*회복|운송\s*회복|가동\s*재개|공급\s*재개|restored|reopened|resumed)'
            r'.{0,12}(?:불투명|어려움|지연|난항|미완료|불확실|불가|실패|예정|기대|가능|계획|전망|'
            r'하지\s*않|되지\s*않|못|'
            r'uncertain|delayed|delay|not\s+complete|planned)',
            clause,
        )
        partial_recovery = re.search(
            r'일부.{0,12}(?:가동|공급|운영).{0,12}(?:재개|회복)|'
            r'(?:partial|partly).{0,16}(?:operation|supply|flow).{0,16}(?:resume|restore|reopen)',
            clause,
        )
        confirmed_recovery = re.search(
            r'공급\s*차질.{0,12}(완화|해소|진정)|가동\s*재개|공급\s*재개|'
            r'재가동|(?:수송|운송|공급량).{0,12}회복|'
            r'복구\s*(?:완료|마쳐|끝|성공)|정상화\s*(?:완료|마쳐|끝)|봉쇄\s*해제|'
            r'(?:restored|reopened|resumed).{0,12}(?:operation|operations|supply|flow)?|'
            r'repairs?\s+(?:are\s+)?complet(?:e|ed)\b|'
            r'resumes\s+(?:oil\s+)?(?:loadings?|shipments?|exports?|operations?)\b|'
            r'supply\s+disruptions?\s+(?:eases?|easing|ends?|ended|subsides?)\b|'
            r'(?:output|production|exports?)\s+(?:climbs?|rises?|recover(?:s|ed)?|rebounds?)|'
            r'(?:산유량|생산량|수출량).{0,16}회복|'
            r'tankers?\s+(?:pass|passed|transit(?:s|ed)?)\b|통항\s*(?:지속|계속|이어)',
            clause,
        )
        explicit_disruption = re.search(
            r'공급\s*차질|가동\s*중단|생산\s*중단|파손|봉쇄|수출\s*중단|'
            r'supply\s*(?:disruption|outage)|shutdown|shut\s*down|offline|blockade|damage',
            clause,
        )
        attack = re.search(r'피격|공격|attack|struck', clause)
        ongoing_disruption = re.search(
            r'(?:공급\s*차질|가동\s*중단|생산\s*중단|수출\s*중단|피격|공격).{0,12}(?:지속|계속|여전|이어|반복)|'
            r'(?:shutdown|outage|disruption|attacks?).{0,12}(?:continues?|persists?|ongoing)|'
            r'(?:still|remains?).{0,12}(?:offline|closed|disrupted)', clause,
        )
        if denied:
            states.append('denied')
        elif partial_recovery:
            # 일부 재개는 남은 차질 여부가 확정되지 않아 완료 회복으로 보지 않는다.
            states.extend(('active', 'recovery'))
        elif confirmed_recovery and not (recovery_in_progress or unconfirmed_recovery):
            states.append('recovery')
            if ongoing_disruption:
                states.append('active')
        elif explicit_disruption or (attack and not (recovery_in_progress or unconfirmed_recovery)):
            states.append('active')
    if 'active' in states and ('recovery' in states or 'denied' in states):
        return 'mixed'
    return 'active' if 'active' in states else 'recovery' if 'recovery' in states else 'denied' if 'denied' in states else 'unknown'


def energy_supply_recovery_in_progress(headline: str) -> bool:
    """Identify uncompleted recovery language that needs a conservative card tone."""
    if not is_energy_supply_headline(headline):
        return False
    if energy_supply_state(headline) != 'unknown':
        return False
    return bool(re.search(
        r'(?:복구|정상화|재가동|수송\s*회복|운송\s*회복|가동\s*재개|공급\s*재개).{0,12}'
        r'(?:중|진행\s*중|예정|시도|기대|가능|계획|전망|불투명|어려움|지연|난항|미완료|불확실|불가|실패|하지\s*않|되지\s*않|못)|'
        r'(?:recovery|restoration)\s*(?:work\s*)?(?:underway|in\s+progress|planned|attempt)|'
        r'(?:restored|reopened|resumed).{0,12}(?:uncertain|delayed|delay|not\s+complete|planned)|'
        r'(?:attempting|planning)\s+to\s+(?:restore|resume|reopen)',
        headline,
        re.I,
    ))


def energy_supply_risk(headline: str) -> bool:
    return energy_supply_state(headline) == 'active'


def energy_warning_only(headline: str) -> bool:
    """A warning or risk of a disruption, not a reported one (plan S4): shown as a concern, never CRITICAL."""
    return bool(re.search(r'warn(?:s|ed|ing)?\b|risk\s+of|\bmay\b|\bcould\b|threat(?:en)?s?|경고|우려|가능성', headline, re.I)) \
        and not re.search(r'(?:attack(?:ed|s)?|struck|hit)\b|피격|공격(?:받|당|으로|에)', headline, re.I)


def energy_critical(headline: str) -> bool:
    return energy_supply_risk(headline) and not energy_warning_only(headline)


def active_energy_display_key(headline: str) -> str:
    """Deduplicate only typography variants of an active energy headline."""
    # Keep all words, digits, direction markers, and date punctuation intact.
    # This intentionally removes only quotes, whitespace, and ellipses.
    typography_only = re.sub(r'["“”\'‘’…‥]|\s+|\.{3}', '', headline.lower())
    return 'energy-original:' + typography_only


def tanker_incident_key(headline: str, published_at: str | None) -> str | None:
    """Collapse counted reports of one passage incident, never different vessel/date/count/state."""
    text = headline.lower()
    if re.search(r'다른\s*(?:유조선|선박)|별도\s*(?:피격|공격|사건)|새로운\s*(?:피격|공격)|different\s+(?:tanker|vessel)|separate\s+(?:attack|incident)', text):
        return None
    if not (re.search(r'호르무즈|\bhormuz\b', text) and re.search(r'유조선|\btankers?\b', text)
            and re.search(r'피격|공격|attack|struck', text)
            and energy_supply_state(text) == 'active'):
        return None
    period = 'this_month' if re.search(r'이번\s*달|이달|this\s+month', text) else 'last_month' if re.search(r'지난\s*달|last\s+month', text) else None
    match = re.search(r'(\d+)\s*(?:번째|차례|차|회)|(?:이달|이번\s*달).{0,15}(한|두|세|네|다섯|여섯|일곱|여덟|아홉|열)\s*번째', text)
    words = {'한': 1, '두': 2, '세': 3, '네': 4, '다섯': 5, '여섯': 6, '일곱': 7, '여덟': 8, '아홉': 9, '열': 10}
    count = str(match.group(1) or words[match.group(2)]) if match else None
    date = parse_utc(published_at)
    if not period or not count or not date:
        return None
    facts = re.findall(r'\d+(?:[.,]\d+)?(?:\s*[~∼～\-–—]\s*\d+(?:[.,]\d+)?)?\s*(?:%|퍼센트|일|주|개월|배럴|만|억|bpd|barrels?|hours?|days?|weeks?|months?)|\b\d{4}[-/.]\d{1,2}[-/.]\d{1,2}\b|\b\d{1,2}\s*월\s*\d{1,2}\s*일|\b\d{1,2}\s*월', text)
    focus = re.findall(r'사우디|이라크|오만|아랍에미리트|러시아|중국|그리스|영국|미국|이란|saudi|iraq|oman|russia|china|greece|british|american|iran', text)
    vessels = re.findall(r'[“"\'‘]([^”"\'’\n]+)[”"\'’]\s*호|유조선\s*[“"\'‘]([^”"\'’\n]+)[”"\'’]|([^\s“"\'‘]+호)\s*(?:유조선|피격)', text)
    names = sorted(next(v for v in group if v).strip() for group in vessels)
    return '|'.join(['hormuz:tanker:attack', period, count, date.date().isoformat(),
                     ','.join(sorted(re.sub(r'\s+', '', f) for f in facts)), ','.join(sorted(set(focus))), ','.join(names)])


def critical_market_event(headline: str) -> tuple[bool, str | None]:
    text = headline.lower()
    if isolated_company_enforcement(headline) or is_local_non_oil_infrastructure(headline):
        return False, None
    # Physical energy/shipping disruptions are important even without a stock
    # index, a country-specific watchword, or a realized price move.
    infrastructure = re.search(r'송유관|정유시설|유전|원유|항로|해협|유조선|호르무즈|pipeline|refinery|oilfield|shipping lane|strait|crude|tanker|hormuz', text)
    disruption = re.search(r'피격|공격|폭발|가동 중단|공급 차질|봉쇄|수출 중단|attack|struck|outage|shutdown|offline|blockade|supply disruption', text)
    # Keep this intentionally narrow: generic "damage" is not a critical event;
    # it must identify physical pipeline damage.
    pipeline_damage = re.search(
        r'송유관.{0,12}파손|파손.{0,12}송유관|'
        r'pipeline.{0,12}damag(?:e|ed|ing)|damag(?:e|ed|ing).{0,12}pipeline',
        text,
    )
    if infrastructure and (disruption or pipeline_damage):
        return True, 'energy_transport_disruption'
    # A keyword inside an outlook piece ("내년 자동차 판매…핵심은 종전發 유가 하락") is not a breaking event.
    outlook_piece = re.search(r'내년|올해|전망|예상|\b(?:outlook|forecast|next\s+year)\b', headline, re.I)
    if not outlook_piece and any(keyword.lower() in text for keyword in CRITICAL_NEWS_KEYWORDS):
        return True, 'critical_keyword'
    # 2026-12-01: the percent needs a number boundary — "코스피 1.25% 상승" read its last digit as "5%".
    # 2026-12-01: "[뉴욕증시] AI주 반등에도…나스닥 지난달 3.77% 하락" was a top-three large_market_move card on a
    # quiet day. A month's or a week's tally is not today's move.
    if any(pattern.search(headline) for pattern in CRITICAL_MARKET_MOVE_PATTERNS[:2]) \
            and not tally_not_today(headline) and not BIG_MOVE_NOT_TODAY.search(headline):
        return True, 'large_market_move'
    # The 11-24 heavyweight / 1,000-point patterns count only today's move ("falls 1,600 points in two sessions" is not).
    if any(pattern.search(headline) for pattern in CRITICAL_MARKET_MOVE_PATTERNS[2:]) and not BIG_MOVE_NOT_TODAY.search(headline) \
            and not tally_not_today(headline) and not re.search(r'이번\s*주|주간|한\s*주|지난주|누적|연초|이후|만에|이틀|사흘', headline):
        return True, 'large_market_move'
    # 2026-11-24 14:31: KOSPI +7% ("코스피 '젠슨 황 복귀'에 급등...장중 5천 선 회복") was a STANDARD card under three
    # oil stories, because a Korean wire often names no percent. An index named with 급등/폭등/급락/폭락 is
    # today's big move unless it is a worry, a forecast, a question or a multi-day tally.
    if KR_INDEX_STRONG_MOVE.search(headline) and not KR_INDEX_STRONG_MOVE_NOT_EVENT.search(headline) \
            and not tally_not_today(headline):
        return True, 'large_market_move'
    return False, None


# The probe's clock. Live runs use the wall clock; a stored-feed replay (--replay-feed, the news-day
# regression contract) pins it so 24-hour freshness and preview expiry match the day the feed was saved.
_CLOCK_OVERRIDE: datetime | None = None


def current_time() -> datetime:
    return _CLOCK_OVERRIDE if _CLOCK_OVERRIDE is not None else datetime.now(timezone.utc)


def set_clock(now: datetime | None) -> None:
    global _CLOCK_OVERRIDE
    _CLOCK_OVERRIDE = now.astimezone(timezone.utc) if now is not None else None


def utc_now() -> str:
    return current_time().isoformat().replace('+00:00', 'Z')


def utc_in(minutes: int) -> str:
    return (current_time() + timedelta(minutes=max(1, minutes))).isoformat().replace('+00:00', 'Z')


def google_news_url(query: str, *, hl: str = 'ko', gl: str = 'KR', ceid: str = 'KR:ko') -> str:
    params = urllib.parse.urlencode({'q': query, 'hl': hl, 'gl': gl, 'ceid': ceid})
    return f'https://news.google.com/rss/search?{params}'


# 2.0.7 (형 12-13 "①+④"): 구글 뉴스·연합·NYT·MarketWatch·Yahoo·CNBC RSS는 약관상 개인·비상업용이라 끊었다
# (out/growth-advice-20261213/polarmeter-news-license.md). 공개 캐시에는 저작권 부담이 없는 1차 자료만 싣는다.
# - 미 연준: 웹사이트 정보는 퍼블릭 도메인, 출처 표기 권장 (federalreserve.gov/disclaimer.htm)
# - 한국은행: 공공데이터 자유 이용, 출처가 한국은행임을 표시·가공 시 밝힘 (bok.or.kr 저작권 정책)
# 언론사 기사 제목을 다시 넣으려면 약관 검토부터(2.0.8 후보: Brave·네이버 비저장 방식).
OFFICIAL_RELEASE_PROVIDER = 'official-release'
DEFAULT_FEEDS = [
    {
        'sourceId': 'official:fed:press-all',
        'label': '미 연준(Federal Reserve Board) — 보도자료',
        'sourceName': '미 연준 보도자료',
        'region': 'US',
        'url': 'https://www.federalreserve.gov/feeds/press_all.xml',
        'licenseNote': 'Federal Reserve Board press release title; public domain (federalreserve.gov/disclaimer.htm), cite the Board',
    },
    {
        'sourceId': 'official:bok:press-all',
        'label': '한국은행 — 보도자료(전체)',
        'sourceName': '한국은행 보도자료',
        'region': 'KR',
        'url': 'https://www.bok.or.kr/portal/bbs/B0000552/news.rss?menuNo=200690',
        'licenseNote': 'Bank of Korea press release title; public data, source shown as 한국은행',
    },
]



# 2.0.7: 1차 자료(연준·한은 보도자료)는 언론 기사 제목용 거르기에 넣지 않는다. 그 거르기는 기사 문장에서
# 방향·사건을 읽게 만들어져 있어서 'College Fed Challenge 수상'은 통과하고 국민소득·외환보유액은 잘랐다.
# 시장에 직접 닿는 발표만 아래 목록으로 고르고, 제목은 원문(한은) 또는 정해 둔 우리말(연준)로, 왜 영향은 우리가 쓴다.
OFFICIAL_RELEASE_MAX_AGE_HOURS = 72
# 2.0.6 이하 앱은 공개 캐시에 뉴스(제목+주소)가 3건 미만이면 캐시 전체를 버린다(remoteCacheAdapter
# assertSnapshotPolicy). 72시간 안 발표가 모자라면 규칙에 맞는 더 오래된 발표로 3건까지 채운다.
# 2.0.7 앱은 72시간 넘은 것을 화면에서 숨긴다.
OLD_APP_MIN_NEWS_ITEMS = 3
OFFICIAL_RELEASE_RULES = [
    # (출처 접두사, 원문 정규식, 우리말 제목(None이면 원문), category, 왜 영향)
    ('official:fed', r'\bFOMC statement\b', '미 연준, FOMC 금리 결정 발표', 'central_bank',
     '미국 기준금리 결정은 달러와 금리를 거쳐 다음 날 한국장 외국인 수급에 영향을 줘요.'),
    ('official:fed', r'economic projections', '미 연준, FOMC 경제 전망(점도표) 공개', 'central_bank',
     '연준 위원들이 보는 앞으로의 금리 길이라 미국 금리와 성장주 흐름에 영향을 줘요.'),
    ('official:fed', r'^Minutes of the Federal Open Market Committee', '미 연준, FOMC 의사록 공개', 'central_bank',
     '지난 회의에서 위원들이 금리를 어떻게 봤는지 드러나 미국 금리 기대가 움직일 수 있어요.'),
    ('official:fed', r'\bBeige Book\b', '미 연준, 베이지북(지역 경기 보고서) 공개', 'macro',
     '미국 경기가 식는지 데워지는지 연준이 보는 근거라 금리 기대에 영향을 줘요.'),
    ('official:bok', r'통화정책방향|기준금리', None, 'central_bank',
     '한국 기준금리 결정은 원화 가치와 은행·성장주 흐름에 바로 닿아요.'),
    ('official:bok', r'금융통화위원회.*의사록|의사록', None, 'central_bank',
     '금통위원들이 금리를 어떻게 봤는지 드러나 다음 결정 기대가 움직일 수 있어요.'),
    ('official:bok', r'국제금융.*외환시장 동향', None, 'macro',
     '환율과 외국인 자금 흐름을 한국은행이 정리한 자료라 원/달러 흐름을 볼 때 써요.'),
    ('official:bok', r'^\d{4}년 \d{1,2}월 금융시장 동향', None, 'macro',
     '지난달 주가·금리·환율 흐름을 한국은행이 숫자로 정리한 자료예요.'),
    ('official:bok', r'국제수지', None, 'macro',
     '경상수지는 원화 가치와 외국인 수급에 영향을 줘요.'),
    ('official:bok', r'외환보유액', None, 'macro',
     '외환보유액은 환율이 크게 흔들릴 때 버틸 힘을 보여 줘요.'),
    ('official:bok', r'국민소득|경제성장률|GDP', None, 'macro',
     '성장률은 기업 실적 기대와 금리 길에 함께 영향을 줘요.'),
    ('official:bok', r'소비자물가|생산자물가|물가상황점검|물가 상황', None, 'macro',
     '물가 흐름은 한국은행 금리 결정의 핵심 재료예요.'),
]
OFFICIAL_CATEGORY_LABEL = {'central_bank': '중앙은행', 'macro': '매크로'}


def official_release_card(item: dict[str, Any], safe_url: str, *, ignore_age: bool = False) -> tuple[dict[str, Any] | None, str]:
    source_id = str(item.get('sourceId') or '')
    headline = html.unescape(str(item.get('headline') or '')).strip()
    published_dt = parse_utc(item.get('publishedAt'))
    if not published_dt:
        return None, 'MISSING_PUBLISHED_AT'
    age_hours = (current_time() - published_dt).total_seconds() / 3600.0
    if age_hours > OFFICIAL_RELEASE_MAX_AGE_HOURS and not ignore_age:
        return None, 'OFFICIAL_RELEASE_STALE'
    if age_hours < -0.25:
        return None, 'OFFICIAL_RELEASE_FUTURE'
    for prefix, pattern, ko_title, category, why in OFFICIAL_RELEASE_RULES:
        if not source_id.startswith(prefix) or not re.search(pattern, headline, re.I):
            continue
        english = source_id.startswith('official:fed')
        display = ko_title or re.sub(r'^\[(?:보도자료|보도참고자료)\]\s*', '', headline)
        target = 'us' if english else 'kr'
        return {
            'headline': display,
            'displayHeadline': display,
            'originalHeadline': headline if english else None,
            'language': 'en' if english else 'ko',
            'translationNote': '미 연준 원문 제목을 우리말로 옮겼어요.' if english else None,
            'sourceName': item.get('sourceName') or ('미 연준 보도자료' if english else '한국은행 보도자료'),
            'publishedAt': item.get('publishedAt'),
            'url': safe_url,
            'impactTarget': target,
            'impactTone': 'neutral',
            'category': category,
            'categoryLabel': OFFICIAL_CATEGORY_LABEL[category],
            'tags': ['금리'] if category == 'central_bank' else ['경제 지표'],
            'relatedFactors': ['rates'] if category == 'central_bank' else ['macro'],
            'whyImportant': why,
            'scoreAnchor': 'official_release_v1',
            'qualityScore': 1.0,
            'marketImpactScore': 80.0 if category == 'central_bank' else 60.0,
            'marketImpactComponents': {'officialRelease': True},
            'critical': False,
            'criticalReason': None,
            'priorityTier': 'STANDARD',
            'sourceId': source_id,
            'region': item.get('region') or ('US' if english else 'KR'),
            'provider': item.get('provider') or OFFICIAL_RELEASE_PROVIDER,
            'licenseNote': item.get('licenseNote'),
        }, 'PASS'
    return None, 'OFFICIAL_RELEASE_NOT_MARKET'


def clean_text(value: str | None) -> str:
    text = re.sub(r'<[^>]+>', '', value or '')
    text = re.sub(r'\s+', ' ', text).strip()
    text = text.replace('물가을', '물가를')
    text = re.sub(r'\s+by\s+[a-z0-9가-힣._-]{2,32}\s*$', '', text, flags=re.I)
    return re.sub(r'\s*[|｜·・:：;,\-–—]+\s*$', '', text).strip()


def has_korean(value: str) -> bool:
    return bool(re.search(r'[가-힣]', value))


def source_name_is_ko_or_en(name: str | None) -> bool:
    """News 12-04: "شبكة تواصل الإخبارية" (Arabic) as the source flipped the whole card meta line right-to-left.

    The app is Korean/English only: a source name may use Hangul, Latin letters, digits and punctuation.
    Hanja is allowed only beside Hangul or Latin (e.g. "美 경제"); Arabic, Hebrew, Cyrillic, Thai, kana and
    other scripts mean a feed outlet we cannot show or vouch for.
    """
    text = str(name or '')
    has_ko_or_latin = False
    has_cjk = False
    for char in text:
        # Codex 12-04: a direction control (U+202E, U+2067…) can reorder a Latin name just as well; no outlet needs one.
        if unicodedata.category(char) == 'Cf':
            return False
        if not char.isalpha():
            continue
        if ('a' <= char.lower() <= 'z') or '\uac00' <= char <= '\ud7a3' or '\u1100' <= char <= '\u11ff' or '\u3130' <= char <= '\u318f':
            has_ko_or_latin = True
            continue
        if '\u00c0' <= char <= '\u024f':  # accented Latin (Le Monde, Börse)
            has_ko_or_latin = True
            continue
        if '\u4e00' <= char <= '\u9fff':
            has_cjk = True
            continue
        return False
    return has_ko_or_latin or not has_cjk


def is_specific_korean_market_headline(value: str | None) -> bool:
    """Keep source facts when a Korean headline already names a market event."""
    text = clean_text(value or '')
    if not text or not has_korean(text):
        return False
    market_subject = re.search(
        r'(코스피|코스닥|나스닥|다우|S&P\s*500|증시|지수|선물|환율|원[·\s/-]?달러|달러[·\s/-]?원|'
        r'금리|한국은행|한은|연준|물가|CPI|PPI|PCE|유가|원유|반도체|기술주|외국인|채권)',
        text,
        re.I,
    )
    factual_event = re.search(
        r'(\d+(?:\.\d+)?\s*(?:%|%p|bp|원|달러|포인트|선|대)|최대|최저|최고|최초|기록|돌파|마감|'
        r'인상|인하|동결|상승|하락|급등|급락|반등|유출|유입|순매수|순매도|사이드카|철회|재개|공습|봉쇄)',
        text,
        re.I,
    )
    return bool(market_subject and factual_event)


def english_market_context_translation(headline: str) -> str | None:
    """Return a Korean-first market-context headline for English RSS titles.

    This is intentionally conservative. The worker stores only headline/source
    metadata, so we translate the market signal visible in the title rather than
    inventing article-body detail.
    """
    text = headline.strip()
    lower = text.lower()
    if not text or has_korean(text):
        return None
    # QA 2026-11-21: "Fear Gauge Surges Above 31 As AI Trade Unravels Across S&P 500…" is fear rising, not stocks rising.
    if re.search(r'\bvix\b|fear\s+gauge|volatility\s+index', lower):
        if re.search(r'surg|jump|spik|soar|climb|rises?\b|rose\b|higher|leaps?|unravel', lower):
            return 'VIX 급등은 미국장 불안이 커진 신호'
        if re.search(r'fall|falls|fell|drop|slide|eases?|lower|retreat', lower):
            return 'VIX 하락은 미국장 불안이 줄어든 신호'

    has_sp500 = re.search(r's&p\s*500|sp500', lower) is not None
    has_nasdaq = 'nasdaq' in lower
    has_dow = re.search(r'\bdow\b|dow jones', lower) is not None
    has_wall_street = 'wall street' in lower or re.search(r'\bstocks?\b', lower) is not None
    has_futures = 'future' in lower
    has_fed = re.search(r'\bfed\b|fomc|rate decision|treasury|yield', lower) is not None
    has_dollar = re.search(r'dollar|eur/usd|sterling|pound', lower) is not None
    has_inflation = re.search(r'\bpce\b|\bcpi\b|inflation', lower) is not None
    has_oil_geo = re.search(r'iran|hormuz|middle east|ceasefire|trump.*iran|us-iran|oil|crude', lower) is not None
    has_chip = re.search(r'nvidia|chipmaker|semiconductor|micron|broadcom|ai stock|ai stocks', lower) is not None
    up_words = r'edge\s+higher|\bhigher\b|\bclimb(?:s|ing)?\b|\brise(?:s|n)?\b|\brising\b|\brall(?:y|ies|ied)\b|\brebound(?:s|ed|ing)?\b|\badvance(?:s|d)?\b|\bjump(?:s|ed)?\b|\bsurge(?:s|d)?\b|\bgain(?:s|ed)?\b'
    down_words = r'\bslide(?:s|d|ing)?\b|\bslip(?:s|ped|ping)?\b|\bdip(?:s|ped|ping)?\b|\bdrop(?:s|ped|ping)?\b|\bfall(?:s|ing)?\b|\bfell\b|\blower\b|\bsell-?off\b|\bplunge(?:s|d)?\b|\bslump(?:s|ed)?\b|melt\s*down|meltdown|pull\s*back|pullback|risk-?off|\blost\b|\bdecline(?:s|d)?\b|\btumble(?:s|d)?\b|\bweaken(?:s|ed)?\b|\bcrash(?:es|ed)?\b|\bdrown(?:s|ed|ing)?\b|\bsink(?:s|ing)?\b|\bsank\b'
    # QA 2026-11-22: "ended … in correction territory" and "AI Rout Deepens" are falls; "Locks In Gains on Nvidia …
    # Puts" is a short seller's profit, not stocks gaining. Mask the profit-taking words before reading a direction.
    down_words += r'|correction\s+territory|bear\s+market|\brout\b|\bwiped?\s+out\b|\bwipes\s+out\b'
    erased_pattern = (r'\bgains?\s+(?:are\s+|were\s+|have\s+been\s+)?(?:erased|wiped(?:\s+out)?|vanish\w*|evaporat\w*|gone)\b|'
                      r'\b(?:erase[sd]?|wipe[sd]?\s+out|gives?\s+back|gave\s+back)\s+(?:[\w-]+\s+){0,4}gains?\b')
    erased_gains = re.search(erased_pattern, lower) is not None
    lower = re.sub(erased_pattern, 'erasedgains', lower)   # erased gains are a fall, never the word "gains"
    down_words += r'|erasedgains'
    lower = re.sub(r'\b(?:locks?|locked|locking)\s+in\s+(?:\w+\s+){0,2}(?:gains?|profits?)\b|\btak(?:e|es|ing)\s+profits?\b|profit[-\s]taking',
                   'profit lock', lower)
    positive = re.search(up_words, lower, re.I) is not None
    negative = re.search(down_words, lower, re.I) is not None
    equity_subject = r'(s&p\s*500|sp500|nasdaq|dow|dow jones|wall street|stocks?|futures?|chipmakers?|semiconductors?|micron|intel|amd|nvidia)'
    equity_positive = re.search(equity_subject + r'.{0,42}(' + up_words + r')|(' + up_words + r').{0,42}' + equity_subject, lower, re.I) is not None
    equity_negative = re.search(equity_subject + r'.{0,42}(' + down_words + r')|(' + down_words + r').{0,42}' + equity_subject, lower, re.I) is not None
    broad_index_subject = r'(s&p\s*500|sp500|nasdaq|dow|dow jones|wall street|stocks?|futures?)'
    broad_index_positive = re.search(broad_index_subject + r'.{0,42}(' + up_words + r')|(' + up_words + r').{0,42}' + broad_index_subject, lower, re.I) is not None
    broad_index_negative = re.search(broad_index_subject + r'.{0,42}(' + down_words + r')|(' + down_words + r').{0,42}' + broad_index_subject, lower, re.I) is not None

    if re.search(r'warsh.{0,100}(regime\s+change|inflation.{0,20}tax)', lower, re.I):
        return '연준 정책 변화 발언은 물가·금리 경로 부담 신호'
    if inflation_relief_signal(text) and broad_index_positive and re.search(r'withdraws?\s+plan|drops?\s+plan|scraps?\s+plan', lower, re.I):
        return '물가 하락·호르무즈 통행료 철회에 미국 지수 상승'
    if 'eur/usd weekly outlook' in lower and 'fomc' in lower:
        return 'FOMC 이후 달러 강세 가능성은 환율 부담 신호'
    if re.search(r'ship\s+attack|shipping[-\s]?insurance|war[-\s]?risk\s+premiums?', lower):
        return '이란 선박 공격은 해상보험·중동 리스크 부담'
    if re.search(r'retaliatory\s+strike|strike\s+on\s+iran', lower) and re.search(r'oil|crude', lower):
        return '미국의 이란 보복 공습에 유가 상승 부담'
    if re.search(r'gold|silver', lower) and negative and has_fed:
        return '연준 신호에 금·은 가격 약세, 안전자산 수요 약화'
    if re.search(r'bond\s+yields?.{0,24}falling|yields?.{0,24}falling', lower) and has_inflation:
        return '물가 반등은 금리가 오래 높게 남을 수 있다는 부담'
    # QA 2026-11-22: "Fed minutes: Higher interest rates needed in December as inflation worries mount" became the
    # vague '금리 상승은 미국 주식 부담 신호'. Minutes that call for higher rates say so, with the month when named.
    if re.search(r'\b(?:fed|fomc)\s+minutes?\b', lower) and re.search(
            r'higher\s+(?:interest\s+)?rates?\s+(?:are\s+|were\s+)?(?:needed|warranted|likely)|(?:further|more|additional)\s+(?:rate\s+)?(?:hikes?|increases?)|raise\s+rates?|\bhikes?\b', lower):
        month = next((ko for en, ko in (('january', '1월'), ('february', '2월'), ('march', '3월'), ('april', '4월'), ('may', '5월'),
                                         ('june', '6월'), ('july', '7월'), ('september', '9월'), ('october', '10월'),
                                         ('november', '11월'), ('december', '12월')) if re.search(rf'\b{en}\b', lower)), '')
        return f'연준 의사록, {month + " " if month else "추가 "}금리 인상 필요 의견…금리 부담 신호'
    if re.search(r'(rising|higher|jump(?:s|ed|ing)?|surge(?:s|d|ing)?).{0,24}(yields?|treasury|rates?)|(yields?|treasury|rates?).{0,24}(rising|higher|jump(?:s|ed|ing)?|surge(?:s|d|ing)?)', lower):
        return '금리 상승은 미국 주식 부담 신호'
    # QA 2026-11-21: "Fed's Cook says waiting to raise rates risks falling behind the curve" read '물가 부담이 줄었다는
    # 발언…완화' from the word falling. A Fed official arguing for a hike is a rate burden, whatever else it says.
    if has_fed and re.search(r'\braise\s+rates?\b|\brate\s+hikes?\b|\bhik(?:e|es|ing)\b|behind\s+the\s+curve|'
                             r'luxury\s+of\s+waiting|runs?\s+hot|break\s+.{0,20}psychology', lower):
        return '연준 인사의 금리 인상 필요 발언은 금리 부담 신호'
    if has_inflation and inflation_stress_signal(text) and (positive or has_wall_street):
        return '높은 물가는 미국 지수와 금리 기대의 부담 신호'
    if (
        has_inflation
        and has_chip
        and inflation_relief_signal(text)
        and re.search(r'(ai|tech|chip|semiconductor|nvidia|micron|amd).{0,80}(rally|surge|rise|gain)|(rally|surge|rise|gain).{0,80}(ai|tech|chip|semiconductor|nvidia|micron|amd)', lower, re.I)
    ):
        return 'CPI 둔화에 AI·반도체주 동반 상승'
    if has_inflation and inflation_relief_signal(text):
        return '물가 부담이 줄었다는 발언은 금리 압박 완화 단서'
    if has_inflation and inflation_stress_signal(text):
        return '물가 부담은 금리 압박을 키울 수 있음'
    if re.search(r'(ai\s+stocks?|chip|chips|chip\s+stocks?|semiconductor|반도체).{0,48}(rebound|rebounds|rally|rallies|recover|recovers|반등|회복)|(rebound|rebounds|rally|rallies|recover|recovers|반등|회복).{0,48}(ai\s+stocks?|chip|chips|chip\s+stocks?|semiconductor|반도체)', text, re.I) and re.search(r'(oil|crude|유가|원유).{0,36}(weak|lower|fall|falls|drop|drops|하락|약세|내림)|(weak|lower|fall|falls|drop|drops|하락|약세|내림).{0,36}(oil|crude|유가|원유)', text, re.I):
        return '반도체 반등과 유가 하락은 시장 부담 완화 신호'
    if has_inflation and has_chip and re.search(r'micron|apple|chip\s+stocks?|semiconductor|technology\s+stocks?', lower):
        return 'PCE 물가 부담과 반도체·대형 기술주 약세 압력'
    if has_chip and has_nasdaq and re.search(r'bloodbath|sink(?:s|ing)?|sank|drown(?:s|ed|ing)?|smashed|slammed|rout', lower, re.I):
        return '반도체·AI주 약세가 나스닥 부담으로 작용'
    if has_wall_street and has_chip and negative and re.search(
        r'(oil(?:\s+prices?)?|crude).{0,40}(jump|jumps|jumped|surge|surges|rises|rise|rising|higher)|'
        r'(jump|jumps|jumped|surge|surges|rises|rise|rising|higher).{0,40}(oil(?:\s+prices?)?|crude)',
        lower,
        re.I,
    ):
        return 'AI주 약세와 유가 상승은 미국장 부담'
    if re.search(r's&p\s*500|nasdaq', lower) and re.search(
        r'losing\s+momentum|under\s+pressure|ai\s+stocks?.{0,36}(?:under\s+pressure|pressure|weak|lower|fall|falls|drop|drops|slump|sell[-\s]?off|pull\s*back)|'
        r'(?:under\s+pressure|pressure|weak|lower|fall|falls|drop|drops|slump|sell[-\s]?off|pull\s*back).{0,36}ai\s+stocks?',
        lower,
    ):
        return 'AI주 압박에 S&P500·나스닥 약세 압력'
    if has_futures and (has_sp500 or has_nasdaq or has_dow) and broad_index_positive and broad_index_negative and not has_oil_geo:
        return '미국 주요 지수 선물이 엇갈리는 혼조 흐름'
    if has_futures and (has_sp500 or has_nasdaq or has_dow) and broad_index_positive and not broad_index_negative and not has_oil_geo:
        return '미국 지수 선물 반등은 개장 전 부담 완화 신호'
    if has_futures and (has_sp500 or has_nasdaq or has_dow) and broad_index_negative and not has_oil_geo:
        return '미국 지수 선물 약세는 개장 전 부담 신호'
    if has_futures and (has_sp500 or has_nasdaq or has_dow) and positive and has_fed:
        return '연준 금리 결정을 앞두고 미국 주요 지수 선물이 소폭 상승'
    if has_oil_geo and broad_index_positive and re.search(
        r'(oil(?:\s+prices?)?|crude)\s+(slide|slides|sliding|slip|slips|fall|falls|drop|drops|lower)|'
        r'(slide|slides|sliding|slip|slips|fall|falls|drop|drops|lower)\s+(oil(?:\s+prices?)?|crude)',
        lower,
        re.I,
    ) and re.search(r'iran|middle\s*east|war|worries|conflict|tension', lower, re.I):
        return '지수 반등에도 중동 부담은 남아 있음'
    if has_oil_geo and broad_index_negative and re.search(
        r'(oil(?:\s+prices?)?|crude).{0,40}(rise|rises|rising|jump|jumps|surge|surges|higher)|'
        r'(rise|rises|rising|jump|jumps|surge|surges|higher).{0,40}(oil(?:\s+prices?)?|crude)',
        lower,
        re.I,
    ):
        return '유가 상승과 지수 약세는 중동 부담 신호'
    if (broad_index_positive and broad_index_negative) or (equity_positive and equity_negative and (has_sp500 or has_nasdaq or has_dow or has_wall_street)):
        return '미국 주요 지수 흐름이 엇갈리는 혼조 신호'
    oil_rise_pattern = r'(oil(?:\s+prices?)?|crude).{0,56}(rise|rises|rising|higher|surge|surges|inch(?:es|ed|ing)?\s+higher|edge(?:s|d|ing)?\s+up)|(rise|rises|rising|higher|surge|surges|lift|lifts|lifted|inch(?:es|ed|ing)?\s+higher|edge(?:s|d|ing)?\s+up).{0,56}(oil(?:\s+prices?)?|crude)'
    if has_futures and has_oil_geo and re.search(oil_rise_pattern, lower):
        if re.search(r'mixed', lower):
            return '이란·중동 긴장에 유가 상승 부담, 미국 지수 선물은 혼조'
        if broad_index_positive or positive:
            return '중동 긴장에 유가 상승 부담, 지수 선물은 소폭 상승'
        return '중동 긴장에 유가 상승 부담'
    if has_futures and has_oil_geo:
        return '중동 이슈는 지수 선물과 유가 부담을 키우는 변수'
    if has_oil_geo and hormuz_transit_reopening_signal(text):
        return '호르무즈 선박 통행 재개는 유가·공급 불안 완화 단서'
    if has_oil_geo and re.search(r'(oil\s+prices?.{0,24}return(?:s|ed)?\s+to\s+pre[-\s]?war\s+levels?|return(?:s|ed)?\s+to\s+pre[-\s]?war\s+levels?.{0,24}oil|pre[-\s]?war\s+levels?)', lower):
        return '유가가 전쟁 전 수준으로 돌아오며 비용 부담 완화'
    if has_oil_geo and re.search(r'(relative\s+winner|winner\s+from|emerges?\s+as\s+(?:a\s+)?winner)', lower):
        return '호르무즈 위기는 국가별 영향이 갈리는 배경 뉴스'
    if has_oil_geo and re.search(oil_rise_pattern, lower):
        if broad_index_positive and not broad_index_negative:
            return '미국 지수는 반등했지만 유가도 올라 신호 엇갈림'
        return '유가 상승은 물가·비용 부담을 키울 수 있음'
    if has_oil_geo and has_wall_street and re.search(r'(strike|attack|airstrike).{0,56}(spark|sparks|sparked|sparking|fuel|fuels|fueled|fueling|lift|lifts|lifted|lifting).{0,56}(rally|rallies|gain|gains|rise|rises|higher)|(rally|rallies|gain|gains|rise|rises|higher).{0,56}(after|following|despite|amid).{0,56}(strike|attack|airstrike)', lower):
        return '이란 충격 뒤 미국 증시는 상승으로 반응'
    if has_oil_geo and (broad_index_negative or negative) and has_wall_street:
        return '이란·중동 이슈는 미국 증시 약세 부담'
    if has_oil_geo and broad_index_positive and re.search(r'ongoing|war|shock|tension|risk|uncertainty|despite|amid', lower):
        return '주식 강세 속에도 중동·유가 부담은 남아 있음'
    if has_oil_geo and broad_index_positive and has_wall_street:
        return '중동 긴장 완화는 미국 증시 상승 흐름에 우호적'
    if has_oil_geo and re.search(r'(oil|crude).{0,28}(slide|slides|sliding|fall|falls|drop|drops|lower)|(slide|slides|sliding|fall|falls|drop|drops|lower).{0,28}(oil|crude)', lower):
        return '유가 하락은 물가·비용 부담을 낮추는 완화 신호'
    if has_oil_geo and re.search(r'oil|crude|hormuz', lower):
        if not re.search(r'tension|risk|pressure|war|hormuz|threat|threaten|uncertainty', lower):
            return '중동·유가 뉴스는 원유 공급과 지수 반응 확인'
        return '중동 긴장은 유가와 시장 불안을 키울 수 있음'
    if has_oil_geo:
        return '중동 긴장은 유가와 대표 지수 반응 확인'
    if has_inflation and re.search(r'usd/jpy|\byen\b', lower) and re.search(r'forecast|outlook|key\s+levels?|preview|ahead', lower):
        return '미국 물가·일본은행 일정 앞둔 달러·엔 환율 전망'  # QA 2026-11-22: a currency outlook, not a result
    if has_inflation and re.search(r'watch(?:ing)?|this\s+week|week\s+ahead|ahead\s+of|preview|calendar|forecast|outlook|key\s+levels?', lower):
        return '이번 주 미국 물가 발표 앞두고 금리 반응 확인'  # a schedule preview, not a result
    if has_inflation:
        # QA 2026-11-22: '미국 물가 지표는 금리 부담을 키울 수 있는 신호' said nothing the title said. No result, no card.
        return None
    if has_dollar and has_fed:
        return '연준·금리 신호는 달러와 환율 부담을 바꿀 수 있음'
    if has_futures and positive and re.search(r'fed\s*minutes?|fomc\s*minutes?', lower, re.I) and re.search(r'earnings?\s+loom|earnings?', lower, re.I):
        return '연준 의사록·실적 대기는 지수 선물 반등 속 부담'
    if re.search(r'(kevin\s+warsh|warsh).*fomc\s+minutes?', lower, re.I):
        return '연준 의사록 축소 논의는 금리 경로 변동성 신호'
    if has_fed:
        return '연준 뉴스는 금리 변동성 확인 포인트'
    if has_chip and equity_negative:
        return '반도체·AI주 약세는 미국 기술주 부담'
    if has_chip and equity_positive:
        return '반도체·AI주 반등은 미국 기술주 부담을 덜어주는 신호'
    if has_futures and (has_sp500 or has_nasdaq or has_dow) and re.search(r'positive\s+open', lower):
        if re.search(r'meta|nvidia|tech\s+stocks?', lower, re.I):
            return '미국 지수 선물 상승 출발, 메타·엔비디아 등 기술주 주목'
        return '미국 지수 선물 상승 출발은 개장 전 부담 완화 신호'
    if re.search(r'micron|마이크론', lower, re.I) and re.search(r'meta|메타', lower, re.I) and re.search(r'nasdaq\s*100|nasdaq', lower, re.I):
        return '마이크론·메타 비중 차이는 나스닥100 반도체 신호'
    if has_nasdaq and has_dow and re.search(r'chip\s+stocks?|semiconductors?|반도체', lower, re.I) and re.search(r'dow\s+jones.*(?:53,?000|first\s+time)|(?:53,?000|first\s+time).*dow\s+jones', lower, re.I):
        return '다우 53,000 돌파와 반도체주가 나스닥을 지탱'
    if has_sp500 and re.search(r'yardeni', lower, re.I) and re.search(r'ai.{0,32}(real\s+deal|not\s+a\s+bubble)|(?:real\s+deal|not\s+a\s+bubble).{0,32}ai', lower, re.I) and re.search(r'targets?.{0,24}8,?250|8,?250.{0,24}year-?end', lower, re.I):
        return '야데니, AI 거품론 반박하며 S&P500 연말 8,250 전망'
    if has_sp500 and re.search(r'july|best\s+month', lower, re.I) and re.search(r'tech\s+stocks?|beat\s+the\s+market', lower, re.I):
        return '7월 S&P500 계절 강세와 기술주 초과수익'
    if has_nasdaq and has_sp500 and has_dow and negative and positive:
        return '나스닥·S&P500과 다우 흐름이 엇갈려 미국장 온도 차이 발생'

    subjects: list[str] = []
    if has_sp500:
        subjects.append('S&P500')
    if has_nasdaq:
        subjects.append('나스닥')
    if has_dow:
        subjects.append('다우')
    if 'vix' in lower:
        subjects.append('VIX')
    if subjects:
        subject = '·'.join(subjects[:3])
        # QA 2026-11-21: "Nasdaq stock market today: 2026 gains erased as Wall Street warns of further losses" read
        # '나스닥 상승 흐름은 미국장 완화 신호' on a −5% day. Erased gains are a fall.
        # QA 2026-11-22: the app rebuilds a "…신호" template title from the English source (and read this one as a
        # rise on 1.0.27), but keeps a plain fact title. A correction or erased gains is said as the fact.
        source_lower = text.lower()
        index_name = (('s&p', 'S&P500'), ('sp500', 'S&P500'), ('nasdaq', '나스닥'), ('dow', '다우'))
        def clause_names(clause: str) -> list[str]:
            return list(dict.fromkeys(ko for en, ko in index_name if en in clause))
        clauses = re.split(r',|;|\bwhile\b|\bas\b|\bbut\b|…', source_lower)
        corr_clause = next((c for c in clauses if re.search(r'correction|bear\s+market', c)), '')
        if corr_clause and not equity_positive:
            state = '약세장 진입' if 'bear' in corr_clause else '조정 국면 진입'
            in_corr = clause_names(corr_clause) or subjects
            title = f"{'·'.join(in_corr)} {state}"
            for clause in clauses:
                others = [name for name in clause_names(clause) if name not in in_corr]
                if not others or clause == corr_clause:
                    continue
                who = '·'.join(others)
                if re.search(erased_pattern, clause) or 'erasedgains' in clause:
                    span = '올해' if re.search(r'\b20\d\d\b|\byear\b|\bytd\b|year-to-date', clause) else '장중'
                    return f'{title}, {who} {span} 상승분 반납'
                worst = re.search(r'worst\s+(week|day|month)\s+since\s+(\d{4})', clause)
                if worst:
                    unit = {'week': '한 주', 'day': '하루', 'month': '한 달'}[worst[1]]
                    return f'{title}, {who} {worst[2]}년 이후 최악의 {unit}'
            return title
        if erased_gains:
            span = '올해' if re.search(r'\b20\d\d\b|\byear\b|\bytd\b|year-to-date', lower) else '장중'
            return f'{subject} {span} 상승분 반납은 미국장 부담 신호'
        # QA 2026-11-21 N3: "Wall Street Eyes Rebound as … Targets S&P 500 at 8,700" is an outlook, not a rise.
        if re.search(r'could|ahead|forecast|prediction|critical crossroads|signal more losses|\beyes?\b|\beyeing\b|'
                     r'\btargets?\b|\bhopes?\b|\bbets?\b|\bpredicts?\b|\boutlook\b|목표|전망|가능', lower):
            if equity_negative or negative:
                return f'{subject} 약세 전망은 대표지수 부담 변수'
            if equity_positive or positive:
                return f'{subject} 상승 전망은 대표지수 기대 변수'
            return f'{subject} 전망은 대표지수 온도 변수'
        if equity_positive or (positive and not equity_negative):
            return f'{subject} 상승 흐름은 미국장 완화 신호'
        if equity_negative or negative:
            return f'{subject} 약세 흐름은 미국장 부담을 키울 수 있음'
        return f'{subject} 흐름은 대표지수 온도 변수'
    return None


def energy_event_identity(headline: str) -> str:
    """Named subjects only; never infer facility ownership from an attacker."""
    names = [
        (r'\bfujairah\b', '푸자이라항'),
        (r'\b(?:kuybyshev|kuibyshev)\b', '쿠이비셰프 정유시설'),
        (r'\bsamara\b', '사마라'),
        (r'\bsharara\b', '샤라라 유전'),
        (r'\beast[- ]west\s+pipeline\b', '동서 송유관'),
        (r'\bhormuz\b', '호르무즈'),
        (r'\bsaudi\b', '사우디'),
    ]
    return next((name for pattern, name in names if re.search(pattern, headline, re.I)), '')


def energy_export_response(headline: str) -> bool:
    return bool(re.search(r'\b(?:ramps?\s+up|increases?|lifts?)\s+(?:gulf\s+)?oil\s+(?:exports?|loadings?)\b', headline, re.I)
                and re.search(r'(?:following|after|in\s+response\s+to).{0,40}pipeline\s+attack', headline, re.I))


def coordinated_oil_yield_easing(headline: str) -> bool:
    if re.search(r'\b(?:may|might|could|will|forecast|expected|prediction)\b', headline, re.I):
        return False
    return bool(re.search(
        r'\boil\s*,?\s*(?:and\s+)?treasury\s+yields?\s+(?:ease|eases|fall|falls|drop|drops)\b|'
        r'\boil\s+prices?\s+(?:fall|falls|drop|drops|ease|eases)\s+and\s+treasury\s+yields?\s+(?:ease|eases|fall|falls|drop|drops)\b',
        headline, re.I,
    ))


def directly_observed_index_rise(headline: str) -> bool:
    subject = r'\b(?:dow|nasdaq|s&p\s*500)\s+(?:and\s+(?:nasdaq|dow)\s+)?'
    return bool(re.search(subject + r'(?:gains?|rises?|rallies|climbs?)\b', headline, re.I)
                and not re.search(subject + r'(?:falls?|drops?|slides?|slips?|declines?)\b', headline, re.I))


# 2026-11-24: Jensen Huang's return moved Nvidia +30% and the Nasdaq +8%. English wires had it from 23:11 KST,
# but every one of them was dropped as UNTRANSLATED_ENGLISH_HEADLINE and the first Korean report only landed at
# 00:08. A headline that names who moved, by how much and why can be carried over fact for fact.
BREAKING_CRITICAL_HOURS = 3
BIG_MOVE_COMPANIES = [
    (r'nvidia|nvda', '엔비디아'), (r'apple|aapl', '애플'), (r'microsoft|msft', '마이크로소프트'),
    (r'alphabet|google', '구글'), (r'amazon', '아마존'), (r'\bmeta\b|facebook', '메타'), (r'tesla', '테슬라'),
    (r'broadcom', '브로드컴'), (r'micron', '마이크론'), (r'\bintel\b', '인텔'), (r'\bamd\b', 'AMD'),
    (r'\btsmc\b', 'TSMC'), (r'samsung', '삼성전자'), (r'sk\s*hynix', 'SK하이닉스'),
]
BIG_MOVE_INDICES = [
    (r'nasdaq(?:-100)?\s+futures', '나스닥 선물'), (r'dow\s+futures', '다우 선물'), (r's&p\s*500\s+futures', 'S&P500 선물'),
    (r'(?:us\s+|u\.s\.\s+)?stock\s+futures|equity\s+futures|wall\s+street\s+futures', '미국 주가지수 선물'),
    (r's&p\s*500', 'S&P500'), (r'nasdaq(?:-100)?', '나스닥'), (r'\bdow(?:\s+jones)?\b', '다우'),
    (r'ai(?:-linked)?\s+stocks|ai\s+shares|chip\s*stocks|chipmakers', 'AI·반도체주'),
    (r'(?:us|u\.s\.)\s+stocks|wall\s+street|stock\s+market|\bstocks\b', '미국 증시'),
]
BIG_MOVE_UP = r'surg\w*|soar\w*|jump\w*|ris(?:e|es|ing)|rose|rall\w*|rebound\w*|climb\w*|gain\w*|spik\w*|leap\w*|skyrocket\w*|take\s+off|takes\s+off|took\s+off|lifts?|higher|\bup\b'
BIG_MOVE_DOWN = r'plung\w*|slip\w*|plummet\w*|tumbl\w*|crash\w*|sink\w*|sank|slid\w*|slump\w*|fall\w*|fell|drop\w*|sell-?off|declin\w*|lower|\bdown\b|\boff\b'
# A move "in two sessions", "since the scandal" or "this week" is not today's move; an offer or talks are not the event.
KR_INDEX_STRONG_MOVE = re.compile(r'(코스피|코스닥|나스닥|다우|S&P\s*500)[^\n]{0,24}?(급등|폭등|급락|폭락)(?!주|세\s*(?:전환|가능))')
KR_INDEX_STRONG_MOVE_NOT_EVENT = re.compile(
    r'우려|경고|가능성|전망|예상|공포|대비|시나리오|할까|하나|\?|이번\s*주|주간|한\s*주|지난주|누적|연초|이후|만에|이틀|사흘|'
    r'지난해|작년|역대|과거|때처럼|당시|선물|급등주|급락주')
MULTI_PERIOD_TALLY = re.compile(
    r'지난\s*달|지난\s*주|이번\s*주|이번\s*달|이달|한\s*달|월간|주간|\d{1,2}\s*월\s*(?:한\s*달|들어|중|간)|누적|연초|연간|'
    r'올\s*들어|올해\s*들어|\d+\s*거래일|\d+\s*(?:일|주|개월)\s*(?:연속|만에|째)|이틀|사흘|나흘|'
    r'\bfor\s+the\s+(?:month|week|year|quarter)\b|\bin\s+(?:january|february|march|april|may|june|july|august|september|october|november|december)\b',
    re.I)
# A headline that says it is today's session keeps its daily move even when it compares it with a month
# ("코스피 오늘 3% 상승, 11월 중 최대 상승폭", "Nasdaq jumps 3% today, its best daily gain in November").
CURRENT_SESSION_MOVE = re.compile(r'오늘|장중|하루\s*새|하루\s*만에|일일|\btoday\b|\bintraday\b|\bdaily\s+(?:gain|drop|loss|move)', re.I)


def tally_not_today(headline: str) -> bool:
    return bool(MULTI_PERIOD_TALLY.search(headline)) and not CURRENT_SESSION_MOVE.search(headline)


BIG_MOVE_NOT_TODAY = re.compile(
    r'\bsince\b|\bin\s+(?:two|three|four|five|\d+)\s+(?:sessions|days|weeks|months)|\bover\s+(?:the\s+)?(?:past|last)\b|'
    r'this\s+week|last\s+week|for\s+the\s+week|\bweekly\b|\bmonthly\b|year[-\s]to[-\s]date|\bytd\b|\bso\s+far\b|'
    r'\boffer\w*|\btalks?\b|\bconsider\w*|\bseek\w*|\bwants?\b|\bpush\w*\s+(?:for|to)\b|\bplans?\s+to\b|\?', re.I)
BIG_MOVE_CAUSES = [
    (r'(?:jensen\s+)?huang\b.{0,40}(?:return\w*|reinstat\w*|back\b|comes?\s+back)|(?:reinstat\w*|brings?\s+back|return\s+of)\s+(?:jensen\s+)?huang', '젠슨 황 CEO 복귀'),
    (r'huang\b.{0,30}(?:ousted|fired|resign\w*|steps?\s+down|exit\w*|depart\w*|leave\w*)', '젠슨 황 CEO 퇴진'),
    (r'\bceo\b.{0,30}(?:return\w*|reinstat\w*)|reinstat\w*\s+(?:\w+\s+){0,3}as\s+ceo', 'CEO 복귀'),
    (r'\bceo\b.{0,30}(?:ousted|fired|resign\w*|steps?\s+down|exit\w*)', 'CEO 퇴진'),
    (r'\bsec\b.{0,20}(?:probe|investigation|inquiry)|accounting\s+(?:probe|investigation)', 'SEC 회계 조사'),
    (r'\bearnings\b|quarterly\s+results|\bguidance\b', '실적 발표'),
]


def _big_move_amount(clause: str) -> str | None:
    pct = re.search(r'(\d+(?:\.\d+)?)\s*(?:%|\s+percent\b)(-plus|\+)?', clause, re.I)
    if pct:
        return f"{pct.group(1)}%{' 넘게' if pct.group(2) else ''}"
    points = re.search(r'(\d{1,2},?\d{3}|\d{2,4})\s*(?:-\s*)?points?', clause, re.I)
    if points:
        return f"{points.group(1)}포인트"
    return None


def _big_move_direction(clause: str) -> str | None:
    up = re.search(BIG_MOVE_UP, clause, re.I)
    down = re.search(BIG_MOVE_DOWN, clause, re.I)
    if up and not down:
        return 'up'
    if down and not up:
        return 'down'
    if up and down:
        return 'up' if up.start() < down.start() else 'down'
    return None


# The fact-for-fact translation is only as good as the wire it copies: Google News also carries content farms
# that recycle old moves ("Nvidia Shares Fall 46 Percent" a day after the fall, under a rebound).
BIG_MOVE_TRUSTED_SOURCES = re.compile(
    r'bloomberg|reuters|cnbc|marketwatch|wall\s+street\s+journal|\bwsj\b|new\s+york\s+times|nytimes|yahoo|'
    r'associated\s+press|\bap\s+news|barron|financial\s+times|\bft\.com|investing\.com|fox\s+business|\bcnn\b|'
    r'globe\s+and\s+mail|quartz|business\s+insider|forbes|axios|the\s+guardian|bbc|washington\s+post|'
    r'nasdaq\.com|morningstar|kiplinger|investopedia|the\s+motley\s+fool|seeking\s+alpha|benzinga|tradingview',
    re.I,
)


def english_big_move_fact_headline(headline: str) -> str | None:
    """'Nvidia Stock Rises 28% After Jensen Huang Reinstated as CEO' -> '젠슨 황 CEO 복귀에 엔비디아 28% 급등'."""
    text = re.sub(r'\s+', ' ', (headline or '').strip())
    if not text or has_korean(text):
        return None
    lower = text.lower()
    if re.search(r'erased|wiped|correction|bear\s+market|\bif\b|\bwould\b|\bcould\b|\bmay\b|\bmight\b', lower):
        return None
    if BIG_MOVE_NOT_TODAY.search(text) and not re.search(r'\bis\s+back\b|\breturns?\b|\breinstat', lower):
        return None
    if re.search(r'\b(?:offer\w*|talks?|consider\w*)\b', lower):
        return None
    # "Nvidia Is Only 17% of SMH": a weight, not a move.
    if re.search(r'\d\s*%\s+of\b|\bstake\b|\bweight\w*|\bshare\s+of\b|\bpercent\s+of\b', lower):
        return None
    cause = next((ko for pattern, ko in BIG_MOVE_CAUSES if re.search(pattern, lower)), None)
    company_found = any(re.search(pattern, lower) for pattern, _ in BIG_MOVE_COMPANIES)
    if not cause and not company_found:
        return None  # index-only headlines keep the tuned market-context rules
    # Split "X Surges 1,200 Points As Nvidia Soars 30% On ..." into one clause per subject.
    clauses = re.split(r'\s(?:as|while|and|after|amid|on|,)\s|;|\s[|–—-]\s|:\s', text, flags=re.I)
    moves: list[str] = []
    used: set[str] = set()
    def subject_of(cl: str) -> str | None:
        # "Nvidia Rebound Sends Dow Futures Up 1100 Points": the number belongs to the subject right before it.
        found = []
        for table in (BIG_MOVE_COMPANIES, BIG_MOVE_INDICES):
            for pattern, ko in table:
                match = re.search(pattern, cl)
                if match and not any(start <= match.start() < end for start, end, _ in found):
                    found.append((match.start(), match.end(), ko))
        if not found:
            return None
        anchor = re.search(r'\d[\d,.]*\s*(?:%|percent|points?)', cl)
        if anchor:
            before = [item for item in found if item[0] < anchor.start()]
            if before:
                return max(before)[2]
        return min(found)[2]

    for index, clause in enumerate(clauses):
        # 2026-11-24: "Nasdaq futures tripped a circuit breaker built for market crashes as Jensen Huang returned"
        # became "나스닥 선물 급락" on a +7% day. What a safeguard is "built for" is not the move.
        clause = re.sub(r'\b(?:built|designed|meant|made|created)\s+(?:for|to\s+\w+)\s+(?:\w+\s+){0,2}?(?:crash\w*|plung\w*|sell-?offs?|panics?)', '', clause, flags=re.I)
        cl = clause.lower()
        subject = subject_of(cl)
        if subject is None or subject in used:
            continue
        direction = _big_move_direction(re.sub(r'stock\s+market|wall\s+street', '', cl))
        if direction is None and index + 1 < len(clauses) and subject_of(clauses[index + 1].lower()) is None:
            # "Nasdaq Futures Halted After 7% Surge": the move sits in the next clause
            follow = clauses[index + 1]
            if _big_move_direction(follow.lower()):
                clause, cl = f'{clause} {follow}', f'{cl} {follow.lower()}'
                direction = _big_move_direction(cl)
        if direction is None:
            if subject.endswith('선물') and re.search(r'circuit\s+breakers?|\bhalt\w*|limit[-\s]up|limit[-\s]down|trading\s+(?:pause|stop)', cl):
                moves.append(f'{subject} 서킷브레이커 발동')
                used.add(subject)
            continue
        amount = _big_move_amount(clause)
        if amount:
            # The number must sit right next to the move: "Rises 28%", "7% Surge", "Up 1100 Points".
            verbs = BIG_MOVE_UP + '|' + BIG_MOVE_DOWN
            number = r'\d[\d,.]*\s*(?:%|percent|points?)'
            if not re.search(rf'(?:{verbs})\W+(?:[\w’\'-]+\W+){{0,3}}?{number}|{number}[\w-]*\W+(?:[\w’\'-]+\W+){{0,2}}?(?:{verbs})', cl, re.I):
                amount = None
        if cause and re.search(r'huang|ceo|reinstat', cl) and not re.search(BIG_MOVE_UP + '|' + BIG_MOVE_DOWN, re.sub(r'huang.*', '', cl), re.I):
            continue  # "Nvidia Reinstates Jensen Huang" names the cause, not a move
        strong = (amount and '%' in amount and float(re.match(r'[\d.]+', amount).group(0)) >= 3) or re.search(
            r'surg|soar|skyrocket|plung|plummet|crash|tumbl|take\s+off|took\s+off|takes\s+off', cl)
        word = ('급등' if strong else '상승') if direction == 'up' else ('급락' if strong else '하락')
        if subject.endswith('선물') and re.search(r'\bhalt\w*', cl):
            word += '·거래 일시 중단'
        company = any(subject == ko for _, ko in BIG_MOVE_COMPANIES)
        moves.append(f"{subject}{' 주가' if company else ''} {amount + ' ' if amount else ''}{word}")
        used.add(subject)
        if len(moves) == 2:
            break
    if not moves:
        return None
    if not cause and not any(re.search(r'\d', move) for move in moves):
        return None  # a bare "Nvidia shares rise" is single-stock noise
    if re.search(r'premarket|pre-market|pre-bell|before\s+the\s+bell', lower) and not any('선물' in move for move in moves):
        moves[0] = '개장 전 ' + moves[0]
    body = '…'.join(moves)
    if cause and re.search(r'\b(?:ahead\s+of|before)\b', lower) and not re.search(r'\bafter\b|\bon\b|following', lower):
        return f'{cause} 앞두고 {body}'
    return f'{cause}에 {body}' if cause else body


def koreanize_english_headline(headline: str) -> str | None:
    if not headline or has_korean(headline):
        return None
    if is_local_non_oil_infrastructure(headline):
        return None
    text = headline.strip()
    # Coordinated subjects share the following verb, not the preceding index
    # rise: "Nasdaq rise as oil, Treasury yields ease" means both costs fall.
    if coordinated_oil_yield_easing(text):
        if directly_observed_index_rise(text):
            return '미국 지수 상승·유가·국채 금리 하락'
        return '유가·국채 금리 하락…지수 반응은 별도 확인'
    identity = energy_event_identity(text)
    if energy_export_response(text):
        return f'{identity or "원유"} 공격 뒤 수출 확대 대응…남은 공급 차질 확인'
    if energy_supply_state(text) == 'recovery':
        if re.search(r'resumes\s+(?:oil\s+)?loadings?', text, re.I):
            return f'{identity or "원유"} 선적 재개 소식…공급량과 남은 차질 확인'
        return f'{identity or "에너지 시설"} 복구 소식…실제 공급 회복 범위 확인'
    if energy_supply_risk(text):
        # QA 2026-11-22: "Oil Set for Weekly Gains After US Threatens Indefinite Blockade of Iran" became the empty
        # '원유 공급 차질 우려…유가 반응 확인'. A blockade threat names who threatens whom, and the reported oil move.
        if re.search(r'\bblockades?\b', text, re.I) and re.search(r'\biran\w*\b', text, re.I):
            who = '미국의 ' if re.search(r'\bus\b|\bu\.s\.|\btrump\b|\bwashington\b', text, re.I) else ''
            if re.search(r'\bconvoy\b|\btest\w*\b|\brun\w*\s+the\b|\bbreak\w*\b', text, re.I):
                # "Iran Is Preparing Oil Convoy to Test U.S. Blockade": Iran acts against the blockade, not under it
                return f'이란, {who}봉쇄 시험할 원유 수송 준비 보도…유가 반응 확인'
            move = ('유가 주간 상승 흐름' if re.search(r'weekly\s+gains?|week(?:ly)?\s+(?:rise|advance)', text, re.I)
                    else '유가 상승' if re.search(r'\b(?:oil|crude)\b.{0,30}\b(?:rise|rises|rose|gain|gains|jump\w*|climb\w*|higher|surge\w*)\b', text, re.I)
                    else '유가 반응 확인')
            threat = '봉쇄 위협' if re.search(r'threat\w*|warn\w*', text, re.I) else '봉쇄'
            return f'{who}이란 {threat}에 {move}'
        facility = '송유관' if re.search(r'pipeline', text, re.I) else '정유시설' if re.search(r'refiner', text, re.I) else '유전' if re.search(r'oilfield', text, re.I) else '원유 공급'
        countries = {'saudi': '사우디', 'libyan': '리비아', 'russian': '러시아', 'iranian': '이란', 'iraqi': '이라크', 'canadian': '캐나다', 'norwegian': '노르웨이'}
        place = next((ko for en, ko in countries.items() if re.search(rf'\b{en}\s+(?:oil\s+)?(?:pipeline|refiner|oilfield)', text, re.I)), '')
        # QA 2026-11-21 N7: the country is kept wherever it appears ("Attacks Cut Saudi Oil Output and
        # East-West Pipeline Flow" lost both 사우디 and the reported output cut).
        country = place or next((ko for en, ko in countries.items() if re.search(rf'\b{en}\b', text, re.I)), '')
        event = '가동 중단 소식' if re.search(r'shutdown|shut\s*down|offline|outage', text, re.I) else '공격 소식' if re.search(r'attack|struck', text, re.I) else '공급 차질 우려'
        if energy_warning_only(text) and event == '가동 중단 소식':
            event = '가동 중단 우려'  # a warning is not an event that happened
        if facility == '원유 공급' and event == '공격 소식':
            facility = '원유 운송로' if re.search(r'hormuz', text, re.I) else '원유 시설'  # not "원유 공급 공격"
        subject = identity if identity and any(word in identity for word in ('송유관', '정유시설', '유전')) else f'{identity or place} {facility}'.strip()
        if subject.endswith('원유 공급') and event == '공급 차질 우려':
            subject = subject.removesuffix(' 공급')
        output_cut = re.search(
            r'\b(?:cut|cuts|slash\w*|reduc\w*|halv\w*)\s+(?:\w+\s+){0,3}(?:oil\s+)?(?:output|production)\b|'
            r'\b(?:output|production)\s+(?:cut|falls?|fell|drops?|dropped|plunges?|halved)\b', text, re.I)
        if output_cut and not energy_warning_only(text):
            lead = f'{country} 원유 생산 감소' if country and country not in subject else '원유 생산 감소'
            return f'{lead}·{subject} {event.removesuffix(" 소식")}…유가 반응 확인'.strip()
        if country and country not in subject:
            subject = f'{country} {subject}'
        # The app shortens "…영향 확인" to "…영향", which read as a cut-off sentence on every energy card.
        return f'{subject} {event}…유가 반응 확인'.strip()
    for pattern, translated in FORCED_ENGLISH_HEADLINE_TRANSLATIONS:
        if pattern.search(text):
            return translated
    big_move = english_big_move_fact_headline(text)
    if big_move and translation_preserves_source_facts(text, big_move):
        return big_move
    market_translation = english_market_context_translation(text)
    if market_translation:
        return market_translation if translation_preserves_source_facts(text, market_translation) else None
    for pattern, replacement in ENGLISH_HEADLINE_PATTERNS:
        if pattern.search(text):
            translated = pattern.sub(replacement, text)
            for english, korean in ENGLISH_TO_KOREAN_GLOSSARY:
                translated = re.sub(re.escape(english), korean, translated, flags=re.I)
            return translated
    translated = text
    for english, korean in ENGLISH_TO_KOREAN_GLOSSARY:
        translated = re.sub(re.escape(english), korean, translated, flags=re.I)
    translated = re.sub(r'\bthe\s+', '', translated, flags=re.I)
    translated = re.sub(r'([가-힣])s\b', r'\1', translated)
    translated = re.sub(r'\bCould\b', '가능성이 있다는 분석', translated, flags=re.I)
    translated = re.sub(r'\bPrediction:\s*', '전망: ', translated, flags=re.I)
    translated = re.sub(r'\bOver\s+the\s+Next\s+10\s+Years\b', '향후 10년', translated, flags=re.I)
    translated = re.sub(r'\bPays\s+Friday\s+Income\b', '금요일 인컴 지급', translated, flags=re.I)
    translated = re.sub(r'\bCovered\s+Call\s+Strategy\b', '커버드콜 전략', translated, flags=re.I)
    # If the headline still has no Korean, do not expose a generic "headline" placeholder.
    # Return None so the caller can drop it from the user-facing cache instead.
    if not has_korean(translated):
        return None
    # User-facing display headlines must not leak untranslated English sentences.
    # Keep ticker/product names such as S&P500, ETF, AI, VIX, 0DTE, XDTE, QQQ, SPY, SOXX, SMH,
    # but collapse any remaining long English phrase into a Korean-safe label.
    leftover_words = re.findall(r'\b[A-Za-z][A-Za-z]{2,}\b', translated)
    allowed = {'ETF', 'AI', 'VIX', 'XDTE', 'QQQ', 'SPY', 'SOXX', 'SMH', 'DTE'}
    if len([word for word in leftover_words if word.upper() not in allowed]) >= 4:
        return None
    return translated


def cause_aware_display_headline(headline: str, display_headline: str | None) -> str | None:
    """Return a user-facing headline that names the market-temperature signal.

    The cache only stores public headline metadata, so this function does not
    infer article-body facts. It rewrites obvious headline-level signals into
    a clearer "why this matters" sentence while preserving the original
    headline separately.
    """
    visible = (display_headline or headline or '').strip()
    raw = ' '.join(part for part in [headline, visible] if part).strip()
    if not raw:
        return visible or None
    earnings_calendar = re.search(
        r'(다음\s*주|이번\s*주).{0,32}(s&p\s*500|s&p500).{0,32}?(\d+)\s*개.{0,24}실적\s*발표',
        raw,
        re.I,
    )
    if earnings_calendar:
        period = re.sub(r'\s+', '', earnings_calendar.group(1))
        return f'{period} S&P500 기업 {earnings_calendar.group(3)}개 실적 발표 예정'
    if is_specific_korean_market_headline(headline):
        cleaned = clean_text(headline)
        # Keep a source headline factual. Direction belongs in the separate
        # verdict, never in a prefix that can later be mistaken for evidence.
        return cleaned
    if re.search(r'cpi.{0,80}(?:sk\s*하이닉스|하이닉스).{0,80}주식.{0,24}채권.{0,24}달러', raw, re.I):
        return 'CPI 호재는 주식·채권 부담 완화 신호'

    has_fx = re.search(r'(환율|원[·\s/-]?달러|달러[·\s/-]?원|고환율|usd/krw)', raw, re.I)
    has_high_fx = re.search(r'(15\d{2}|1,5\d{2}|1천\s*5백|1,600|1600|고환율)', raw, re.I)
    fx_falling = re.search(r'(↓|급락|하락|내림|내려|내렸|내렸지만|내려도|낮아|떨어|0\.\d+%↓|lower|falls?|drops?)', raw, re.I)
    if has_fx and has_high_fx:
        if fx_falling:
            return '환율 하락은 한국장 수급에 도움 되는 단서'
        return '환율 1,500원대는 국내시장 부담'
    if has_fx and explicit_fx_relief_signal(raw):
        return '환율 하락은 한국장 수급 부담을 덜 수 있음'

    sector_stress = re.search(
        r'(반도체|기술주|chip|chips|semiconductor|ai\s*stocks?).{0,42}(급락|하락|약세|투매|sell-?off|sold\s+off|slide|drop|fall|slump)|'
        r'(급락|하락|약세|투매|sell-?off|sold\s+off|slide|drop|fall|slump).{0,42}(반도체|기술주|chip|chips|semiconductor|ai\s*stocks?)',
        raw,
        re.I,
    )
    rate_stress = re.search(
        r'(금리\s*(?:인상|상승|급등)|rate\s*hikes?|rates?\s+(?:rise|rising|higher)|treasury\s+yields?\s+(?:rise|rising|higher))',
        raw,
        re.I,
    )
    if sector_stress and rate_stress:
        if re.search(r'(외국인|foreign).{0,36}(유출|이탈|팔|매도|순매도|outflow|sell|sold)', raw, re.I):
            return '금리 인상·기술주 약세는 외국인 자금 이탈 부담'
        if re.search(r'(코스피|kospi)', raw, re.I):
            return '금리 인상·반도체 약세는 코스피 하락 부담'
        return '금리 상승·반도체 약세는 지수 부담'

    geo_relief = re.search(r'(이란|중동|호르무즈|iran|hormuz|middle\s*east).{0,48}(완화|종전|휴전|협상|합의|긴장\s*완화|eas(?:e|es|ed|ing)|halt(?:s|ed|ing)?\s+attacks?|pause(?:s|d|ing)?\s+(?:further\s+)?escalation|de-?escalat|ceasefire|truce|deal|talks?)|(완화|종전|휴전|협상|합의|긴장\s*완화|eas(?:e|es|ed|ing)|halt(?:s|ed|ing)?\s+attacks?|pause(?:s|d|ing)?\s+(?:further\s+)?escalation|de-?escalat|ceasefire|truce|deal|talks?).{0,48}(이란|중동|호르무즈|iran|hormuz|middle\s*east)', raw, re.I)
    broad_index_up = re.search(r'(코스피|코스닥|나스닥|다우|S&P\s*500|S&P500|증시|지수|시장|nasdaq|dow|s&p|sp500|stocks?|wall street).{0,56}(상승|강세|반등|회복|급등|higher|open\s+higher|rise|rises|rally|gain|gains|climb|climbs|rebound|rebounds|lift|lifts|lifted)|(상승|강세|반등|회복|급등|higher|open\s+higher|rise|rises|rally|gain|gains|climb|climbs|rebound|rebounds|lift|lifts|lifted).{0,56}(코스피|코스닥|나스닥|다우|S&P\s*500|S&P500|증시|지수|시장|nasdaq|dow|s&p|sp500|stocks?|wall street)', raw, re.I)
    broad_index_down = re.search(r'(코스피|코스닥|나스닥|다우|S&P\s*500|S&P500|증시|지수|시장|nasdaq|dow|s&p|sp500|stocks?|wall street).{0,56}(하락|약세|급락|폭락|lower|fall|falls|drop|drops|slide|slides|plunge|plunges|crash|crashes)|(하락|약세|급락|폭락|lower|fall|falls|drop|drops|slide|slides|plunge|plunges|crash|crashes).{0,56}(코스피|코스닥|나스닥|다우|S&P\s*500|S&P500|증시|지수|시장|nasdaq|dow|s&p|sp500|stocks?|wall street)', raw, re.I)
    has_oil = re.search(r'(유가|원유|브렌트|wti|crude|oil|석유)', raw, re.I)
    oil_price_up = re.search(
        r'(유가|원유|브렌트|wti|crude|oil|석유).{0,24}(소폭\s*)?(상승|급등|올랐|오름|높아|higher|rise|rises|rising|jump|jumps|surge|surges)|'
        r'(상승|급등|올랐|오름|높아|higher|rise|rises|rising|jump|jumps|surge|surges).{0,16}(유가|원유|브렌트|wti|crude|oil|석유)',
        raw,
        re.I,
    )
    oil_price_down = re.search(r'(유가|원유|브렌트|wti|crude|oil|석유).{0,24}(내렸|내려|내리|하락|낮아|lower|falls?|drops?)', raw, re.I)
    if has_oil and oil_price_up:
        if re.search(r'(반도체|기술주|나스닥|지수|증시).{0,40}(하락|약세|급락|폭락)', raw, re.I):
            return '반도체 약세와 유가 상승은 시장 부담 신호'
        return '유가 상승은 물가·비용 부담을 키울 수 있음'
    if has_oil and oil_burden_signal(raw):
        if broad_index_up and not broad_index_down and not inflation_stress_signal(raw):
            return '미국 지수는 반등했지만 유가도 올라 신호 엇갈림'
        return '유가 상승은 물가·비용 부담을 키울 수 있음'

    mixed_burden = re.search(r'(AI|인공지능|메모리|반도체|소송|우려|부담|weak|pressure|lawsuit|concern)', raw, re.I)
    if geo_relief and broad_index_up and mixed_burden:
        return '중동 긴장 완화와 기술주 부담이 함께 나온 혼조 신호'
    if geo_relief and broad_index_up:
        return '중동 긴장 완화에 미국 지수 반등 확인'

    if not geo_relief and re.search(r'(이란|중동|iran|middle\s*east).{0,32}(무력\s*공방|공습|충돌|긴장|불안|살얼음판)|(무력\s*공방|공습|충돌|긴장|불안|살얼음판).{0,32}(이란|중동|iran|middle\s*east)', raw, re.I):
        if re.search(r'(코스피|코스닥|나스닥|S&P\s*500|S&P500|증시|지수|시장)', raw, re.I):
            return '중동 긴장은 지수 변동성 부담으로 이어질 수 있음'

    has_food_or_inflation = re.search(r'(먹거리|물가|인플레이션|비용|cpi|pce)', raw, re.I)
    if has_oil and ((oil_relief_signal(raw) and not oil_price_up) or oil_price_down):
        if has_food_or_inflation and re.search(r'(쑥|상승|높|고점|부담|3\.\d+%)', raw, re.I):
            return '유가는 내려도 물가 부담은 아직 남아 있음'
        return '유가 하락은 물가·비용 부담 완화 신호'
    if has_oil and oil_burden_signal(raw):
        return '유가 상승은 물가·비용 부담을 키울 수 있음'

    if re.search(r'(반도체).{0,32}(1천조|1000조|투자\s*공개|투자\s*계획|대규모\s*투자)', raw, re.I):
        return '반도체 대규모 투자 계획은 한국 성장주 참고 신호'

    return visible or None


def split_google_news_source(title: str, fallback_source: str) -> tuple[str, str]:
    if ' - ' not in title:
        return title, fallback_source
    headline, source = title.rsplit(' - ', 1)
    return headline.strip() or title, source.strip() or fallback_source


INDEX_REFERENCE_ENV = 'POLARMETER_NEWS_INDEX_REFERENCE'
INDEX_REFERENCE_BAND = 0.30
# 매수/매도 in a headline is trading advice only beside an advice cue ("지금 매수할 종목 5선", "매도 타이밍").
# Flow and market-mechanism reports (외국인 매도, 매수 사이드카, 저가매수, 순매수) pass.
TRADE_ADVICE_CUE = re.compile(r'(?:매수|매도)\s*(?:할|하라|해야|하세요|해라|추천|타이밍|적기|기회|전략|신호|포인트|리스트)|'
                              r'(?:지금|당장|추천|노려|담아|사라|팔아|종목\s*\d+\s*선|(?<![\d,.])[1-9]\s*선(?!\s*(?:돌파|회복|탈환|붕괴|마감|턱걸이)))'
                              r'.{0,12}(?:매수|매도)|추격\s*매수')


def index_reference_levels(raw: str | None = None) -> dict[str, float]:
    """Previous public KOSPI/KOSDAQ levels, passed by the worker as 'kospi=5018.9,kosdaq=1102.3'."""
    text = os.environ.get(INDEX_REFERENCE_ENV, '') if raw is None else raw
    levels: dict[str, float] = {}
    for part in str(text or '').split(','):
        name, _, value = part.partition('=')
        try:
            number = float(value)
        except ValueError:
            continue
        if name.strip() in ('kospi', 'kosdaq') and number > 0:
            levels[name.strip()] = number
        elif name.strip() in ('kospi_pct', 'kosdaq_pct'):
            levels[name.strip()] = number
    return levels


def headline_index_levels(title: str, name: str) -> list[float]:
    """Index levels a headline states for KOSPI/KOSDAQ: '코스피 5,020선', '5천피', '코스피 7100선 회복'."""
    korean = '코스피' if name == 'kospi' else '코스닥'
    values = []
    for match in re.finditer(korean + r'[^\d\n]{0,12}(\d{1,2},?\d{3}(?:\.\d+)?)', title):
        values.append(float(match.group(1).replace(',', '')))
    if name == 'kospi':
        for match in re.finditer(r'(\d{1,2})\s*천\s*(?:피|선|시대)|(\d{1,2})\s*만\s*(?:피|시대)', title):
            values.append(float(match.group(1)) * 1000 if match.group(1) else float(match.group(2)) * 10000)
    return [value for value in values if value >= 300]


def looks_suspicious_headline(title: str, reference: dict[str, float] | None = None) -> bool:
    """Implausible index numbers and trading advice, dropped before relevance (counted as SUSPICIOUS_HEADLINE).

    Plan S5 (2026-11-10): the fixed KOSPI 7,000 / KOSDAQ 3,000 ceilings were replaced by a band of
    +-30% around the previous public level (no reference -> no number check), and market-flow reports
    (외국인 순매수, 매도세) are no longer dropped as trading advice.
    """
    levels = index_reference_levels() if reference is None else reference
    for name in ('kospi', 'kosdaq'):
        level = levels.get(name)
        if level and any(abs(value / level - 1) > INDEX_REFERENCE_BAND for value in headline_index_levels(title, name)):
            return True
    # A headline claiming a domestic index moved 5%+ needs the previous public move to back it: on a real
    # 5% day (11-10: 매수 사이드카) the previous snapshot already shows a 3%+ move.
    # 2026-12-01: "코스피, 외국인 '사자'에 2%대 상승…SK하닉 5%↑" — the 5% after "…" is SK hynix, not KOSPI.
    big_move = re.search(r'(코스피|코스닥)[^\n…|]{0,24}?(?<![\d.])([5-9](?:\.\d+)?)\s*[%％][^\n]{0,12}(급등|급락|폭등|폭락|급반등|↑|↓)|'
                         r'([5-9](?:\.\d+)?)\s*[%％]\s*(?:대\s*)?(?:급등|급락|폭등|폭락|급반등)', title)
    if big_move and re.search(r'코스피|코스닥|kospi|kosdaq', title, re.I):
        backed = any(abs(levels.get(f'{name}_pct') or 0) >= 3 for name in ('kospi', 'kosdaq'))
        if not backed:
            return True
    return bool(TRADE_ADVICE_CUE.search(title))


def parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc)
    except Exception:
        return None


def expired_macro_event_preview(headline: str, published_at: str | None, now: datetime | None = None) -> bool:
    clock = now or current_time()
    return expired_us_cpi_preview(headline, published_at, clock) or expired_rate_meeting_preview(headline, clock)


RATE_MEETING_MONTH_PATTERN = re.compile(r'(\d{1,2})\s*월\s*(?:FOMC|금통위|통화정책\s*회의|기준금리\s*결정)', re.I)
RATE_MEETING_PREVIEW_PATTERN = re.compile(r'유력|전망|예상|앞두고|관측|가능성|주목')


def expired_rate_meeting_preview(headline: str, now: datetime) -> bool:
    """A preview of a rate meeting in a month that is already over (11-18: "美 10월 FOMC 금리동결 유력")."""
    match = RATE_MEETING_MONTH_PATTERN.search(headline)
    if not match or not RATE_MEETING_PREVIEW_PATTERN.search(headline):
        return False
    month = int(match.group(1))
    if not 1 <= month <= 12:
        return False
    current_month = (now + timedelta(hours=9)).month  # meetings are named in KST headlines
    return 1 <= (current_month - month) % 12 <= 6


def mixed_major_index_signal(text: str) -> bool:
    index_subject = r'(코스피|코스닥|나스닥|nasdaq|s&p|s\s*p\s*500|sp500|dow|다우|지수|선물|futures?|뉴욕증시|증시|주가|wall street|stocks?)'
    up_words = r'급등|상승|반등|회복|강세|\bhigher\b|\bclimb(?:s|ing)?\b|\brise(?:s|n)?\b|\brising\b|\brall(?:y|ies|ied)\b|\brebound(?:s|ed|ing)?\b|\badvance(?:s|d)?\b|\bjump(?:s|ed)?\b|\bsurge(?:s|d)?\b|\bgain(?:s|ed)?\b'
    down_words = r'급락|하락|약세|폭락|\bslide(?:s|d|ing)?\b|\bslip(?:s|ped|ping)?\b|\bdip(?:s|ped|ping)?\b|\bdrop(?:s|ped|ping)?\b|\bfall(?:s|ing)?\b|\bfell\b|\blower\b|\bplunge(?:s|d)?\b|\bslump(?:s|ed)?\b|\btumble(?:s|d)?\b|\bweaken(?:s|ed)?\b|\bcrash(?:es|ed)?\b'
    mixed_connector = re.search(r'\bwhile\b|\bbut\b|\bmixed\b|혼조|엇갈|반면', text, re.I)
    if not mixed_connector:
        return False
    # Bind each direction to an equity/index clause. Otherwise a headline such
    # as "AI stocks slump while oil climbs" is incorrectly treated as mixed,
    # even though both moves increase market burden.
    clauses = re.split(r'\bwhile\b|\bbut\b|\bmixed\b|혼조|엇갈|반면|[,;…]+', text, flags=re.I)
    up = any(re.search(index_subject + r'.{0,40}(' + up_words + r')|(' + up_words + r').{0,40}' + index_subject, clause, re.I) for clause in clauses)
    down = any(re.search(index_subject + r'.{0,40}(' + down_words + r')|(' + down_words + r').{0,40}' + index_subject, clause, re.I) for clause in clauses)
    return bool(up and down)


def broad_index_up_company_mixed_signal(text: str) -> bool:
    index_subject = r'(nasdaq|s&p|s\s*p\s*500|sp500|dow(?:\s+jones)?|나스닥|다우|미국\s*(?:주요\s*)?지수|주요\s*지수)'
    index_up = re.search(
        index_subject + r'.{0,96}(edge(?:s|d|ing)?\s+higher|higher|rise(?:s|n)?|rising|gain(?:s|ed)?|climb(?:s|ed|ing)?|상승|강세|반등)|'
        r'(edge(?:s|d|ing)?\s+higher|higher|rise(?:s|n)?|rising|gain(?:s|ed)?|climb(?:s|ed|ing)?|상승|강세|반등).{0,96}' + index_subject,
        text,
        re.I,
    )
    company_subject = r'(apple|adobe|amazon|paypal|intel|cisco|micron|nvidia|microsoft|meta|tesla|amd|alphabet|google|애플|어도비|아마존|페이팔|인텔|시스코|마이크론|엔비디아|마이크로소프트|메타|테슬라|알파벳|구글)'
    company_up = re.search(
        company_subject + r'.{0,96}(surge(?:s|d)?|jump(?:s|ed)?|rise(?:s|n)?|rising|gain(?:s|ed)?|강세|상승|급등)',
        text,
        re.I,
    )
    company_down = re.search(
        company_subject + r'.{0,96}(sink(?:s|ing)?|sank|fall(?:s|ing)?|fell|drop(?:s|ped|ping)?|slip(?:s|ped|ping)?|weak(?:ness)?|약세|하락|급락)',
        text,
        re.I,
    )
    mixed_connector = re.search(
        r'\bwhile\b|\bbut\b|반면|한편|혼조|엇갈|강세(?:와|과).{0,80}약세|상승(?:와|과).{0,80}하락',
        text,
        re.I,
    )
    return bool(index_up and company_up and company_down and mixed_connector)


def index_up_oil_down_relief(headline: str) -> bool:
    """The index rose and oil fell: the fall is the relief, not the market's direction
    (11-10 fixture: "뉴욕증시 2%대 급반등·국제유가 5% 급락…'안도 랠리'" was published as negative)."""
    index_up = re.search(r'(증시|지수|코스피|코스닥|나스닥|다우|s&p\s*500).{0,10}(\d[\d.]*%\s*대?\s*)?(급반등|반등|급등|상승|강세|랠리)', headline, re.I)
    oil_down = re.search(r'(국제\s*유가|유가|브렌트|wti).{0,8}(\d[\d.]*%\s*대?\s*)?(급락|하락|폭락|내려)', headline, re.I)
    return bool((index_up and oil_down) or re.search(r'안도\s*랠리|relief\s+rally', headline, re.I))


def headline_tone(headline: str) -> str:
    fact_tone = factual_market_tone(headline)
    if fact_tone is not None:
        return fact_tone
    headline = mask_negated_moves(headline)
    text = headline.lower()
    if is_market_warning_commentary(headline):
        return 'negative'
    if is_outlook_commentary(headline):
        return 'neutral'
    if mixed_major_index_signal(headline) or broad_index_up_company_mixed_signal(headline):
        return 'neutral'
    if re.search(r'(코스피|코스닥|나스닥|뉴욕증시|증시|지수|선물|wall street|stocks?)', headline, re.I):
        if re.search(
            r'(긴장|위험|리스크|불안|tension|risk).{0,24}(에도|불구|despite).{0,54}(상승|강세|출발|higher|open\s+higher|edge\s+higher|rise|rises)|'
            r'(despite).{0,42}(tension|risk).{0,54}(higher|open\s+higher|rise|rises)',
            headline,
            re.I,
        ):
            return 'negative'
        if re.search(r'(급등|상승|반등|회복|rally|gain|higher|climb|climbs).{0,24}(후|뒤|이후|after).{0,24}(약세|하락|차익실현|밀려|내림|lower|drop|slip)', headline, re.I):
            return 'negative'
        if index_up_oil_down_relief(headline):
            return 'positive'
        if (
            re.search(r'(급락|폭락|하락|약세).{0,30}(후|뒤|이후).{0,42}(반등|회복|상승|급등)', headline, re.I)
            and re.search(r'(널뛰기|롤러|변동성|이어질까|출렁|요동|불안)', headline, re.I)
        ):
            return 'neutral'
        if (
            re.search(r'(급락|폭락|하락|약세|빠졌던|밀렸던|떨어졌던|plunge|drop|slump).{0,30}(딛고|뒤|후|이후|만에|하루\s*만에|after).{0,42}(반등|회복|상승|급등|강세|rebound|recover|rally|gain|climb|climbs)', headline, re.I)
            or re.search(r'(반등|회복|상승\s*마감|강세\s*마감|급등|rebound|recover|rally|gain|climb|climbs).{0,24}(\d[\d,.]*선|마감|회복|close)', headline, re.I)
        ):
            return 'positive'
    if any(token in headline for token in ['종전', '휴전', '합의', '환호']) or any(token in text for token in ['ceasefire', 'truce', 'deal coming soon', 'deal signed']):
        return 'positive'
    if any(token in headline for token in ['급등락', '널뛰기', '현기증', '공포', '투매', '하락', '약세', '급락', '폭락', '부담', '압박', '압력']) or any(token in text for token in ['fall', 'drop', 'dropped', 'dip', 'dips', 'dipped', 'slide', 'slides', 'sliding', 'lower', 'risk', 'selloff', 'volatility', 'crash', 'tumble', 'weakens', 'weaken', 'melt down', 'meltdown', 'pull back', 'pullback', 'under pressure', 'losing momentum']):
        return 'negative'
    if any(token in headline for token in ['상승', '강세', '반등', '급등']) or any(token in text for token in ['rally', 'rallies', 'rise', 'rises', 'gain', 'gains', 'higher', 'rebound', 'rebounds', 'climb', 'climbs']):
        return 'positive'
    return 'neutral'


def index_giveback_tone(headline: str) -> str | None:
    if not re.search(r'코스피|코스닥|나스닥|다우|지수|\b(?:kospi|kosdaq|nasdaq|dow)\b|s&p', headline, re.I):
        return None
    giveback = re.search(r'(?:상승분|상승폭|오름폭).{0,12}(?:반납|축소)|(?:급등|급반등|반등|상승)하다\s*[\'‘’"]?뚝|\b(?:give|gives|gave|giving)\s+back\s+(?:(?:early|opening|some|all|its|the)\s+)*gains\b', headline, re.I)
    if not giveback:
        return None
    # QA 2026-11-21 N1: "올해 상승분 반납" is the year-to-date gain, not an intraday giveback, and a reported
    # crash/plunge before it already gives the direction ("나스닥 5.28% 폭락하며 올해 상승분 전액 반납").
    before = headline[:giveback.start()]
    if re.search(r'(?:올해|올\s*들어|연초|연간|연중|year[-\s]to[-\s]date|this\s+year|ytd)\s*$', before[-12:], re.I) \
            or re.search(r'(?:올해|올\s*들어|연초|연간|연중)', headline[max(0, giveback.start() - 8):giveback.end()]):
        return None
    if re.search(r'폭락|급락|\d+(?:\.\d+)?\s*%\s*(?:대\s*)?(?:하락|급락|폭락)|↓|\b(?:plunge|plunges|tumble|tumbles|crash|crashes)\b', before, re.I):
        return None
    # Only the subsequent result can establish net direction, not the open.
    tail = headline[giveback.end():]
    if re.match(r'\s*(?:없이|없었|하지\s*않|아니)', tail):
        return None
    direction = 'neutral'
    for result in re.finditer(r'하락\s*(?:전환|마감)|약세\s*마감|상승\s*마감|강세\s*마감|\bclos(?:e|es|ed)\s+(?:lower|higher)\b', tail, re.I):
        if re.search(r'전망|가능|예상|우려|할까|할지|실패|부인', tail[result.end():result.end() + 12]):
            continue
        direction = 'negative' if re.search(r'하락|약세|lower', result.group(), re.I) else 'positive'
    return direction


YEAR_TO_DATE_GIVEBACK_PATTERN = re.compile(
    r'(?:올해|연초|연간|올\s*들어)\s*(?:의\s*)?(?:상승분|상승폭|오름폭).{0,12}(?:반납|다\s*내줘|모두\s*내줘|날려)|'
    r'\b(?:erases?|erased|wipes?\s+out|wiped\s+out|gives?\s+back|gave\s+back)\s+(?:all\s+(?:of\s+)?)?(?:its\s+)?'
    r'(?:2026|year[-\s]to[-\s]date|ytd|this\s+year\'?s?)\s+gains?\b', re.I)


def year_to_date_giveback(headline: str) -> bool:
    """QA 2026-11-21: an index "올해 상승분 반납" means it fell far enough to erase the year's gain."""
    return bool(re.search(r'코스피|코스닥|나스닥|다우|지수|\b(?:kospi|kosdaq|nasdaq|dow)\b|s&p', headline, re.I)
                and YEAR_TO_DATE_GIVEBACK_PATTERN.search(headline))


def market_burden_tone(headline: str, fallback: str | None = None) -> str:
    fact_tone = factual_market_tone(headline)
    if fact_tone is not None:
        return fact_tone
    if year_to_date_giveback(headline):
        return 'negative'
    headline = mask_negated_moves(headline)
    giveback_tone = index_giveback_tone(headline)
    if giveback_tone is not None:
        return giveback_tone
    if index_up_oil_down_relief(headline):
        return 'positive'
    # A factual market wrap may have a column label such as "투자 노하우".
    # Bind both moves to their subjects before generic commentary detection.
    if explicit_oil_price_directions(headline) == {'rise'} and not re.search(r'전망|예상|가능성|forecast|\bwill\b', headline, re.I):
        if re.search(r'(?:다우|나스닥|코스피|코스닥|S&P\s*500|뉴욕증시|dow|nasdaq)\s*(?:지수\s*)?(?:\d+(?:\.\d+)?\s*%\s*)?(?:↓|하락|급락|약세|falls?|drops?)', headline, re.I):
            return 'negative'
    if is_market_warning_commentary(headline):
        return 'negative'
    if is_outlook_commentary(headline):
        return 'neutral'
    if broad_index_up_company_mixed_signal(headline):
        return 'neutral'
    text = headline.lower()
    if re.search(r'(긴축|금리\s*인상).{0,16}(우려|부담|압박).{0,12}(완화|낮아|줄|덜)', text, re.I):
        return 'positive'
    if inflation_relief_signal(text) and re.search(r'(nasdaq|s&p|sp500|지수).{0,48}(rise|rises|higher|상승)', text, re.I) and re.search(r'withdraws?\s+plan|drops?\s+plan|scraps?\s+plan', text, re.I):
        return 'positive'
    up = re.search(r'(급등|상승|오름|올랐|강세|↑|\brise\b|\brises\b|\brising\b|\bhigher\b|\bsurge\b|\bsurges\b|\bjump\b|\bjumps\b|\bgain\b|\bgains\b|\brally\b|\brallies\b|\brebound\b|\brebounds\b|\bclimb\b|\bclimbs\b|\bclimbing\b)', text, re.I)
    down = re.search(r'(급락|하락|내림|내렸|떨어|약세|투매|↓|\bfall\b|\bfalls\b|\bfalling\b|\bdip\b|\bdips\b|\bdipped\b|\bdrop\b|\bdrops\b|\bdropped\b|\bslide\b|\bslides\b|\bsliding\b|\blower\b|\bslip\b|\bslips\b|\bdecline\b|\bdeclines\b|\bplunge\b|\bplunges\b|\bcrash\b|\bcrashes\b|\bcrashed\b|\btumble\b|\btumbles\b|\bweakens\b|\bweaken\b|\bdrown\b|\bdrowns\b|\bdrowning\b|\bsell-?off\b|melt\s*down|meltdown|pull\s*back|pullback)', text, re.I)
    has_oil = re.search(r'(유가|원유|브렌트|wti|crude|oil)', text, re.I)
    has_fx = re.search(r'(환율|원/달러|원달러|usd/krw|달러|dollar|원화)', text, re.I)
    has_rate = re.search(r'(금리|10년물|treasury|yield|rate)', text, re.I)
    has_volatility = re.search(r'(vix|변동성|시장 불안)', text, re.I)
    has_index = re.search(r'(코스피|코스닥|나스닥|nasdaq|s&p|s\s*p\s*500|sp500|dow|다우|지수|선물|futures?|뉴욕증시|증시|주가|wall street|stocks?)', text, re.I)
    has_bellwether_context = has_bellwether_company_context(headline)
    index_subject = r'(코스피|코스닥|나스닥|nasdaq|s&p|s\s*p\s*500|sp500|dow|다우|지수|선물|futures?|뉴욕증시|증시|주가|wall street|stocks?)'
    index_down = re.search(index_subject + r'.{0,42}(급락|하락|약세|폭락|slide|slides|sliding|slip|slips|dip|dips|dipped|drop|drops|dropped|fall|falls|lower|plunge|plunges|slump|slumps|tumble|tumbles|weakens|weaken|crash|crashes)|' + r'(급락|하락|약세|폭락|slide|slides|sliding|slip|slips|dip|dips|dipped|drop|drops|dropped|fall|falls|lower|plunge|plunges|slump|slumps|tumble|tumbles|weakens|weaken|crash|crashes).{0,42}' + index_subject, text, re.I)
    index_up = re.search(index_subject + r'.{0,42}(급등|상승|반등|회복|강세|higher|climb|climbs|rise|rises|rally|rallies|rebound|rebounds|advance|advances|gain|gains)|' + r'(급등|상승|반등|회복|강세|higher|climb|climbs|rise|rises|rally|rallies|rebound|rebounds|advance|advances|gain|gains).{0,42}' + index_subject, text, re.I)
    explicit_index_pressure = re.search(
        index_subject + r'.{0,24}(losing\s+momentum|under\s+pressure|압박|약세\s*압력)|'
        r'(losing\s+momentum|under\s+pressure|압박|약세\s*압력).{0,24}' + index_subject,
        text,
        re.I,
    )
    explicit_index_burden = bool(index_down or explicit_index_pressure)
    explicit_index_relief = bool(index_up)
    explicit_index_oil_relief = (
        explicit_index_relief
        and re.search(r'(falling\s+oil\s+prices?|oil\s+prices?\s+(?:fall|falls|drop|drops|plunge|plunges|lower)|oil\s+(?:fall|falls|drop|drops|plunge|plunges|lower)|crude\s+(?:falls|drops|plunges|lower)|유가\s*하락)', text, re.I)
        and not re.search(r'(?:nasdaq|s&p|s\s*p\s*500|sp500|dow|다우|나스닥|지수|futures?|선물)(?:[\s,&·-]+(?:futures?|선물))?\s*(?:slide|slides|sliding|turn\s*red|dip|dips|drop|drops|fall|falls|lower|crash|crashes|하락|약세|급락)', text, re.I)
    )
    explicit_index_fade = re.search(r'(급등|상승|반등|회복|rally|gain|higher|climb|climbs).{0,24}(후|뒤|이후|after).{0,24}(약세|하락|차익실현|밀려|내림|lower|drop|slip)', text, re.I)
    explicit_index_rebound = has_index and (
        re.search(r'(급락|폭락|하락|약세|빠졌던|밀렸던|떨어졌던|plunge|drop|slump).{0,30}(딛고|뒤|후|이후|만에|하루\s*만에|after).{0,42}(반등|회복|상승|급등|강세|rebound|recover|rally|gain|climb|climbs)', text, re.I)
        or re.search(r'(반등|회복|상승\s*마감|강세\s*마감|급등|rebound|recover|rally|gain|climb|climbs).{0,24}(\d[\d,.]*선|마감|회복|close)', text, re.I)
    )
    volatile_rebound_question = (
        has_index
        and re.search(r'(급락|폭락|하락|약세).{0,30}(후|뒤|이후).{0,42}(반등|회복|상승|급등)', text, re.I)
        and re.search(r'(널뛰기|롤러|변동성|이어질까|출렁|요동|불안)', text, re.I)
    )
    dampened_burden = dampened_burden_signal(text)
    explicit_rate_burden = re.search(r'(금리|10년물|국채|수익률|treasury|yield|rate).{0,18}(부담|공포|우려|상승|급등|높|고공|higher|rise|rises|rising|jump|jumps|surge|surges)|(부담|공포|우려|상승|급등|높|고공|higher|rise|rises|rising|jump|jumps|surge|surges).{0,18}(금리|10년물|국채|수익률|treasury|yield|rate)', text, re.I) and not dampened_burden
    explicit_rate_relief = re.search(r'(금리|10년물|국채|수익률|treasury|yield|rate).{0,18}(완화|하락|인하|내림|낮아|ease|eases|fall|falls|drop|drops|lower|decline)|(완화|하락|인하|내림|낮아|ease|fall|drop|lower).{0,18}(금리|10년물|국채|수익률|treasury|yield|rate)', text, re.I)
    explicit_rate_hike_expectation_relief = re.search(
        r'(금리\s*인상\s*(?:기대|우려|압박|가능성|론)|rate\s*hike\s*(?:expectations?|concerns?|pressure))'
        r'.{0,24}(뚝|꺾|낮아|하락|후퇴|완화|줄|식|decline|declines|fall|falls|drop|drops|ease|eases|cool)',
        text,
        re.I,
    )
    index_relief_despite_burden = (
        has_index
        and explicit_index_relief
        and re.search(r'(우려|부담|공포|긴장|불안|concern|fear|risk|pressure).{0,36}(에도|불구|despite).{0,72}(상승|강세|랠리|반등|회복|마감|rise|rises|higher|rally|rallies|gain|gains|climb|climbs)|(despite).{0,36}(concern|fear|risk|pressure).{0,72}(rise|rises|higher|rally|rallies|gain|gains|climb|climbs)', text, re.I)
    )
    explicit_inflation_relief = inflation_relief_signal(text)
    explicit_inflation_burden = inflation_stress_signal(text)
    fx_relief_marker = re.search(r'(달러|dollar).{0,12}(↓|하락|약세|lower|fall|falls|drop|drops|weak)|↓.{0,12}(달러|dollar)', text, re.I)
    title_burden = re.search(r'(부담|압박|압력|공포|악재|위험회피|불확실|급락|폭락|약세|하락|투매|↓|\bsell-?off\b|\bplunge\b|\bslump\b|\bcrash(?:es|ed)?\b|\brisk-?off\b|\bpressure\b|\bfear\b)', text, re.I) and not dampened_burden and not (explicit_index_relief and fx_relief_marker)
    explicit_company_burden = has_bellwether_context and (down or title_burden)
    explicit_company_relief = has_bellwether_context and up and not title_burden
    has_sector_context = re.search(r'(반도체|기술주|빅테크|엔비디아|nvidia|semiconductor|chip|chips|tech|technology|ai\s*stocks?)', text, re.I)
    explicit_sector_burden = has_sector_context and (down or title_burden) and not dampened_burden
    explicit_sector_relief = has_sector_context and up and not down and not title_burden
    explicit_equity_damage = has_index and re.search(
        r'\b(drown(?:s|ed|ing)?|sink(?:s|ing)?|sank|smashed|bloodbath|slammed|rout)\b',
        text,
        re.I,
    )
    equity_damage_paused = re.search(
        r'\b(rout|sell-?off|bloodbath|pressure)\b.{0,24}\b(pause|pauses|paused|ease|eases|eased|cool|cools|cooled|slow|slows|slowed|stall|stalls|stalled)\b',
        text,
        re.I,
    )
    explicit_fx_burden = fx_or_foreign_balance_stress(text)
    explicit_fx_relief = explicit_fx_relief_signal(text)
    explicit_oil_relief = oil_relief_signal(text)
    explicit_oil_burden = oil_burden_signal(text)
    mixed_index_relief_oil_burden = (
        explicit_index_relief
        and explicit_oil_burden
        and not (explicit_index_burden or explicit_inflation_burden or explicit_fx_burden or explicit_rate_burden)
    )
    explicit_geo_relief = (
        re.search(r'(이란|중동|호르무즈|iran|hormuz|middle\s*east).{0,48}(완화|종전|휴전|협상|합의|긴장\s*완화|eas(?:e|es|ed|ing)|halt(?:s|ed|ing)?\s+attacks?|pause(?:s|d|ing)?\s+(?:further\s+)?escalation|de-?escalat|ceasefire|truce|deal|talks?)', text, re.I)
        or re.search(r'(완화|종전|휴전|협상|합의|긴장\s*완화|eas(?:e|es|ed|ing)|halt(?:s|ed|ing)?\s+attacks?|pause(?:s|d|ing)?\s+(?:further\s+)?escalation|de-?escalat|ceasefire|truce|deal|talks?).{0,48}(이란|중동|호르무즈|iran|hormuz|middle\s*east)', text, re.I)
    )
    risk_appetite_context = re.search(r'(위험\s*(선호|자산)|risk\s*(appetite|assets?))', text, re.I)
    explicit_geo_supply_burden = (
        re.search(
            r'(이란|중동|호르무즈|해상보험|선박|유조선|해협|iran|hormuz|middle\s*east|shipping|ship|tanker|strait|insurance).{0,48}(공격|리스크|위험|불안|긴장|부담|차질|봉쇄|충격|war\s*risk|risk|attack|strike|tension|disruption|blockade|premium|shock)|'
            r'(공격|리스크|위험|불안|긴장|부담|차질|봉쇄|충격|war\s*risk|risk|attack|strike|tension|disruption|blockade|premium|shock).{0,48}(이란|중동|호르무즈|해상보험|선박|유조선|해협|iran|hormuz|middle\s*east|shipping|ship|tanker|strait|insurance)',
            text,
            re.I,
        )
        and not explicit_oil_relief
        and not explicit_geo_relief
        and not risk_appetite_context
        and not dampened_burden
    )
    explicit_foreign_flow_burden = re.search(r'(외국인|외인|外人|foreigners?).{0,36}(주식|증시|equity|stock)?.{0,24}(내다팔|팔|매도|순매도|sell|sold|selling)|(주식|증시|equity|stock).{0,24}(내다팔|팔|매도|순매도|sell|sold|selling).{0,36}(외국인|외인|外人|foreigners?)|(외국인|외인|外人|foreigners?).{0,30}(리밸런싱|rebalanc(?:e|ing))', text, re.I)
    mixed_geo_relief_with_burden = (
        explicit_geo_relief
        and explicit_index_relief
        and title_burden
        and not (explicit_oil_burden or explicit_inflation_burden or explicit_fx_burden)
    )
    geo_burden_with_positive_market_reaction = (
        explicit_geo_supply_burden
        and explicit_index_relief
        and re.search(
            r'(strike|attack|airstrike|공습|공격|충격).{0,56}(spark|sparks|sparked|sparking|fuel|fuels|fueled|fueling|lift|lifts|lifted|lifting|촉발|이끌|밀어올).{0,56}(rally|rallies|gain|gains|rise|rises|higher|상승|강세|반등)|'
            r'(strike|attack|airstrike|공습|공격|충격).{0,56}(after|following|amid|뒤|이후|에도).{0,56}(rally|rallies|gain|gains|rise|rises|higher|상승|강세|반등)|'
            r'(rally|rallies|gain|gains|rise|rises|higher|상승|강세|반등).{0,56}(after|following|despite|amid|뒤|이후|에도).{0,56}(strike|attack|airstrike|공습|공격|충격)',
            text,
            re.I,
        )
    )

    if re.search(r'melt\s*down|meltdown|pull\s*back|pullback', text, re.I):
        return 'negative'
    if explicit_equity_damage and not equity_damage_paused and not (explicit_index_relief and explicit_oil_relief):
        return 'negative'
    if mixed_major_index_signal(headline) and not (explicit_oil_burden or explicit_inflation_burden or explicit_fx_burden or explicit_rate_burden):
        return 'neutral'
    if mixed_index_relief_oil_burden:
        if explicit_geo_supply_burden:
            return 'negative'
        return 'neutral'
    if hormuz_transit_reopening_signal(text):
        return 'positive'
    if explicit_oil_burden:
        return 'negative'
    if volatile_rebound_question:
        return 'neutral'
    if explicit_index_fade:
        return 'negative'
    if explicit_fx_burden:
        return 'negative'
    if explicit_fx_relief:
        return 'positive'
    if explicit_geo_relief and (explicit_index_relief or up or explicit_oil_relief) and not (explicit_index_burden or title_burden or explicit_inflation_burden or explicit_fx_burden or explicit_oil_burden):
        return 'positive'
    if mixed_geo_relief_with_burden:
        return 'neutral'
    if explicit_foreign_flow_burden:
        return 'negative'
    if explicit_geo_relief and explicit_oil_relief and not (explicit_index_burden or explicit_inflation_burden or explicit_fx_burden or explicit_oil_burden):
        return 'positive'
    if explicit_index_relief and explicit_oil_relief and re.search(r'(이란|중동|호르무즈|iran|hormuz|middle\s*east|tension)', text, re.I):
        return 'neutral'
    if geo_burden_with_positive_market_reaction and not (explicit_oil_burden or explicit_inflation_burden or explicit_fx_burden):
        return 'positive'
    if explicit_index_relief and re.search(
        r'(긴장|위험|리스크|불안|tension|risk).{0,24}(에도|불구|despite).{0,54}(상승|강세|출발|higher|open\s+higher|edge\s+higher|rise|rises)|'
        r'(despite).{0,42}(tension|risk).{0,54}(higher|open\s+higher|rise|rises)',
        text,
        re.I,
    ):
        return 'negative'
    if title_burden and not explicit_oil_relief and re.search(r'(이란|중동|호르무즈|전쟁|휴전|충돌|공습|iran|hormuz|middle\s*east|ceasefire|airstrike)', text, re.I):
        return 'negative'
    if explicit_geo_supply_burden:
        return 'negative'
    if explicit_index_rebound:
        return 'positive'
    if explicit_index_oil_relief:
        return 'positive'
    if has_index and re.search(r'(급락|폭락|하락|약세|plunge|drop|slump|crash(?:es|ed)?).{0,24}(에도|불구|despite).{0,54}(강세|상승|반등|회복|rally|rebound|recover|gain|higher|climb)', text, re.I):
        return 'positive'
    if explicit_index_burden:
        return 'negative'
    if explicit_foreign_flow_burden:
        return 'negative'
    if explicit_inflation_relief and not (explicit_index_burden or explicit_fx_burden or explicit_oil_burden or explicit_rate_burden):
        return 'positive'
    if explicit_inflation_burden:
        return 'negative'
    if explicit_rate_hike_expectation_relief and not explicit_index_burden:
        return 'positive'
    if index_relief_despite_burden and not (explicit_index_burden or explicit_inflation_burden or explicit_fx_burden or explicit_oil_burden):
        return 'positive'
    if explicit_rate_burden:
        return 'negative'
    if explicit_rate_relief and not title_burden and not explicit_index_burden:
        return 'positive'
    if explicit_index_relief and not title_burden:
        return 'positive'
    if explicit_sector_burden:
        return 'negative'
    if explicit_sector_relief:
        return 'positive'
    if explicit_company_burden:
        return 'negative'
    if explicit_company_relief:
        return 'positive'
    if has_fx:
        if explicit_fx_burden:
            return 'negative'
        if explicit_fx_relief:
            return 'positive'
    if has_oil:
        if explicit_oil_relief:
            return 'positive'
        if explicit_oil_burden:
            return 'negative'
    if has_rate:
        if re.search(r'(금리|10년물|국채|수익률|treasury|yield|rate).{0,18}(상승|급등|높|고공|higher|rise|rises|rising|jump|jumps|surge|surges)|(상승|급등|높|고공|higher|rise|rises|rising|jump|jumps|surge|surges).{0,18}(금리|10년물|국채|수익률|treasury|yield|rate)', text, re.I):
            return 'negative'
        if re.search(r'(금리|10년물|국채|수익률|treasury|yield|rate).{0,18}(하락|인하|내림|낮아|ease|eases|fall|falls|drop|drops|lower|decline)', text, re.I) and not explicit_index_burden:
            return 'positive'
    if has_volatility:
        if up:
            return 'negative'
        if down:
            return 'positive'
    if has_index:
        if down:
            return 'negative'
        if up:
            return 'positive'
    return 'neutral'


def fx_or_foreign_balance_stress(text: str) -> bool:
    if re.search(r'구두\s*개입.{0,30}(전혀\s*안|안\s*먹|먹히지|실패|무력)|고환율.{0,48}(방어\s*총력|원화\s*약세|부담\s*지속|불안\s*지속)', text, re.I):
        return True
    if explicit_fx_relief_signal(text):
        return False
    if re.search(r'(부담|불안|압박).{0,12}(완화|진정|낮아|줄|덜|해소)|(완화|진정|낮아|줄|덜|해소).{0,12}(부담|불안|압박)', text, re.I):
        return False
    return bool(re.search(
        r'(15\d{2}|1,5\d{2}|고환율|금융위기\s*후\s*최고|외환위기\s*후\s*최고|달러\s*강세|원화\s*약세|'
        r'환율.{0,24}(급등|상승|고공|부담|최고|불안|불확실)|usd/krw.{0,12}(higher|rise)|'
        r'(원[·\s/-]?달러|달러[·\s/-]?원).{0,30}(치솟|급등|상승|고공|최고|위협|외환위기|금융위기|불안|부담)|'
        r'(치솟|급등|상승|고공|최고|위협|외환위기|금융위기|불안|부담).{0,30}(원[·\s/-]?달러|달러[·\s/-]?원)|'
        r'환율\s*안정.{0,24}(무소용|먹히지|안\s*먹)|'
        r'구두\s*개입.{0,24}(전혀\s*안|안\s*먹|먹히지|실패|무력)|'
        r'(정책\s*[·ㆍ]\s*환율|정책·환율|환율).{0,24}(불확실|불안|부담|방어\s*총력|개입\s*총력)|'
        r'(고환율|환율|원화|달러).{0,30}(방어\s*총력|개입\s*총력|방어\s*강화|방어\s*나서)|'
        r'(원화|won|krw).{0,30}(약세|불확실|불안|부담|역설|갇힌|리밸런싱|rebalanc(?:e|ing))|'
        r'(외국인|외인|外人|foreigners?).{0,36}(주식|증시|equity|stock)?.{0,24}(내다팔|팔|매도|순매도|sell|sold|selling|리밸런싱|rebalanc(?:e|ing))|'
        r'(주식|증시|equity|stock).{0,24}(내다팔|팔|매도|순매도|sell|sold|selling).{0,36}(외국인|외인|外人|foreigners?)|'
        r'(리밸런싱|rebalanc(?:e|ing)).{0,30}(외국인|외인|外人|원화|won|krw))',
        text,
        re.I,
    ))


def explicit_fx_relief_signal(text: str) -> bool:
    if re.search(
        r'(무소용|치솟|위협|외환위기|금융위기|원화\s*약세|달러\s*강세)|'
        r'(환율|원/달러|원달러|usd/krw).{0,36}(내렸지만|내려도).{0,36}(부담|불안|압박)|'
        r'(1,500원대|1500원대).{0,36}(부담|불안|압박)',
        text,
        re.I,
    ):
        return False
    return bool(re.search(
        r'(달러.{0,10}(약세|급락|하락|내림|낮아)|원화.{0,14}(강세|안정|진정)|환율.{0,14}(급락|하락|내림|낮아|진정|안정)|고환율.{0,10}(진정|안정)|고환율\s*부담\s*완화|수급\s*부담\s*완화|외국인.{0,24}(순매수|유입|매수세)|usd/krw.{0,12}(lower|fall|drop))',
        text,
        re.I,
    ))


def explicit_oil_price_directions(text: str) -> set[str]:
    """Bind a move to its oil subject, not a nearby index or FX verb."""
    directions = set()
    subject = r'(?:국제\s*유가|유가|원유|브렌트|wti|crude(?:\s+oil)?|oil|석유)'
    gap = r'\s*(?:prices?\s*)?(?:가|는|도)?\s*(?:\d+(?:\.\d+)?\s*(?:%|달러|dollars?)\s*)?'
    for clause in re.split(r'[…;·]|\.{2,}', text):
        if re.search(subject + gap + r'(?:상승|급등|오름|↑|surges?|rises?|rising|jumps?|higher)', clause, re.I):
            directions.add('rise')
        if re.search(subject + gap + r'(?:하락|급락|내림|↓|falls?|falling|drops?|lower)', clause, re.I):
            directions.add('fall')
    return directions


def oil_relief_signal(text: str) -> bool:
    explicit = explicit_oil_price_directions(text)
    if explicit == {'rise'}:
        return False
    if explicit == {'fall'}:
        return True
    oil = r'(유가|원유|브렌트|wti|crude|oil|석유)'
    relief = (
        r'(하락|급락|내림|낮아|안정|↓|전쟁\s*(?:이전|전)|이전\s*수준|pre[-\s]?war\s*(?:levels?)?|'
        r'최고(?:가|가격)?(?:\s*전망)?\s*하향|가격\s*(?:전망\s*)?하향|고점\s*(?:전망\s*)?하향|피크\s*(?:전망\s*)?하향|'
        r'프리미엄\s*(?:축소|해소)|부담\s*완화|공급\s*(?:불안|차질).{0,12}(?:완화|해소)|'
        r'예상보다\s*빠른\s*회복|회복|재개|정상화|falls?|falling|drops?|dropping|declines?|lower|crash(?:es|ed)?|plunge(?:s|d)?|eases?|de-?escalat|resume|resumes|reopen)'
    )
    return bool(re.search(oil + r'.{0,48}' + relief + r'|' + relief + r'.{0,48}' + oil, text, re.I))


def oil_burden_signal(text: str) -> bool:
    explicit = explicit_oil_price_directions(text)
    if explicit == {'rise'}:
        return True
    if explicit == {'fall'}:
        return False
    oil = r'(유가|원유|브렌트|wti|crude|oil|석유)'
    price_fall = r'(하락|급락|내림|낮아|↓|falls?|falling|drops?|dropping|declines?|lower|crash(?:es|ed)?|plunge(?:s|d)?)'
    if re.search(oil + r'.{0,18}' + price_fall + r'|' + price_fall + r'.{0,18}' + oil, text, re.I):
        return False
    price_rise_forward = r'(상승|급등|오름|rise|rises|rising|higher|surge|surges|edge(?:s|d|ing)?\s+up)'
    price_rise_reverse = r'(상승|급등|오름|rise|rises|rising|surge|surges|edge(?:s|d|ing)?\s+up)'
    if re.search(oil + r'.{0,18}' + price_rise_forward + r'|' + price_rise_reverse + r'.{0,18}' + oil, text, re.I):
        return True
    if oil_relief_signal(text):
        return False
    burden = (
        r'(공급\s*(?:차질|불안)|호르무즈.{0,16}(폐쇄|봉쇄|위협)|'
        r'전쟁.{0,18}(확대|격화|고조)|확전|제재|긴장.{0,18}(고조|확대)|pull(?:ing)?\s+oil\s+prices?\s+up|lift(?:s|ed|ing)?\s+oil\s+prices?|prices?\s+up|risk|pressure|tension|sanction)'
    )
    return bool(re.search(oil + r'.{0,48}' + burden + r'|' + burden + r'.{0,48}' + oil, text, re.I))


def dampened_burden_signal(text: str) -> bool:
    return bool(re.search(r'(부담|pressure).{0,12}(관망|제한|완화|둔화|낮아|줄|덜|limited|contained|eases?|wanes?)', text, re.I))


def inflation_relief_signal(text: str) -> bool:
    release = inflation_release(text)
    if release and release['surprise'] != 'unknown':
        return release['surprise'] == 'below'
    text = mask_negated_moves(text)
    stress = (
        r'too\s+high|sticky|hotter[-\s]?than[-\s]?expected|hot\b|elevated|'
        r'fuel(?:s|ed|ing)?\s+inflation|inflation.{0,32}fuel(?:s|ed|ing)?\s+(?:rate|yield|cost|price|burden|pressure)|'
        r'rate\s+hikes?\s+may\s+be\s+necessary|금리\s*인상.{0,16}필요|물가.{0,18}(부담|압력).{0,12}(커|키우|높|상승|확대)'
    )
    if re.search(stress, text, re.I):
        return False
    relief = (
        r'(pce|cpi|물가|인플레이션|inflation|price\s+pressures?).{0,56}'
        r'(less\s+risk|lower\s+risk|poses?\s+less\s+risk|eas(?:e|es|ed|ing)|cool(?:s|ed|ing)?|slow(?:s|ed|ing)?|soft(?:er|est)?|soften(?:s|ed|ing)?|moderate(?:s|d|ing)?|fall(?:s|ing)?|declin(?:e|es|ed|ing)|호재|완화|둔화|낮아|줄(?:었|어|고|면|어들|어든)?|진정)|'
        r'(less\s+risk|lower\s+risk|poses?\s+less\s+risk|eas(?:e|es|ed|ing)|cool(?:s|ed|ing)?|slow(?:s|ed|ing)?|soft(?:er|est)?|soften(?:s|ed|ing)?|moderate(?:s|d|ing)?|fall(?:s|ing)?|declin(?:e|es|ed|ing)|호재|완화|둔화|낮아|줄(?:었|어|고|면|어들|어든)?|진정).{0,56}'
        r'(pce|cpi|물가|인플레이션|inflation|price\s+pressures?)'
    )
    rate_hike_relief = (
        r'(pce|cpi|물가|인플레이션|inflation).{0,80}'
        r'(금리\s*인상|rate\s*hikes?).{0,24}(기대|우려|압박|가능성|론|expectations?|concerns?|pressure)?'
        r'.{0,16}(뚝|꺾|낮아|하락|후퇴|완화|줄|식|decline|declines|fall|falls|drop|drops|ease|eases|cool)|'
        r'(금리\s*인상|rate\s*hikes?).{0,24}(기대|우려|압박|가능성|론|expectations?|concerns?|pressure)?'
        r'.{0,16}(뚝|꺾|낮아|하락|후퇴|완화|줄|식|decline|declines|fall|falls|drop|drops|ease|eases|cool)'
        r'.{0,80}(pce|cpi|물가|인플레이션|inflation)'
    )
    return bool(re.search(relief, text, re.I) or re.search(rate_hike_relief, text, re.I))


def inflation_stress_signal(text: str) -> bool:
    if inflation_relief_signal(text):
        return False
    if re.search(
        r'(pce|cpi|물가|인플레이션|inflation).{0,32}(부담|압력|stress|pressure).{0,18}(남아|이어|지속|여전|remain|remains|persist|persists)',
        text,
        re.I,
    ):
        return True
    if re.search(r'(fuel(?:s|ed|ing)?\s+inflation|inflation.{0,32}fuel(?:s|ed|ing)?\s+(?:rate|yield|cost|price|burden|pressure))', text, re.I):
        return True
    if re.search(r'(물가|인플레이션|비용|inflation).{0,24}(부담|압력|고점|상승|높|쑥|stress|pressure)', text, re.I):
        return True
    return bool(re.search(
        r'(pce|cpi|물가|인플레이션|inflation).{0,48}('
        r'\d+(?:\.\d+)?%?\s*(?:↑|\+)|상승|급등|높|고공|고점|최고(?:치|가)?|가속|'
        r'accelerat(?:e|ed|es|ing)|rose|rises|rising|higher|high(?:est)?|elevated|sticky|hot|pops?|popped|pushed\s+up|'
        r'hits?\s+(?:a\s+)?(?:record|new|multi[-\s]?year|\d+[-\s]?year|one[-\s]?year|two[-\s]?year|three[-\s]?year|four[-\s]?year|five[-\s]?year|six[-\s]?year|seven[-\s]?year|eight[-\s]?year|nine[-\s]?year|ten[-\s]?year)\s+high'
        r')|('
        r'상승|급등|높|고공|고점|최고(?:치|가)?|가속|accelerat(?:e|ed|es|ing)|rose|rises|rising|higher|high(?:est)?|elevated|sticky|hot|pops?|popped|pushed\s+up'
        r').{0,48}(pce|cpi|물가|인플레이션|inflation)|'
        r'(pce|cpi|물가|인플레이션|inflation).{0,64}(유가\s*하락\s*미반영|oil\s+(?:fall|falls|drop|drops|decline|declines).{0,24}not\s+reflected)',
        text,
        re.I,
    ))


def mixed_inflation_relief_rate_burden_signal(text: str) -> bool:
    """Treat equity gains plus inflation relief and rate burden as mixed, not negative."""
    if not inflation_relief_signal(text):
        return False
    rate_burden = re.search(
        r'(금리|국채|수익률|treasury|yield|rate).{0,24}(부담|압박|우려|높|긴축|pressure|higher)|'
        r'(부담|압박|우려|높|긴축|pressure|higher).{0,24}(금리|국채|수익률|treasury|yield|rate)',
        text,
        re.I,
    )
    if not rate_burden:
        return False
    equity_subject = (
        r'(코스피|코스닥|나스닥|nasdaq|s&p|sp500|다우|dow|지수|선물|futures?|증시|stocks?|'
        r'마이크로소프트|microsoft|엔비디아|nvidia|애플|apple|테슬라|tesla|아마존|amazon|메타|meta)'
    )
    up_words = r'(급등|상승|강세|반등|회복|surge|jump|rise|gain|rally|rebound|climb|higher)'
    down_words = r'(급락|하락|약세|폭락|fall|drop|slip|slide|plunge|slump|lower)'
    equity_up = re.search(
        equity_subject + r'.{0,64}' + up_words + r'|' + up_words + r'.{0,64}' + equity_subject,
        text,
        re.I,
    )
    equity_down = re.search(
        equity_subject + r'.{0,64}' + down_words + r'|' + down_words + r'.{0,64}' + equity_subject,
        text,
        re.I,
    )
    return bool(equity_up and not equity_down)


def news_tone_explanation_conflict(tone: str, why: str) -> bool:
    """Reject a single contradictory card without stopping the entire cache."""
    return bool(
        tone == 'negative'
        and re.search(r'(걱정|부담|압박).{0,18}(줄|낮아|완화|덜)', str(why or ''), re.I)
    )


def tone_aligned_why(headline: str, display_headline: str, fallback_why: str, tone: str) -> str:
    if has_divergent_index_moves(headline):
        return '지수별 방향이 엇갈렸습니다. 오른 지수와 내린 지수를 나누어 보고 시장 전체의 회복으로 단정하지 않습니다.'
    release = inflation_release(headline)
    if release and release['deniedComparison']:
        return '예상보다 낮거나 높았다는 주장이 부정된 소식입니다. 실제 발표값과 예상치를 확인하기 전에는 방향을 단정하지 않습니다.'
    if release and release['surprise'] != 'unknown':
        if release['surprise'] == 'below' and tone == 'neutral':
            return '물가 예상 하회의 완화 신호와 다른 부담 신호가 함께 있습니다. 금리·지수 반응을 나눠 봅니다.'
        if release['surprise'] == 'below' and tone == 'negative':
            return '물가는 예상보다 낮았지만 대표 지수는 하락했습니다. 물가 소식이 가격 회복으로 이어졌다고 보지 않습니다.'
        return inflation_surprise_why(release) or fallback_why
    if mask_negated_moves(headline) != headline and re.search(r'이란|제재|sanction|iran', headline, re.I):
        return '제재 완화 배제의 부담과 공급 재개의 완화 신호가 함께 있습니다. 실제 공급량과 유가 반응을 따로 봅니다.' if has_supply_recovery_fact(headline) else '제재 완화가 배제되어 공급 위험이 남아 있는 소식입니다. 실제 유가 변화는 별도로 확인합니다.'
    text = f'{display_headline or ""} {headline or ""}'
    index_up = re.search(
        r'(코스피|코스닥|나스닥|nasdaq|s&p|sp500|다우|dow|지수|선물|futures?|증시|stocks?).{0,48}'
        r'(반등|회복|상승|강세|급등|higher|rise|rises|rally|rebound|rebounds|gain|gains)|'
        r'(반등|회복|상승|강세|급등|higher|rise|rises|rally|rebound|rebounds|gain|gains).{0,48}'
        r'(코스피|코스닥|나스닥|nasdaq|s&p|sp500|다우|dow|지수|선물|futures?|증시|stocks?)',
        text,
        re.I,
    )
    if tone == 'neutral' and broad_index_up_company_mixed_signal(text):
        return '미국 주요 지수는 올랐지만 대표기업 흐름이 엇갈려 시장 온도에는 중립 신호로 봅니다.'
    if tone == 'neutral' and mixed_inflation_relief_rate_burden_signal(text):
        return '주가 상승과 물가 둔화가 보이지만 금리 부담도 남아 시장 온도에는 중립 신호로 봅니다.'
    if (
        re.search(r'(반도체|semiconductor|chip)', text, re.I)
        and re.search(r'(이란|중동|iran|middle\s*east)', text, re.I)
        and re.search(r'(선물|futures?)', text, re.I)
    ):
        return '반도체주 약세와 이란 긴장이 미국 지수 선물 하락에 함께 작용하는지 봅니다.'
    if re.search(r'(로건|logan)', text, re.I) and re.search(r'(금리\s*인상|higher\s+interest\s+rates?|rate\s+hike)', text, re.I):
        return '금리 인상 요구가 커지면 시장의 금리 부담도 커질 수 있습니다.'
    if tone == 'negative' and oil_burden_signal(text):
        return '유가가 오르면 물가와 운송비 부담이 커집니다. 그래서 주식시장에는 부담입니다.'
    if tone == 'negative' and re.search(r'(이란|중동|호르무즈|iran|middle\s*east|hormuz|war|oil\s+shock|유가\s*충격)', text, re.I):
        return '이란·중동 이슈와 유가 충격은 물가와 위험회피 부담을 키울 수 있습니다.'
    if tone == 'negative' and inflation_stress_signal(text):
        return '물가가 높으면 금리 인하가 늦어질 수 있습니다. 그래서 주식시장에는 부담입니다.'
    if tone == 'positive' and oil_relief_signal(text) and index_up:
        return '대표 지수가 반등하고 유가가 내려가면 시장 부담을 덜 수 있습니다.'
    if tone == 'positive' and oil_relief_signal(text):
        return '유가 하락이나 공급 불안 완화는 물가와 기업 비용 부담을 낮춥니다.'
    if tone == 'positive' and inflation_relief_signal(text):
        return '물가 부담이 낮아지면 금리 압박이 줄어 시장 부담을 덜 수 있습니다.'
    if tone == 'positive' and re.search(r'(?:treasury\s+)?yields?\s+(?:ease|eases|retreat|retreats|fall|falls|drop|drops)\b', headline, re.I):
        return '국채 금리 하락은 자금 조달 부담을 덜 수 있습니다. 다른 시장 신호도 함께 확인합니다.'
    return fallback_why


def target_from_headline(headline: str, default_target: str) -> str:
    text = headline.lower()
    if (
        any(token in headline for token in ['코스피', '코스닥', '원/달러', '원·달러', '원달러', '환율', '삼성전자', '하이닉스', '韓반도체'])
        or FOREIGN_FLOW_MARKET_PATTERN.search(headline)
    ):
        return 'kr'
    if any(token in text for token in ['s&p', 'sp500', 'nasdaq', 'qqq', 'spy', 'fed', 'fomc', 'treasury', 'dow', 'nvidia', 'apple', 'microsoft', 'tesla', 'amazon', 'meta']) or any(token in headline for token in ['나스닥', '뉴욕증시', '엔비디아', '애플', '마이크로소프트', '테슬라']):
        return 'us'
    return default_target


def keyword_matches_headline(keyword: str, headline_lower: str) -> bool:
    normalized = keyword.lower()
    if not normalized:
        return False
    # Short English tokens such as "ai", "fed", "oil", or "rate" must match as
    # words. Plain substring matching lets unrelated words pass the market filter.
    if re.fullmatch(r'[a-z0-9&./\s+-]+', normalized):
        pattern = r'(?<![a-z0-9])' + re.escape(normalized).replace(r'\ ', r'\s+') + r'(?![a-z0-9])'
        return re.search(pattern, headline_lower, re.I) is not None
    return normalized in headline_lower


def rule_matches_headline(rule: dict[str, Any], headline: str, headline_lower: str) -> bool:
    semantic_headline_lower = headline_lower
    if rule['category'] == 'semiconductor_bridge':
        # "blue-chip index" means a large-cap index, not a semiconductor chip.
        semantic_headline_lower = re.sub(r'\bblue[-\s]?chip\b', 'large-cap', headline_lower, flags=re.I)
    if any(keyword_matches_headline(keyword, semantic_headline_lower) for keyword in rule['keywords']):
        return True
    if rule['category'] == 'market_event' and FOREIGN_FLOW_MARKET_PATTERN.search(headline):
        return True
    return False


def is_low_information_quote_headline(headline: str) -> bool:
    return any(pattern.search(headline) for pattern in LOW_INFORMATION_QUOTE_HEADLINE_PATTERNS)


def is_entertainment_homonym_story(headline: str) -> bool:
    return any(pattern.search(headline) for pattern in ENTERTAINMENT_HOMONYM_PATTERNS) and not any(
        pattern.search(headline) for pattern in ENTERTAINMENT_MARKET_OVERRIDE_PATTERNS
    )


def classify_relevance(headline: str, source_name: str, published_at: str | None) -> tuple[dict[str, Any] | None, str]:
    source_lower = source_name.lower()
    headline_lower = headline.lower()
    full_text = f'{headline} {source_name}'
    if is_local_non_oil_infrastructure(headline):
        return None, 'LOCAL_UTILITY_NOT_MARKET_TEMPERATURE'
    if (
        re.search(r'natural\s+gas\s+pipeline', headline, re.I)
        and re.search(r'contractor|local\s+utility|neighbou?rhood', headline, re.I)
        and not re.search(r'wholesale|national|export|futures|lng|europe|유럽|수출|국제', headline, re.I)
    ):
        return None, 'LOCAL_UTILITY_NOT_MARKET_TEMPERATURE'
    if expired_macro_event_preview(headline, published_at):
        return None, 'EXPIRED_MACRO_EVENT_PREVIEW'
    if any(hint.lower() in source_lower for hint in EXCLUDED_SOURCE_HINTS):
        return None, 'SOURCE_LOW_RELEVANCE'
    if PREDICTION_MARKET_PATTERN.search(headline) or (
        CRYPTO_PATTERN.search(headline) and not MACRO_RELEASE_MENTION_PATTERN.search(headline)
    ):
        return None, 'CRYPTO_OR_PREDICTION_MARKET_NOT_MARKET_TEMPERATURE'
    if SINGLE_COMPANY_FINANCING_PATTERN.search(headline) and not INDEX_OR_POLICY_MENTION_PATTERN.search(headline):
        return None, 'SINGLE_COMPANY_FINANCING_NOT_MARKET_TEMPERATURE'
    if MILITARY_PIPELINE_TACTIC_PATTERN.search(headline):
        return None, 'MILITARY_TACTIC_NOT_ENERGY_SUPPLY'
    if GEOPOLITICAL_EVENT_PATTERN.search(headline) and GEOPOLITICAL_COMMENTARY_PATTERN.search(headline):
        return None, 'GEOPOLITICAL_COMMENTARY_NOT_MARKET_TEMPERATURE'
    if GEOPOLITICAL_EVENT_PATTERN.search(headline) and not GEOPOLITICAL_MARKET_LINK_PATTERN.search(headline):
        return None, 'GEOPOLITICS_WITHOUT_MARKET_LINK'
    if is_low_information_quote_headline(headline):
        return None, 'LOW_INFORMATION_QUOTE_HEADLINE'
    if is_entertainment_homonym_story(headline):
        return None, 'ENTERTAINMENT_HOMONYM_NOT_MARKET_TEMPERATURE'
    if is_personal_finance_story(full_text):
        return None, 'PERSONAL_FINANCE_NOT_MARKET_TEMPERATURE'
    if is_market_quote_page(full_text):
        return None, 'QUOTE_PAGE_NOT_MARKET_TEMPERATURE'
    if any(hint.lower() in headline_lower for hint in EXCLUDED_HEADLINE_HINTS):
        return None, 'INVESTMENT_ACTION_OR_SINGLE_STOCK_NOISE'
    if ('?' in headline or 'should you' in headline_lower) and any(token in headline_lower for token in ['buy', 'stocks instead', 'smarter']):
        return None, 'INVESTMENT_ACTION_OR_SINGLE_STOCK_NOISE'
    if '반도체' in headline and any(hint in headline_lower for hint in ['집값', '부동산', '아파트', 'gtx']):
        return None, 'REAL_ESTATE_NOT_MARKET_TEMPERATURE'
    if is_local_welfare_donation(full_text):
        return None, 'LOCAL_WELFARE_DONATION_NOT_MARKET_TEMPERATURE'
    if is_civic_lifestyle_policy(headline) and not has_civic_policy_market_override(headline):
        return None, 'CIVIC_LIFESTYLE_POLICY_NOT_MARKET_TEMPERATURE'
    if is_retail_fuel_price_story(full_text):
        return None, 'RETAIL_FUEL_PRICE_NOT_MARKET_TEMPERATURE'
    if is_single_company_listing_story(full_text):
        return None, 'SINGLE_COMPANY_LISTING_NOT_MARKET_TEMPERATURE'
    if is_source_headline_nonmarket_noise(headline):
        return None, 'SOURCE_HEADLINE_NOT_MARKET_TEMPERATURE'
    if is_corporate_crime_nonmarket_story(full_text):
        return None, 'CORPORATE_CRIME_NOT_MARKET_TEMPERATURE'
    if is_political_context_nonmarket_story(full_text):
        return None, 'POLITICAL_CONTEXT_NOT_MARKET_TEMPERATURE'
    if is_science_tech_nonmarket_story(full_text):
        return None, 'SCIENCE_TECH_NOT_MARKET_TEMPERATURE'
    if is_low_impact_policy_noise(full_text):
        return None, 'LOW_IMPACT_POLICY_NOT_MARKET_TEMPERATURE'
    if is_local_semiconductor_policy_noise(full_text):
        return None, 'LOCAL_SEMICONDUCTOR_POLICY_NOT_MARKET_TEMPERATURE'
    if is_single_company_narrative_noise(full_text):
        return None, 'SINGLE_COMPANY_NARRATIVE_NOT_MARKET_TEMPERATURE'
    if is_narrow_company_result_noise(full_text):
        return None, 'SINGLE_COMPANY_RESULT_NOT_MARKET_TEMPERATURE'
    if is_theme_or_opinion_noise(full_text):
        return None, 'OPINION_OR_THEME_NOT_DIRECT_MARKET_TEMPERATURE'
    if is_market_history_or_obituary(full_text):
        return None, 'MARKET_HISTORY_OR_OBITUARY_NOT_TODAY_TEMPERATURE'
    published_dt = parse_utc(published_at)
    if not published_dt:
        return None, 'MISSING_PUBLISHED_AT'
    age_hours = (current_time() - published_dt).total_seconds() / 3600.0
    if age_hours > MAX_NEWS_AGE_HOURS:
        return None, 'STALE_OVER_24H'
    if age_hours > STALE_TODAY_MAX_AGE_HOURS and TODAY_WORD_PATTERN.search(headline):
        return None, 'STALE_TODAY_HEADLINE'

    matched_rules = []
    for rule in MARKET_RELEVANCE_RULES:
        if rule_matches_headline(rule, headline, headline_lower):
            matched_rules.append(rule)
    # Physical infrastructure incidents can lack the broad market keywords.
    # Keep all preceding safety/freshness filters and the impact-score gate.
    if critical_market_event(headline) == (True, 'energy_transport_disruption'):
        supply_rule = next(rule for rule in MARKET_RELEVANCE_RULES if rule['category'] == 'geopolitics_supply')
        if supply_rule not in matched_rules:
            matched_rules.append(supply_rule)
    if not matched_rules:
        return None, 'MARKET_IMPACT_LOW'
    multi_topic_calendar = (
        re.search(r'(물가|cpi|pce|인플레이션|inflation)', headline, re.I)
        and re.search(r'(금통위|한국은행|중앙은행|연준|fed|fomc|금리)', headline, re.I)
        and re.search(r'(tsmc|반도체|실적)', headline, re.I)
        and re.search(r'(코스피|코스닥|나스닥|nasdaq|s&p|sp500|다우|dow|지수|선물|futures?)', headline, re.I)
    )
    multi_asset_macro_relief = (
        re.search(r'(물가|cpi|pce|인플레이션|inflation)', headline, re.I)
        and re.search(r'(호재|완화|둔화|낮아|하락|cool|ease|soft)', headline, re.I)
        and re.search(r'(주식|증시|지수|stock|equity).{0,40}(채권|국채|bond|treasury)|(채권|국채|bond|treasury).{0,40}(주식|증시|지수|stock|equity)', headline, re.I)
    )
    if multi_asset_macro_relief:
        matched_rules.sort(key=lambda rule: 0 if rule.get('category') == 'macro' else 1)
    elif multi_topic_calendar:
        matched_rules.sort(key=lambda rule: 0 if rule.get('category') == 'market_event' else 1)
    elif has_bellwether_company_context(full_text):
        matched_rules.sort(key=lambda rule: 0 if rule.get('category') == 'bellwether_company' else 1)


    is_critical, critical_reason = critical_market_event(headline)

    primary = matched_rules[0]
    tags: list[str] = []
    related_factors: list[str] = []
    for rule in matched_rules:
        for tag in rule['tags']:
            if tag not in tags:
                tags.append(tag)
        for factor in rule['relatedFactors']:
            if factor not in related_factors:
                related_factors.append(factor)
    target = target_from_headline(headline, primary['target'])
    impact = market_impact_components(headline, source_name, matched_rules, age_hours)
    if is_critical:
        impact['marketImpactScore'] = min(100.0, impact['marketImpactScore'] + 12.0)
    if impact['marketImpactScore'] < MARKET_IMPACT_THRESHOLD:
        return None, 'COMPANY_ENFORCEMENT_NO_BROAD_MARKET_LINK' if impact.get('isolatedCompanyEnforcement') else 'MARKET_IMPACT_SCORE_BELOW_THRESHOLD'

    quality_score = 0.62 + (impact['marketImpactScore'] / 100.0) * 0.28
    quality_score -= min(max(age_hours, 0) / 72.0, 0.20)
    if is_critical:
        quality_score += 0.10
    if source_name in {'연합뉴스', 'MBC 뉴스', 'YTN', 'Reuters', 'Yahoo Finance'}:
        quality_score += 0.05

    why = primary['why']
    if inflation_relief_signal(headline):
        why = '물가 부담이 낮아지면 금리 압박이 줄어 시장 부담을 덜 수 있습니다.'
    elif inflation_stress_signal(headline):
        why = '물가가 높으면 금리 인하가 늦어질 수 있습니다. 그래서 주식시장에는 부담입니다.'
    elif hormuz_transit_reopening_signal(headline):
        why = '호르무즈 통행 회복은 유가와 공급 불안이 줄 수 있는 부담 완화 단서입니다.'
    elif not multi_topic_calendar and impact.get('hasBellwetherCompanyContext'):
        why = '지수 비중이 큰 대표기업 뉴스라 개별 종목 판단이 아니라 시장 온도 근거로 봅니다.'
    elif impact['singleBrandEvent'] and impact['hasListedCompanyContext']:
        why = '단일 브랜드 이슈라도 실적·수출·업종·주가 맥락이 확인되어 시장 온도 참고 뉴스로 분류했습니다.'
    return {
        'category': primary['category'],
        'categoryLabel': primary['label'],
        'impactTarget': target,
        'impactTone': market_burden_tone(headline, headline_tone(headline)),
        'tags': tags[:4] or ['뉴스'],
        'relatedFactors': related_factors or ['news'],
        'whyImportant': why,
        'scoreAnchor': 'market_impact_formula_v1',
        'qualityScore': round(max(0.0, min(1.0, quality_score)), 3),
        'marketImpactScore': impact['marketImpactScore'],
        'marketImpactComponents': impact,
        'critical': is_critical,
        'criticalReason': critical_reason,
        'priorityTier': 'CRITICAL' if is_critical else 'STANDARD',
    }, 'PASS'


def parse_date(value: str | None) -> str | None:
    if not value:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')
    except Exception:
        return None


def safe_public_news_url(value: Any) -> str | None:
    """Accept only public HTTPS links without credentials or local addresses."""
    url = str(value or '').strip()
    if not url or any(ord(char) < 32 or ord(char) == 127 for char in url):
        return None
    try:
        parsed = urllib.parse.urlparse(url)
        _ = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() != 'https' or not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    hostname = parsed.hostname.rstrip('.').lower()
    if hostname == 'localhost' or hostname.endswith(('.localhost', '.local')):
        return None
    try:
        if not ipaddress.ip_address(hostname).is_global:
            return None
    except ValueError:
        pass
    return url


def fetch_feed(feed: dict[str, str], *, timeout: int, limit: int) -> dict[str, Any]:
    """Retry a transient transport failure once, not filtering/empty results.

    Authentication and rate-limit responses are not retried immediately.
    Never expand the source list or relax article-quality gates to fill a quota.
    """
    first_error = None
    for attempt in (1, 2):
        result = _fetch_feed_once(feed, timeout=timeout, limit=limit)
        result['attemptCount'] = attempt
        if first_error:
            result['firstErrorType'] = first_error
        if attempt == 2 or not result.get('retryable'):
            return result
        first_error = result.get('error')
        time.sleep(0.5)
    raise AssertionError('unreachable RSS retry state')


def _fetch_feed_once(feed: dict[str, str], *, timeout: int, limit: int) -> dict[str, Any]:
    feed_url = safe_public_news_url(feed.get('url'))
    if not feed_url:
        return {
            'sourceId': feed['sourceId'],
            'label': feed.get('label'),
            'region': feed.get('region'),
            'status': 'invalid_url',
            'urlHost': '',
            'items': [],
        }
    request = urllib.request.Request(feed_url, headers={'User-Agent': USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(1_000_000)
        root = ET.fromstring(raw)
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for node in root.findall('.//item'):
            title = clean_text(node.findtext('title'))
            link = safe_public_news_url(clean_text(node.findtext('link')))
            published_at = parse_date(node.findtext('pubDate'))
            source_name = feed.get('sourceName') or feed.get('label', 'RSS').split('—')[0].strip()
            if not title or not link:
                continue
            dedupe_key = title.lower()
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            items.append({
                'headline': title,
                'sourceName': source_name,
                'publishedAt': published_at,
                'url': link,
                'sourceId': feed['sourceId'],
                'region': feed.get('region') or ('US' if 'us' in feed['sourceId'] else 'KR'),
                'provider': OFFICIAL_RELEASE_PROVIDER if feed['sourceId'].startswith('official:') else 'public-rss',
                'licenseNote': feed.get('licenseNote') or 'public RSS headline cache only; no body or image scraping',
            })
        # RSS ordering is not a freshness contract. Inspect the already bounded
        # response before applying the per-feed cap, otherwise late-listed
        # breaking stories can never reach relevance/importance selection.
        items.sort(key=lambda item: item.get('publishedAt') or '', reverse=True)
        items = items[:max(0, limit)]
        return {'sourceId': feed['sourceId'], 'label': feed.get('label'), 'region': feed.get('region'), 'status': 'ok' if items else 'empty', 'urlHost': urllib.parse.urlparse(feed_url).netloc, 'items': items}
    except Exception as error:
        retryable = (
            error.code in {500, 502, 503, 504} if isinstance(error, urllib.error.HTTPError)
            else isinstance(error, (urllib.error.URLError, TimeoutError, ConnectionResetError))
        )
        return {'sourceId': feed['sourceId'], 'label': feed.get('label'), 'region': feed.get('region'), 'status': 'error', 'urlHost': urllib.parse.urlparse(feed_url).netloc, 'error': type(error).__name__, 'retryable': retryable, 'items': []}


def categorize(headline: str) -> tuple[str, str, list[str]]:
    text = headline.lower()
    tags: list[str] = []
    target = 'market'
    tone = 'neutral'
    if any(token in headline for token in ['코스피', '코스닥', '원/달러', '원달러', '환율', '삼성전자', '하이닉스']):
        target = 'kr'
    if any(token in text for token in ['s&p', 'nasdaq', 'qqq', 'spy', 'soxx', 'smh', 'fed', 'treasury']):
        target = 'us'
    if any(token in headline for token in ['반도체', 'AI']) or any(token in text for token in ['semiconductor', 'chip', 'ai']):
        tags.append('반도체')
    if any(token in headline for token in ['환율', '원달러', '달러']) or 'dollar' in text:
        tags.append('환율')
    if any(token in headline for token in ['금리', '연준']) or any(token in text for token in ['fed', 'yield', 'treasury', 'rate']):
        tags.append('금리')
    if any(token in headline for token in ['코스피', '코스닥', '나스닥', 'S&P']) or any(token in text for token in ['nasdaq', 's&p', 'market', 'stocks']):
        tags.append('지수')
    if any(token in headline for token in ['상승', '강세', '반등']) or any(token in text for token in ['rally', 'rise', 'gain', 'higher']):
        tone = 'positive'
    if any(token in headline for token in ['하락', '약세', '급락', '부담']) or any(token in text for token in ['fall', 'drop', 'lower', 'risk']):
        tone = 'negative'
    return target, tone, tags or ['뉴스']


CRITICAL_ITEM_LIMIT = 5
# Machine-translated aggregators and non-market outlets stay eligible but never
# lead as "critical" market news.
LOW_TRUST_NEWS_SOURCES = re.compile(r'vietnam\.vn|laodong|위키리크스한국|토큰포스트|tokenpost|fakti\.bg', re.I)
PROMOTIONAL_HEADLINE = re.compile(r'(?:이|이런)\s*(?:AI\s*)?(?:전략|종목)들?은\s*\+?\d|지금\s*사야|추천\s*종목|수익률\s*\+?\d+%\s*달성', re.I)
MARKET_LINK_TERMS = re.compile(
    r'유가|원유|석유|정유|해협|유조선|송유관|가스|LNG|공급망|증시|주가|코스피|코스닥|나스닥|다우|S&P|지수|환율|달러|원화|'
    r'금리|국채|물가|CPI|연준|FOMC|한은|관세|수출|반도체|휴전|제재|봉쇄|'
    r'\b(?:oil|crude|refiner\w*|pipelines?|tankers?|hormuz|strait|lng|stocks?|shares|index|yields?|rates?|'
    r'inflation|tariffs?|exports?|semiconductors?|chips?|dollar|currency|treasur\w*|fed|ceasefire|sanctions?|blockade)\b',
    re.I,
)
HEADLINE_SECTION_TAIL = re.compile(r'\s*[:|]\s*(?:국제|경제|정치|사회|산업|증권|금융|세계|월드|IT|오피니언)\s*$')


def strip_headline_tail(headline: str, source_name: str) -> str:
    text = HEADLINE_SECTION_TAIL.sub('', headline or '').strip()
    if source_name:
        text = re.sub(rf'\s*[-–|]\s*{re.escape(source_name)}\s*$', '', text).strip()
    return text or headline


def refine_selection_quality(item: dict[str, Any]) -> dict[str, Any]:
    item = dict(item)
    source_name = str(item.get('sourceName') or '')
    for field in ('headline', 'displayHeadline'):
        if isinstance(item.get(field), str):
            item[field] = strip_headline_tail(item[field], source_name)
    text = f"{item.get('originalHeadline') or ''} {item.get('headline') or ''} {item.get('displayHeadline') or ''}"
    demote = None
    if LOW_TRUST_NEWS_SOURCES.search(source_name):
        demote = 'low_trust_source'
    elif PROMOTIONAL_HEADLINE.search(text):
        demote = 'promotional_headline'
    elif item.get('critical') and not MARKET_LINK_TERMS.search(text):
        demote = 'no_market_link'
    if demote:
        item['qualityScore'] = round(max(0.0, float(item.get('qualityScore') or 0) - 0.15), 3)
        if item.get('critical'):
            item['critical'] = False
            item['priorityTier'] = 'STANDARD'
            item['criticalReason'] = None
        item['selectionNote'] = demote
    return item


def headline_tokens(item: dict[str, Any]) -> set[str]:
    text = f"{item.get('displayHeadline') or item.get('headline') or ''} {item.get('originalHeadline') or ''}".lower()
    tokens = set(re.findall(r'[가-힣]{2,}|[a-z][a-z0-9&-]{3,}|\d+(?:\.\d+)?%?', text))
    return tokens - {'속보', '단독', '종합', '뉴스', 'news', '관련', '대한', '위한', '이후', '오늘', '내일', 'with', 'from', 'after', 'over'}


HEADLINE_STATE_MARKERS = {
    'up': re.compile(r'상승|급등|오름|오른|반등|강세|\b(?:rise[sn]?|rising|rall(?:y|ies)|gains?|jumps?|surges?|climbs?|higher)\b', re.I),
    'down': re.compile(r'하락|급락|내림|내린|약세|떨어|\b(?:falls?|fell|drops?|slides?|slumps?|tumbles?|lower|plunges?)\b', re.I),
    'open': re.compile(r'출발|개장|장초반|\bopens?\b', re.I),
    'midday': re.compile(r'장중|오전장|오후장|\bmidday\b', re.I),
    'close': re.compile(r'마감|\b(?:close[sd]?|ends?|ended)\b', re.I),
    'hike': re.compile(r'인상|\bhikes?\b', re.I),
    'cut': re.compile(r'인하|\bcuts?\b', re.I),
    'hold': re.compile(r'동결|\b(?:holds?|unchanged)\b', re.I),
}


def headline_state(item: dict[str, Any]) -> frozenset[str]:
    """Direction and trading-stage markers; reports that differ here are different updates."""
    text = f"{item.get('displayHeadline') or ''} {item.get('headline') or ''} {item.get('originalHeadline') or ''}"
    return frozenset(name for name, pattern in HEADLINE_STATE_MARKERS.items() if pattern.search(text))


# "…관건"- IBK / "…" -하나증권: a quoted house view ends with the house name after a dash.
REPORT_ATTRIBUTION = re.compile(r'["”\'’]\s*[-–—]\s*([A-Za-z가-힣&][A-Za-z0-9가-힣&.\s]{0,15}?)\s*$')
# A figure with its unit ("310억", "16조원", "25bp", "0.67%") names one fact; bare numbers ("나스닥100", "21일") do not.
HEADLINE_FIGURE = re.compile(r'(\d[\d,]*(?:\.\d+)?)\s*(조|억|만|bp|%|달러|원|배)', re.I)
# A date in the headline ("10일", "12월", "12/17") is part of the fact: two calls for different days are two updates.
HEADLINE_DATE = re.compile(r'(\d{1,2})\s*(월|일)(?![가-힣])|(\d{1,2})\s*/\s*(\d{1,2})(?!\d)')
# What a story is about: a market, index or asset. Stories that share a figure but not this are different stories
# (Codex 12-04: "코스피 0.67% 상승…" and "코스닥 0.67% 상승…" are two updates).
HEADLINE_SUBJECT = re.compile(
    r'코스피|코스닥|나스닥|다우|s\s*&\s*p|닛케이|니케이|항셍|상하이|선전|대만|유로\s*스톡스|닥스|러셀|필라델피아|반도체지수|'
    r'원\s*/\s*달러|원·달러|원달러|환율|엔화|위안|유로화|달러인덱스|달러화|국채|국고채|금리|유가|wti|브렌트|금값|금\s*가격|은값|구리|'
    r'비트코인|이더리움|kospi|kosdaq|nasdaq|dow|nikkei|hang\s*seng|treasur(?:y|ies)|yields?|oil|gold|bitcoin', re.I)
INDEX_NAME_NUMBER = re.compile(r's\s*&\s*p\s*500|sp500|나스닥\s*100|nasdaq\s*100|코스피\s*200|kospi\s*200|러셀\s*2000|russell\s*2000', re.I)


def report_attribution(item: dict[str, Any]) -> str | None:
    text = str(item.get('originalHeadline') or item.get('headline') or item.get('displayHeadline') or '')
    match = REPORT_ATTRIBUTION.search(text)
    return re.sub(r'\s+', '', match.group(1)).lower() if match else None


def headline_figures(item: dict[str, Any]) -> frozenset[str]:
    text = f"{item.get('displayHeadline') or item.get('headline') or ''} {item.get('originalHeadline') or ''}"
    text = INDEX_NAME_NUMBER.sub(' ', text)
    return frozenset(f"{number.replace(',', '')}{unit.lower()}" for number, unit in HEADLINE_FIGURE.findall(text))


def headline_dates(item: dict[str, Any]) -> frozenset[str]:
    text = f"{item.get('displayHeadline') or item.get('headline') or ''} {item.get('originalHeadline') or ''}"
    dates = set()
    for day, unit, month, mday in HEADLINE_DATE.findall(text):
        dates.add(f'{int(day)}{unit}' if day else f'{int(month)}/{int(mday)}')
    return frozenset(dates)


def headline_subjects(item: dict[str, Any]) -> frozenset[str]:
    text = f"{item.get('displayHeadline') or item.get('headline') or ''} {item.get('originalHeadline') or ''}"
    text = INDEX_NAME_NUMBER.sub(lambda m: re.sub(r'\d+', '', m.group(0)), text)
    return frozenset(re.sub(r'\s+', '', m.group(0)).lower() for m in HEADLINE_SUBJECT.finditer(text))


def subjects_agree(item: dict[str, Any], other: dict[str, Any]) -> bool:
    """Same market/asset, or one copy leaves it out ("FOMC 인상 선반영" vs "FOMC 금리 인상 선반영"); never two different ones."""
    subjects, other_subjects = headline_subjects(item), headline_subjects(other)
    return subjects <= other_subjects or other_subjects <= subjects


def same_report_or_event(item: dict[str, Any], tokens: set[str], other: dict[str, Any], other_tokens: set[str]) -> bool:
    """News 12-04: two outlets' copies of one report or one event, worded differently.

    - The same house's quoted view ("…선반영…점도표"- IBK in 이데일리 and 한국경제): same attribution and
      three or more shared words. One copy may leave out a figure ("25bp"), never state a different one.
    - The same event with its own figure ("310억 달러" 관세 환급 소송, "16조원" 나스닥100 편입): a shared
      figure-with-unit, no conflicting figure, and three or more shared words.
    Direction/stage markers must still agree (checked by the caller).
    """
    figures, other_figures = headline_figures(item), headline_figures(other)
    if not (figures <= other_figures or other_figures <= figures):
        return False
    # Codex 12-04: "…12월 10일" and "…12월 17일" from the same house are two calls; a copy may leave a date out.
    dates, other_dates = headline_dates(item), headline_dates(other)
    if not (dates <= other_dates or other_dates <= dates):
        return False
    words = {token for token in tokens if not token[0].isdigit()}
    other_words = {token for token in other_tokens if not token[0].isdigit()}
    shared_words = words & other_words
    attribution = report_attribution(item)
    if attribution and attribution == report_attribution(other):
        shared_words.discard(attribution)
        return len(shared_words) >= 3
    # "2%" or "3배" alone recurs across unrelated wraps; an amount ("310억") or a decimal rate ("0.67%") does not.
    distinctive = {figure for figure in figures & other_figures if not re.fullmatch(r'\d{1,2}(?:%|배)', figure)}
    # A shared figure only names one event when the stories are about the same market or asset (Codex 12-04).
    if not subjects_agree(item, other):
        return False
    return bool(distinctive) and len(shared_words) >= 3


def collapse_near_duplicate_headlines(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Keep one card per reported event: same-day reports sharing most salient words."""
    kept: list[tuple[dict[str, Any], set[str]]] = []
    dropped = 0
    for item in items:
        tokens = headline_tokens(item)
        state = headline_state(item)
        headline = str(item.get('originalHeadline') or item.get('headline') or '')
        # Energy incidents and grouped related reports have their own event
        # identity rules (count, vessel, date, state); never merge them here.
        if is_energy_supply_headline(headline) or tanker_incident_key(headline, item.get('publishedAt')) \
                or str(item.get('issueClusterKey') or '').startswith('issue:related:'):
            kept.append((item, set()))
            continue
        day = str(item.get('publishedAt') or '')[:10]
        duplicate = False
        for other, other_tokens in kept:
            if abs((parse_news_day(day) - parse_news_day(str(other.get('publishedAt') or '')[:10])).days) > 1:
                continue
            if not other_tokens:
                continue
            if state != headline_state(other):
                continue  # e.g. 상승 출발 vs 하락 마감: an opening and a closing observation
            if not subjects_agree(item, other):
                continue  # 코스피 vs 코스닥 with the same wording are two markets' updates (Codex 12-04)
            if same_report_or_event(item, tokens, other, other_tokens):
                duplicate = True
                other['relatedReportCount'] = int(other.get('relatedReportCount') or 1) + 1
                break
            numbers = {token for token in tokens if token[0].isdigit()}
            other_numbers = {token for token in other_tokens if token[0].isdigit()}
            if numbers != other_numbers:
                continue  # different counts, rates or dates are different updates
            shared = tokens & other_tokens
            smaller = min(len(tokens), len(other_tokens)) or 1
            if len(shared) >= 5 and len(shared) / smaller >= 0.7:
                duplicate = True
                other['relatedReportCount'] = int(other.get('relatedReportCount') or 1) + 1
                break
        if duplicate:
            dropped += 1
            continue
        kept.append((item, tokens))
    return [item for item, _ in kept], dropped


def parse_news_day(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return datetime(1970, 1, 1)


def cap_critical_items(items: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """A "critical" badge means something only when it stays rare."""
    kept = 0
    out = []
    for item in items:
        if item.get('critical'):
            if kept >= limit:
                item = {**item, 'critical': False, 'priorityTier': 'STANDARD', 'criticalReason': None,
                        'selectionNote': item.get('selectionNote') or 'critical_cap'}
            else:
                kept += 1
        out.append(item)
    return out


def normalize_items(feed_results: list[dict[str, Any]], max_items: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    seen_display_headlines: set[str] = set()
    filtered_reasons: dict[str, int] = {}
    official_reserve: list[dict[str, Any]] = []
    for result in feed_results:
        for item in result.get('items', []):
            headline = item['headline']
            if looks_suspicious_headline(headline):
                filtered_reasons['SUSPICIOUS_HEADLINE'] = filtered_reasons.get('SUSPICIOUS_HEADLINE', 0) + 1
                continue
            if not source_name_is_ko_or_en(item.get('sourceName')):
                filtered_reasons['NON_KO_EN_SOURCE_NAME'] = filtered_reasons.get('NON_KO_EN_SOURCE_NAME', 0) + 1
                continue
            safe_url = safe_public_news_url(item.get('url'))
            if not safe_url:
                filtered_reasons['UNSAFE_OR_INVALID_URL'] = filtered_reasons.get('UNSAFE_OR_INVALID_URL', 0) + 1
                continue
            key = news_dedupe_key(item)
            if key in seen:
                filtered_reasons['DUPLICATE'] = filtered_reasons.get('DUPLICATE', 0) + 1
                continue
            seen.add(key)
            if str(item.get('sourceId') or '').startswith('official:'):
                card, reason = official_release_card(item, safe_url)
                if card is None:
                    filtered_reasons[reason] = filtered_reasons.get(reason, 0) + 1
                    if reason == 'OFFICIAL_RELEASE_STALE':
                        old_card, _ = official_release_card(item, safe_url, ignore_age=True)
                        if old_card is not None:
                            official_reserve.append(old_card)
                else:
                    out.append(card)
                continue
            relevance, reason = classify_relevance(headline, item.get('sourceName') or result.get('label') or 'RSS', item.get('publishedAt'))
            if not relevance:
                filtered_reasons[reason] = filtered_reasons.get(reason, 0) + 1
                continue
            translated_headline = koreanize_english_headline(headline)
            if translated_headline and not has_korean(headline) and not translation_keeps_direction_place_and_event(
                headline, translated_headline, item.get('sourceName') or result.get('label') or ''
            ):
                filtered_reasons['TRANSLATION_CONTRADICTS_SOURCE'] = filtered_reasons.get('TRANSLATION_CONTRADICTS_SOURCE', 0) + 1
                continue
            if has_divergent_index_moves(headline) and not has_korean(headline):
                translated_headline = '주요 지수 등락 엇갈림…지수별 가격 흐름 확인'
            release = inflation_release(headline)
            if release and release['deniedComparison'] and not has_korean(headline):
                translated_headline = f"{release['metric'].upper()} 물가 예상치 비교 주장 부정·실제 발표 확인"
            if release and release['surprise'] != 'unknown' and not has_korean(headline):
                translated_headline = f"{release_country_ko(release)}{release['metric'].upper()} 물가 예상 {'하회·금리 부담 완화 신호' if release['surprise'] == 'below' else '상회·금리 부담 신호'}"
            if has_korean(headline):
                display_headline = cause_aware_display_headline(headline, headline)
            else:
                display_headline = translated_headline
            if not has_korean(headline) and not translated_headline:
                filtered_reasons['UNTRANSLATED_ENGLISH_HEADLINE'] = filtered_reasons.get('UNTRANSLATED_ENGLISH_HEADLINE', 0) + 1
                continue
            if (translated_headline and not has_korean(headline) and translated_headline == english_big_move_fact_headline(headline)
                    and not BIG_MOVE_TRUSTED_SOURCES.search(f"{item.get('sourceName') or ''} {result.get('label') or ''}")):
                filtered_reasons['BIG_MOVE_UNTRUSTED_SOURCE'] = filtered_reasons.get('BIG_MOVE_UNTRUSTED_SOURCE', 0) + 1
                continue
            if not has_korean(headline) and ERASED_GAINS_SOURCE.search(headline) and not re.search(r'correction|bear\s+market', headline, re.I):
                # QA 2026-11-22: app 1.0.27 rebuilds the title of an English card from the source and reads the "gains"
                # in "2026 gains erased" as a rise (card shown as 좋음 on a −5% day), whatever the server title says.
                # Korean reports of the same close carry the fact. Lift once 1.0.28 (newsSemanticDirection fix) is out.
                filtered_reasons['ERASED_GAINS_ENGLISH_APP_MISREAD'] = filtered_reasons.get('ERASED_GAINS_ENGLISH_APP_MISREAD', 0) + 1
                continue
            translated_from_english = bool(translated_headline and not has_korean(headline))
            mixed_company_signal = broad_index_up_company_mixed_signal(headline) or broad_index_up_company_mixed_signal(display_headline or headline)
            final_impact_tone = 'neutral' if mixed_company_signal else market_burden_tone(headline, relevance['impactTone'])
            if final_impact_tone == 'neutral' and not mixed_company_signal:
                final_impact_tone = market_burden_tone(display_headline or headline, relevance['impactTone'])
            display_impact_tone = market_burden_tone(display_headline or headline, final_impact_tone)
            if not mixed_company_signal and display_impact_tone in {'positive', 'negative'} and display_impact_tone != final_impact_tone:
                final_impact_tone = display_impact_tone
            if mixed_inflation_relief_rate_burden_signal(f'{headline} {display_headline or ""}'):
                final_impact_tone = 'neutral'
            # Source fact lock: a generated display phrase may not reverse the original event.
            fact_tone = factual_market_tone(headline)
            if fact_tone is not None:
                final_impact_tone = fact_tone
                if has_korean(headline):
                    display_headline = headline
                else:
                    release = inflation_release(headline)
                    if release and release['surprise'] != 'unknown':
                        display_headline = f"{release_country_ko(release)}{release['metric'].upper()} 물가 예상 {'하회·금리 부담 완화 신호' if release['surprise'] == 'below' else '상회·금리 부담 신호'}"
            final_why = tone_aligned_why(headline, display_headline or headline, relevance['whyImportant'], final_impact_tone)
            giveback_tone = index_giveback_tone(headline)
            if giveback_tone is not None:
                final_impact_tone = giveback_tone
                if has_korean(headline):
                    display_headline = headline
                final_why = {
                    'neutral': '장 초반 상승폭을 반납했습니다. 현재 등락률이나 마감 방향이 확인되지 않으면 상승 지속이나 하락 전환으로 단정하지 않습니다.',
                    'negative': '상승폭을 반납한 뒤 하락 전환 또는 하락 마감이 전해졌습니다. 장 초반 상승과 이후 약세를 구분합니다.',
                    'positive': '상승폭을 반납했지만 최종적으로 상승 마감했습니다. 장중 흔들림과 마감 방향을 구분합니다.',
                }[giveback_tone]
            if coordinated_oil_yield_easing(headline) and directly_observed_index_rise(headline):
                final_impact_tone = 'positive'
                final_why = '주가지수는 상승했고 유가와 국채 금리는 하락했습니다. 비용 부담 완화와 지수 반응을 함께 확인합니다.'
            energy_state = energy_supply_state(headline)
            if energy_export_response(headline):
                final_impact_tone = 'neutral'
                final_why = '시설 공격 이후 수출 확대 대응이 나왔습니다. 실제 공급 회복량과 남은 차질을 함께 확인합니다.'
            elif energy_supply_risk(headline):
                final_impact_tone = 'negative'
                final_why = '에너지 공급 차질 우려는 물가와 기업 비용 부담을 키울 수 있습니다. 실제 공급량과 유가 반응은 별도로 확인합니다.'
            elif energy_state == 'denied' and fact_tone == 'positive':
                pass  # de-escalation with a reported oil fall or index rise (fact lock above) stays positive
            elif energy_state == 'denied':
                final_impact_tone = 'neutral'
                final_why = '시설 피격 또는 공급 차질 주장이 부인·사실무근으로 전해졌습니다. 실제 가동과 공급량은 별도로 확인합니다.'
            elif energy_state in ('mixed', 'recovery'):
                final_impact_tone = 'neutral'
                final_why = '공급 차질과 회복·반대 소식을 구분하고 실제 시설 가동과 공급량을 확인합니다. 시장 방향은 단정하지 않습니다.'
            elif energy_supply_recovery_in_progress(headline) and not explicit_oil_price_directions(headline):
                final_impact_tone = 'neutral'
                final_why = '복구 작업이 진행·예정·시도 단계여서 완료 회복으로 보지 않습니다. 실제 피해·차질과 가동 상태를 확인합니다.'
            if is_energy_supply_headline(headline) and not explicit_oil_price_directions(headline):
                if has_korean(headline) and explicit_oil_price_directions(display_headline or ''):
                    display_headline = headline
                if explicit_oil_price_directions(final_why):
                    final_why = '공급 상황과 통항·운송 비용은 실제 유가 움직임과 나누어 확인합니다. 이 보도만으로 유가 방향을 단정하지 않습니다.'
                    if energy_state == 'unknown':
                        final_impact_tone = 'neutral'
            if news_tone_explanation_conflict(final_impact_tone, final_why):
                filtered_reasons['TONE_EXPLANATION_CONFLICT'] = filtered_reasons.get('TONE_EXPLANATION_CONFLICT', 0) + 1
                continue
            display_key = normalized_news_topic_text({'displayHeadline': display_headline or headline, 'headline': ''})
            display_keys = {display_key}
            if energy_supply_risk(headline):
                # The incident key separates real updates, but two incident keys that render the very same
                # template title ("호르무즈 원유 공급 공격 소식…" twice on 11-19) are one card to the reader.
                display_keys = {tanker_incident_key(headline, item.get('publishedAt')) or active_energy_display_key(headline),
                                'shown:' + display_key}
            else:
                display_keys = {display_key, 'shown:' + display_key}
            if display_keys & seen_display_headlines:
                filtered_reasons['DUPLICATE_DISPLAY_HEADLINE'] = filtered_reasons.get('DUPLICATE_DISPLAY_HEADLINE', 0) + 1
                continue
            seen_display_headlines.update(display_keys)
            oil_relief_compatibility_title = bool(
                has_korean(headline)
                and display_headline
                and display_headline.startswith('유가 부담 완화 · ')
            )
            published_headline = display_headline if oil_relief_compatibility_title else headline
            original_headline = headline if (
                translated_from_english
                or (display_headline and display_headline != headline and not oil_relief_compatibility_title)
            ) else None
            out.append({
                'headline': published_headline,
                'displayHeadline': display_headline or headline,
                'originalHeadline': original_headline,
                'language': 'en' if translated_from_english else 'ko',
                'translationNote': '해외 원문 제목을 한국어로 옮긴 시장 온도 요약입니다.' if translated_from_english else None,
                'sourceName': item.get('sourceName') or result.get('label') or 'RSS',
                'publishedAt': item.get('publishedAt'),
                'url': safe_url,
                'impactTarget': relevance['impactTarget'],
                'impactTone': final_impact_tone,
                'category': relevance['category'],
                'categoryLabel': relevance['categoryLabel'],
                'tags': relevance['tags'],
                'relatedFactors': relevance['relatedFactors'],
                'whyImportant': final_why,
                'scoreAnchor': relevance['scoreAnchor'],
                'qualityScore': relevance['qualityScore'],
                'marketImpactScore': relevance.get('marketImpactScore'),
                'marketImpactComponents': relevance.get('marketImpactComponents'),
                'critical': relevance.get('critical') is True or energy_critical(headline),
                'criticalReason': 'energy_transport_disruption' if energy_critical(headline) else relevance.get('criticalReason'),
                'priorityTier': 'CRITICAL' if energy_critical(headline) else relevance.get('priorityTier') or ('CRITICAL' if relevance.get('critical') else 'STANDARD'),
                'sourceId': item.get('sourceId') or result.get('sourceId'),
                'region': item.get('region') or result.get('region') or ('US' if relevance['impactTarget'] == 'us' else 'KR'),
                'provider': item.get('provider') or 'public-rss',
                'licenseNote': item.get('licenseNote') or 'public RSS headline cache only; no body or image scraping',
            })
    def sort_key(item: dict[str, Any]) -> tuple[int, int, float, float, int]:
        # 2026-11-24: a breaking critical story (Jensen Huang's return, Nasdaq +8%) sat under a critical oil
        # story from 15 hours earlier. Among critical cards, the last BREAKING_CRITICAL_HOURS come first.
        published = parse_utc(item.get('publishedAt'))
        breaking = bool(item.get('critical') and published
                        and (current_time() - published).total_seconds() <= BREAKING_CRITICAL_HOURS * 3600)
        return (1 if item.get('critical') else 0, 1 if breaking else 0, float(item.get('marketImpactScore') or 0), float(item.get('qualityScore') or 0), 1 if item.get('category') in {'market_event', 'macro', 'central_bank'} else 0)

    out = [refine_selection_quality(item) for item in out]
    kept_items = []
    for item in out:
        reason = english_translation_defect(item)
        if not reason:
            index_key = stale_index_intraday_key(item)
            if index_key and stale_wrap_intraday(item, index_key):
                reason = 'STALE_SESSION_INTRADAY'   # QA 2026-11-21 N11: "…at Open" after that session closed
        if reason:
            filtered_reasons[reason] = filtered_reasons.get(reason, 0) + 1
            continue
        kept_items.append(item)
    out = sorted(kept_items, key=sort_key, reverse=True)
    out = issue_capped_items(out, per_issue_limit=3)
    # The day's index close/open report is the most direct market-temperature evidence. Its score sets the
    # app's order too, and the app keeps 3 chip/Nvidia cards: on 11-18 "다우 1.64%↓" (82.1, it names Nvidia)
    # lost that place to "반도체 수출 1조 달러" (87.2). Wrap representatives start at MARKET_WRAP_SCORE_FLOOR.
    # Only the current session's reports get it: a previous close kept as the other tone's representative
    # (11-10 fixture: "결국 하락…5018 마감" from the day before a 4% rally) is not lifted above the rally.
    newest_wrap: dict[str, datetime] = {}
    for item in out:
        key = str(item.get('issueClusterKey') or '')
        published = parse_utc(item.get('publishedAt'))
        if key in MARKET_WRAP_KEYS and published and (key not in newest_wrap or published > newest_wrap[key]):
            newest_wrap[key] = published
    for item in out:
        key = str(item.get('issueClusterKey') or '')
        published = parse_utc(item.get('publishedAt'))
        current = bool(published and key in newest_wrap
                       and (newest_wrap[key] - published).total_seconds() <= MARKET_WRAP_FLOOR_WINDOW_HOURS * 3600)
        if key in MARKET_WRAP_KEYS and current and float(item.get('marketImpactScore') or 0) < MARKET_WRAP_SCORE_FLOOR:
            item['marketImpactScore'] = MARKET_WRAP_SCORE_FLOOR
            item['selectionNote'] = item.get('selectionNote') or 'market_wrap_floor'
    out = sorted(out, key=sort_key, reverse=True)
    out, near_duplicates = collapse_near_duplicate_headlines(out)
    if near_duplicates:
        filtered_reasons['NEAR_DUPLICATE_HEADLINE'] = filtered_reasons.get('NEAR_DUPLICATE_HEADLINE', 0) + near_duplicates
    out = sorted(cap_critical_items(out, CRITICAL_ITEM_LIMIT), key=sort_key, reverse=True)
    overseas_items = [item for item in out if item.get('region') == 'US']
    us_items = [item for item in out if item.get('region') == 'US' or item.get('impactTarget') == 'us']
    kr_items = [item for item in out if item.get('region') == 'KR' or item.get('impactTarget') == 'kr']
    kr_target_items = [item for item in out if item.get('impactTarget') == 'kr']
    us_target_items = [item for item in out if item.get('impactTarget') == 'us']
    balanced: list[dict[str, Any]] = []
    seen_balanced: set[str] = set()
    target_overseas = min(len(overseas_items), max(3, max_items // 3)) if max_items >= 6 else min(len(overseas_items), 1)
    target_kr = min(len(kr_items), max(4, max_items // 3)) if max_items >= 10 else min(len(kr_items), 2)
    target_us = min(len(us_items), max(4, max_items // 3)) if max_items >= 10 else min(len(us_items), 2)
    critical_items = [item for item in out if item.get('critical')]
    # When eligible macro-release stories exist, energy-event volume must not
    # consume every available slot. This does not bypass relevance/freshness.
    macro_release_items = [item for item in out if re.search(
        r'\b(?:CPI|PCE|PPI|FOMC|payrolls|unemployment)\b|소비자물가|고용지표|실업률|금리\s*(?:결정|인상|인하|동결)',
        item.get('originalHeadline') or item.get('headline') or '', re.I,
    )]
    # Topic anchors are taken only from already eligible stories. Region labels
    # alone are insufficient: US oil reports are not US index observations.
    topic_patterns = {
        'inflation': r'\b(?:CPI|PCE|PPI)\b|소비자물가',
        'employment': r'\b(?:payrolls|unemployment)\b|고용지표|비농업\s*고용|실업률',
        'policy_rate': r'\bFOMC\b|금리\s*(?:결정|인상|인하|동결)',
        'kr_indices': r'코스피|코스닥|\b(?:kospi|kosdaq)\b',
        'us_indices': r'나스닥|다우|뉴욕증시|\b(?:nasdaq|dow)\b|s&p\s*500',
    }
    anchors: list[dict[str, Any]] = []
    for topic, pattern in topic_patterns.items():
        candidates = [item for item in out if re.search(pattern, item.get('originalHeadline') or item.get('headline') or '', re.I)]
        if topic in ('kr_indices', 'us_indices'):
            # The index anchor is the market close/open report, not an earnings tally that names KOSPI.
            # Both tone representatives of a market wrap are anchored: the regional buckets take one card
            # per issue, which dropped the US close ("다우 1.64%↓") behind a futures preview on 11-18.
            wraps = [item for item in candidates if item.get('issueClusterKey') in MARKET_WRAP_KEYS]
            if wraps:
                anchors.extend(sorted(wraps, key=sort_key, reverse=True))
                continue
        if candidates:
            anchors.append(max(candidates, key=lambda item: (item.get('publishedAt') or '', sort_key(item))))
    seen_issues: set[str] = set()
    category_counts: dict[str, int] = {}
    source_counts: dict[str, int] = {}
    def add_item(item: dict[str, Any], distinct_issue: bool = False, capped: bool = True) -> bool:
        key = str(item.get('url') or item.get('headline')).lower()
        issue = str(item.get('issueClusterKey') or key)
        if key in seen_balanced or (distinct_issue and issue in seen_issues):
            return False
        category = str(item.get('category') or '')
        source = str(item.get('sourceName') or '')
        # Plan S5: no topic or source fills the page (critical cards are exempt from the topic cap).
        if capped and ((category_counts.get(category, 0) >= MAX_CARDS_PER_CATEGORY and not item.get('critical'))
                       or source_counts.get(source, 0) >= MAX_CARDS_PER_SOURCE):
            return False
        balanced.append(item)
        seen_balanced.add(key)
        seen_issues.add(issue)
        category_counts[category] = category_counts.get(category, 0) + 1
        source_counts[source] = source_counts.get(source, 0) + 1
        return True
    # Critical events should lead. Translated overseas cards get a minimum
    # presence, but the quota must not override stronger market triggers.
    critical_lead_limit = min(len(critical_items), max(4, max_items // 4))
    buckets = [
        (critical_items, critical_lead_limit, True),
        (anchors, len(anchors), False),
        (macro_release_items, min(3, max(1, max_items // 5)), True),
        (kr_items, target_kr, True),
        (us_items, target_us, True),
        (overseas_items, target_overseas, True),
        (out, max_items, True),
        (out, max_items, False),
    ]
    # Pass 1 keeps the topic/source caps. The caps are a preference, not a reason to show fewer cards:
    # pass 2 repeats the same priority order without them only while the page is short (CAPPED_REFILL).
    for capped in (True, False):
        before = len(balanced)
        for bucket, limit, distinct_issue in buckets:
            count = sum(1 for item in balanced if any(item is other for other in bucket)) if not capped else 0
            for item in bucket:
                if len(balanced) >= max_items or count >= limit:
                    break
                if add_item(item, distinct_issue, capped=capped):
                    count += 1
            if len(balanced) >= max_items:
                break
        if not capped and len(balanced) > before:
            filtered_reasons['CAPPED_REFILL'] = filtered_reasons.get('CAPPED_REFILL', 0) + len(balanced) - before
        if len(balanced) >= max_items:
            break
    if balanced and not any(item.get('impactTarget') == 'kr' for item in balanced):
        for item in kr_target_items:
            key = str(item.get('url') or item.get('headline')).lower()
            if key not in seen_balanced:
                removed = balanced.pop()
                seen_balanced.discard(str(removed.get('url') or removed.get('headline')).lower())
                balanced.append(item)
                seen_balanced.add(key)
                break
    if balanced and not any(item.get('impactTarget') == 'us' for item in balanced):
        for item in us_target_items:
            key = str(item.get('url') or item.get('headline')).lower()
            if key not in seen_balanced:
                removed = balanced.pop()
                seen_balanced.discard(str(removed.get('url') or removed.get('headline')).lower())
                balanced.append(item)
                seen_balanced.add(key)
                break
    selected = sorted(balanced[:max_items], key=sort_key, reverse=True)
    if len(selected) < OLD_APP_MIN_NEWS_ITEMS and official_reserve:
        taken = {item.get('url') for item in selected}
        for old_card in sorted(official_reserve, key=lambda c: str(c.get('publishedAt') or ''), reverse=True):
            if len(selected) >= OLD_APP_MIN_NEWS_ITEMS:
                break
            if old_card.get('url') in taken:
                continue
            taken.add(old_card.get('url'))
            old_card.setdefault('issueClusterKey', issue_cluster_key(old_card))
            selected.append(old_card)
            filtered_reasons['OFFICIAL_RELEASE_OLD_APP_PAD'] = filtered_reasons.get('OFFICIAL_RELEASE_OLD_APP_PAD', 0) + 1
    return selected, {
        'filteredReasons': filtered_reasons,
        'filteredOutCount': sum(filtered_reasons.values()),
        'balancedPolicy': 'critical_then_latest_topic_anchors_distinct_issues_then_regional_mix',
        'criticalCount': sum(1 for item in selected if item.get('critical')),
        'translatedOverseasCount': sum(1 for item in selected if item.get('region') == 'US' and item.get('originalHeadline')),
        'issueClusterCount': len({item.get('issueClusterKey') for item in selected if item.get('issueClusterKey')}),
        'anchorCoverage': {
            topic: {
                'eligibleCount': sum(bool(re.search(pattern, item.get('originalHeadline') or item.get('headline') or '', re.I)) for item in out),
                'selectedCount': sum(bool(re.search(pattern, item.get('originalHeadline') or item.get('headline') or '', re.I)) for item in selected),
            }
            for topic, pattern in topic_patterns.items()
        },
    }


HEADLINE_TAG = re.compile(r'\[[^\[\]]{1,16}\]|【[^【】]{1,16}】|\((?:종합|속보|1보|2보|상보|마감|뉴욕마감|일문일답)\d?\)')


def strip_headline_tags(text: str) -> str:
    """[속보], [종합], [뉴욕마감], [글로벌 마켓시황], (종합) carry no fact: never part of a topic key."""
    return HEADLINE_TAG.sub(' ', text)


def normalized_news_topic_text(item: dict[str, Any]) -> str:
    text = strip_headline_tags(' '.join(str(value or '') for value in [item.get('displayHeadline'), item.get('headline')])).lower()
    text = re.sub(r'["“”\'‘’….,!?|()\[\]{}<>:;·・~\-_/\\]', ' ', text)
    text = re.sub(r'\b(nyt|new york times|뉴욕타임스|美|미국|韓|한국)\b', ' ', text, flags=re.I)
    text = re.sub(r'삼전닉스', '삼성 하이닉스', text)
    text = re.sub(r'삼성전자|삼전|삼멘|삼맨', '삼성', text)
    text = re.sub(r'sk하이닉스|하이닉스|하멘|하맨', '하이닉스', text)
    return re.sub(r'\s+', ' ', text).strip()


ERASED_GAINS_SOURCE = re.compile(
    r'\bgains?\s+(?:are\s+|were\s+|have\s+been\s+)?(?:erased|wiped(?:\s+out)?|vanish\w*|evaporat\w*|gone)\b|'
    r'\b(?:erase[sd]?|wipe[sd]?\s+out|gives?\s+back|gave\s+back)\s+(?:[\w-]+\s+){0,4}gains?\b', re.I)
NOMONTH_SUFFIX = 'nomonth'
RELEASE_PREVIEW_PATTERN = re.compile(r'앞두고|앞둔|발표\s*예정|주목|촉각|관심|대기|경계|\bahead\b|preview|\bdue\b|week\s+ahead|expected\s+to', re.I)


def issue_cluster_key(item: dict[str, Any]) -> str:
    # These are topic groups, NOT proof that casualties or facilities are the
    # same. Keep material updates and originals in relatedReports below.
    source = str(item.get('originalHeadline') or item.get('headline') or '')
    published = parse_utc(item.get('publishedAt'))
    # A reported oil price move is one story per direction however many outlets explain it
    # (11-18: three "유가 반등" cards under three different keys). Ceasefire facts keep their own keys,
    # and an energy incident that reports its own count ("송유관 3곳 피격") stays a separate update.
    if OIL_PRICE_SUBJECT_PATTERN.search(source) and OIL_PRICE_MOVE_PATTERN.search(source) \
            and not INDEX_WRAP_SUBJECT_PATTERN.search(source) \
            and not counted_energy_incident(source) and not ru_ua_ceasefire_context(item) \
            and russia_ukraine_ceasefire_issue_key(item) is None:
        return OIL_PRICE_MOVE_KEY
    state = energy_supply_state(source)
    # classify_relevance already limits eligible news to the rolling 24-hour
    # window. Topic groups must not split arbitrarily at UTC midnight.
    if published and state == 'active':
        if re.search(r'호르무즈|\bhormuz\b', source, re.I) and re.search(r'유조선|\btankers?\b', source, re.I):
            return 'issue:related:hormuz_tanker_attack:rolling_24h'
        if re.search(r'후티|\bhouthi\w*\b', source, re.I) and re.search(r'사우디|\bsaudi\b', source, re.I) and re.search(r'공항|정유시설|airports?|refiner', source, re.I):
            return 'issue:related:houthi_saudi_infrastructure:rolling_24h'
    ceasefire_key = russia_ukraine_ceasefire_issue_key(item)
    if ceasefire_key:
        return ceasefire_key
    if ru_ua_ceasefire_context(item):
        title = re.sub(r'\s+', ' ', str(item.get('originalHeadline') or item.get('headline') or '')).strip().casefold()
        digest = hashlib.sha256(title.encode('utf-8')).hexdigest()
        return f'issue:related:ru_ua_ceasefire:update:{digest}'
    release = inflation_release(str(item.get('originalHeadline') or item.get('headline') or ''))
    if release and release['country'] and release['month'] and not WEEK_AHEAD_PATTERN.search(source_text := str(item.get('originalHeadline') or item.get('headline') or '')) \
            and not re.search(r'\d\s*월\s*\d\s*주', source_text):
        # QA 2026-11-21 N8/N10: one release is one card group. Splitting by surprise put the same Japan CPI
        # on the list as both '완화' and '부담'. Core and headline measures, and a denied comparison, stay apart.
        period = release['month']
        measure = 'core' if re.search(r'근원|\bcore\b', source_title := str(item.get('originalHeadline') or item.get('headline') or ''), re.I) else 'headline'
        return f"issue:release:{release['family']}:{release['country']}:{release['metric']}:{measure}:{period}{':denied' if release['deniedComparison'] else ''}"
    if release and release['country'] and not release['deniedComparison'] and re.search(r'\d+(?:\.\d+)?\s*%', source) \
            and not RELEASE_PREVIEW_PATTERN.search(source):
        # QA 2026-11-22: "일본 CPI 3.1%…12월 인상 가능성" names no release month. A reported figure is a result: it joins
        # the one dated release of that country and measure in the same list (issue_capped_items), else stands alone.
        measure = 'core' if re.search(r'근원|\bcore\b', source, re.I) else 'headline'
        return f"issue:release:{release['family']}:{release['country']}:{release['metric']}:{measure}:{NOMONTH_SUFFIX}"
    family_key = event_family_issue_key(str(item.get('originalHeadline') or item.get('headline') or ''),
                                        str(item.get('displayHeadline') or ''))
    if family_key:
        return family_key
    if re.search(r'호르무즈|\bhormuz\b', source, re.I) and not re.search(r'재개방|reopen', source, re.I) \
            and not counted_energy_incident(source):
        return HORMUZ_SECURITY_KEY
    text = normalized_news_topic_text(item)
    raw = ' '.join(str(value or '') for value in [item.get('displayHeadline'), item.get('headline'), item.get('sourceName')])
    if re.search(r'(이란|중동|호르무즈|iran|hormuz|u\s*s\s*iran|us\s*iran)', raw, re.I) and re.search(r'(유가|원유|oil|wti|협상|negotiation|talks|strait|긴장|완화)', raw, re.I):
        return 'issue:iran_oil_risk'
    if re.search(r'(s&p|s\s*p\s*500|sp500|나스닥|nasdaq|다우|dow|wall street|미국\s*주요\s*지수|뉴욕\s*증시|뉴욕\s*마감|'
                 r'3대\s*지수|美\s*증시|미국\s*증시|미\s*증시|월가|필라델피아\s*반도체)', raw, re.I) \
            and re.search(r'(선물|futures|상승|하락|약세|강세|반등|급등|급락|폭락|폭등|추락|조정\s*국면|상승분\s*(?:전부\s*|전액\s*)?반납|correction|최악의\s*(?:한\s*주|하루)|\d%\s*[↓↑]|rally|slip|edge|higher|lower|mixed|혼조|개장|마감|premarket|살린|살아)', raw, re.I):
        return 'issue:us_index_market_wrap'
    if re.search(r'(sk\s*하이닉스|하이닉스|삼성전자|삼성)', raw, re.I) and re.search(r'(시총|1위|대장주|왕좌|반도체\s*랠리)', raw, re.I):
        return 'issue:kr_semiconductor_leadership'
    # 2026-12-01 13:52: "하나증권 '반도체株 내년 1분기까지 반등…코스피 상단 8500'" joined the KOSPI wrap group and,
    # one card per tone, took the rising slot from "코스피, 외국인 '사자'에 2%대 상승" on a +2.2% day.
    # A house outlook (next year, target band) is not today's market report.
    if re.search(r'(코스피|코스닥|한국\s*증시|국내\s*증시)', raw, re.I) and re.search(r'(마감|개장|수급|외국인|기관|환율|최고치|숨고르기|급등|급락|폭락|추락|반등|회복|상승|하락|약세|강세|조정|\d[\d,]*선)', raw, re.I) \
            and not kr_wrap_is_outlook(raw):
        return 'issue:kr_market_flow'
    stop_words = {'기사', '뉴스', '오늘', '관련', '소개한', '집중조명'}
    tokens = [token for token in text.split() if len(token) >= 2 and token not in stop_words]
    return 'issue:' + '|'.join(tokens[:5])


def ru_ua_ceasefire_context(item: dict[str, Any]) -> bool:
    """Recognize RU-UA ceasefire coverage that must not fall into broad topic caps."""
    headline = ' '.join(str(item.get(field) or '') for field in (
        'originalHeadline', 'headline', 'displayHeadline',
    ))
    abbreviated_parties = bool(re.search(r'(?<![가-힣])러\s*[·/\-]\s*우(?![가-힣])', headline))
    has_russia = abbreviated_parties or bool(re.search(
        r'(러시아|러시아군|\brussia(?:n)?\b|\bmoscow\b)', headline, re.I,
    ))
    has_ukraine = abbreviated_parties or bool(re.search(
        r'(우크라이나|우크라이나군|키이우|\bukrain(?:e|ian)\b|\bkyiv\b)', headline, re.I,
    ))
    has_ceasefire = bool(re.search(r'(휴전|정전|\bcease[- ]?fire\b|\btruce\b|\barmistice\b)', headline, re.I))
    return has_russia and has_ukraine and has_ceasefire


def news_dedupe_key(item: dict[str, Any]) -> str:
    text = normalized_news_topic_text(item)
    raw = ' '.join(str(value or '') for value in [item.get('displayHeadline'), item.get('headline')])
    if all(token in text for token in ['삼성', '하이닉스', '반도체']) and re.search(r'nyt|뉴욕타임스|열풍|소개|집중조명', raw, re.I):
        return 'topic:kr_semiconductor_nyt_slang'
    url = str(item.get('url') or '').strip().lower()
    if url:
        parsed = urllib.parse.urlparse(url)
        params = urllib.parse.parse_qs(parsed.query)
        # 2.0.7: 한국은행 보도자료는 모두 .../view.do?nttId=… 라서 경로만 보면 전부 '중복'으로 잘렸다.
        article_id = (params.get('url') or params.get('u') or params.get('nttid') or [''])[0]
        if article_id:
            return f'url:{article_id.lower()}'
        if parsed.netloc and parsed.path and parsed.path != '/':
            return f"url:{parsed.netloc}{parsed.path.rstrip('/')}"
    stop_words = {'기사', '뉴스', '오늘', '관련', '소개한', '집중조명'}
    tokens: list[str] = []
    for token in text.split():
        if len(token) >= 2 and token not in stop_words and token not in tokens:
            tokens.append(token)
    return 'topic:' + '|'.join(tokens[:8])


def russia_ukraine_ceasefire_issue_key(item: dict[str, Any]) -> str | None:
    """Group only clearly confirmed RU-UA ceasefire agreements with matching places."""
    headline = ' '.join(str(item.get(field) or '') for field in (
        'originalHeadline', 'headline', 'displayHeadline',
    ))
    if re.search(r'(가자|이스라엘|하마스|레바논|이란|시리아|예멘|\bgaza\b|\bisrael\b|\bhamas\b|\blebanon\b|\biran\b|\bsyria\b|\byemen\b)', headline, re.I):
        return None

    abbreviated_parties = bool(re.search(r'(?<![가-힣])러\s*[·/\-]\s*우(?![가-힣])', headline))
    has_russia = abbreviated_parties or bool(re.search(
        r'(러시아|러시아군|\brussia(?:n)?\b|\bmoscow\b)', headline, re.I,
    ))
    has_ukraine = abbreviated_parties or bool(re.search(
        r'(우크라이나|우크라이나군|키이우|\bukrain(?:e|ian)\b|\bkyiv\b)', headline, re.I,
    ))
    if not (has_russia and has_ukraine):
        return None

    # Any denial, proposal, negotiation, implementation detail, fighting, or
    # humanitarian development is a distinct fact; keep its full-title key.
    material_or_uncertain = re.search(
        r'(?<![가-힣])(?:부인|부정|거절|거부|미합의|불발|결렬|무산|제안|제의|초안|별도|추가|협상|회담|대화|일정|시점|발효|시행|날짜|구호|대피|피난|인도주의|민간인\s*통로|공격|교전|포격|폭격|위반|파기|붕괴|깨졌|사상|피해|가능성|기대|전망|예상|관측|희망|모색|검토|촉구)|'
        r'(?:합의|동의).{0,12}(?:하지\s*않|못|않았|없|불가능|가능성|기대|전망|할까|할지|할\s*수)|휴전.{0,18}(?:아니|불가|거부|없|불투명|가능성|기대|전망|예상|관측|할까|할지)|'
        r'\b(?:den(?:y|ied|ial)|reject(?:ed|ion)?|refus(?:e|ed|al)|propos(?:e|ed|al)|offer(?:ed)?|draft|separate|another|new|negotiat\w*|talks?|meeting|schedule|timing|effective|humanitarian|aid|relief|convoy|evacuat\w*|corridor|take\s+effect|takes\s+effect|after\s+\w+\s+hours?|attack|shelling|violat\w*|breakdown|casualt\w*|injur\w*|possible|possibility|hope(?:s|d)?|expect(?:s|ed)?|likely|potential|prospect|seek(?:s|ing)?|plan(?:s|ned)?|aim(?:s|ed)?)\b|'
        r'\b(?:not|no)\b.{0,32}\b(?:agree|agreement|deal|cease[- ]?fire|truce)\b|'
        r'\b(?:agreement|deal|cease[- ]?fire|truce)\b.{0,24}\b(?:not|never)\s+(?:yet\s+)?(?:reached|achieved|concluded|secured|agreed)\b|'
        r'\b(?:may|might|could|reportedly|allegedly|unconfirmed|rumou?r)\b',
        headline, re.I,
    )
    if material_or_uncertain:
        return None
    if re.search(r'[0-9０-９]|(?:\d+\s*일|(?:1[0-2]|[1-9])\s*월|(?:월요일|화요일|수요일|목요일|금요일|토요일|일요일|오늘|내일|어제|모레|이번\s*주|다음\s*주)|(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{1,2}|\b(?:mon(?:day)?|tues(?:day)?|wed(?:nesday)?|thurs(?:day)?|fri(?:day)?|satur(?:day)?|sun(?:day)?|today|tomorrow|yesterday|this week|next week)\b)', headline, re.I):
        return None
    if not re.search(
        r'(?:휴전|정전).{0,18}(?:합의|확인|타결|성사)|(?:합의|확인|타결|성사).{0,18}(?:휴전|정전)|'
        r'(?:cease[- ]?fire|truce|armistice).{0,32}(?:agreement|agreed|confirmed|deal|reached)|'
        r'(?:agree(?:d|ment)?|confirm(?:ed|ation)?|deal|reached).{0,32}(?:cease[- ]?fire|truce|armistice)',
        headline, re.I,
    ):
        return None

    # Absence of a known warning word is not proof of equivalent facts.
    # Only complete, simple confirmation sentences may share a slot. Any
    # additional clause (including a market reaction) keeps its own card.
    title = re.sub(r'\s+', ' ', str(item.get('originalHeadline') or item.get('headline') or '')).strip().rstrip('.!。')
    korean_place = r'(?:올레시키|올레슈키|올레슈카|헤르손주?|자포리자|도네츠크|루한스크|크림반도|키이우|하르키우|하르키프|오데사|리비우)'
    korean_confirmation = (
        r'(?:러시아와\s*우크라이나(?:는)?|러\s*[·/\-]\s*우)\s*[,，]?\s*'
        r'(?:(?:멜라니아\s*트럼프\s*미국\s*영부인이\s*시작한|멜라니아\s*트럼프\s*여사\s*덕분에)\s*|'
        + korean_place + r'에서\s*)?'
        r'(?:(?:부분|국지적|국지)\s*)?휴전(?:을)?\s*'
        r'(?:합의(?:\s*확인)?|확인했습니다|확인|타결|성사)'
    )
    english_confirmation = (
        r'Russia\s+and\s+Ukraine\s+confirm(?:ed)?\s+'
        r'(?:(?:local|localized|partial)\s+)?cease[- ]?fire\s+agreement'
        r'(?:\s+in\s+(?:Oleshky|Oleshki|Kherson|Zaporizhzhia|Zaporizhia|Donetsk|Luhansk|Crimea|Kyiv|Kharkiv|Kharkov|Odesa|Odessa|Lviv))?'
    )
    if not (re.fullmatch(korean_confirmation, title, re.I) or re.fullmatch(english_confirmation, title, re.I)):
        return None

    locations = {
        'oleshky_front': r'(올레시키|올레슈키|올레슈카|олешки|олешky|\boleshky\b|\boleshki\b)',
        'kherson_front': r'(헤르손주|헤르손|\bkherson\b)',
        'zaporizhzhia_front': r'(자포리자|\bzaporizhzhia\b|\bzaporizhia\b)',
        'donetsk_front': r'(도네츠크|\bdonetsk\b)',
        'luhansk_front': r'(루한스크|\bluhansk\b)',
        'crimea_front': r'(크림반도|\bcrimea\b)',
        'kyiv': r'(키이우|\bkyiv\b)',
        'moscow': r'(\bmoscow\b)',
        'kharkiv': r'(하르키우|하르키프|\bkharkiv\b|\bkharkov\b)',
        'odesa': r'(오데사|\bodesa\b|\bodessa\b)',
        'lviv': r'(리비우|\blviv\b)',
        'saint_petersburg': r'(상트페테르부르크|\bst\.?\s*petersburg\b)',
    }
    named_places = [key for key, pattern in locations.items() if re.search(pattern, headline, re.I)]
    if len(named_places) > 1:
        return None
    # Do not merge an explicitly located report into a location-free topic.
    place = named_places[0] if named_places else 'unspecified_place'
    qualifier = 'limited' if re.search(r'(부분|국지적|국지|partial|localized|local)', headline, re.I) else 'general'
    return f'issue:related:ru_ua_ceasefire:{place}:{qualifier}:rolling_24h'


MAX_CARDS_PER_CATEGORY = 8
MAX_CARDS_PER_SOURCE = 3
KR_WRAP_OUTLOOK = re.compile(r'내년|상단|하단|목표\s*(?:치|지수)|밴드|센터장|하우스\s*뷰|연간\s*전망|\d{4}\s*년\s*전망')
# Codex #87: "내년 수요 기대에 코스피 2% 상승 마감" is today's wrap that only cites next year as a driver.
# A headline that reports today's realized move stays in the KOSPI wrap group.
# Codex #88: "내년 코스피 10% 상승 전망" - a percentage followed by a projection word is a forecast, not today's move.
KR_WRAP_REALIZED = re.compile(r'마감|장\s*중|출발|개장|\d+(?:\.\d+)?\s*%\s*(?:대\s*)?(?:상승|하락|급등|급락|오름|내림|↑|↓)'
                              r'(?!\s*(?:을|를|도|이|가)?\s*(?:전망|예상|관측|가능|목표|기대|여력|할|한다|하리|예측|점쳐))')


def kr_wrap_is_outlook(raw: str) -> bool:
    return bool(KR_WRAP_OUTLOOK.search(raw)) and not KR_WRAP_REALIZED.search(raw)
MARKET_WRAP_KEYS = {'issue:us_index_market_wrap', 'issue:kr_market_flow'}
MARKET_WRAP_RECENT_HOURS = 3.0
MARKET_WRAP_SCORE_FLOOR = 90.0
MARKET_WRAP_FLOOR_WINDOW_HOURS = 6.0
OIL_PRICE_MOVE_KEY = 'issue:oil_price_move'
HORMUZ_SECURITY_KEY = 'issue:hormuz_security'
ONE_PER_TONE_KEYS = MARKET_WRAP_KEYS | {OIL_PRICE_MOVE_KEY}
# Strikes, seizures and attacks around Hormuz are one running story; two cards keep the newest updates.
# QA 2026-11-21 N10: one event reached the list 3-4 times because the fallback key hashes each outlet's
# own title words (한은 인상 4장, 호주 실업률 2장, 가자 3장, 수출 1조 달러 3장). These families get one
# fixed key each. A rate decision keeps 2 cards (the preview and the decision); the others keep 1, and
# issue_capped_items always keeps the newest report of the group.
CENTRAL_BANK_PATTERNS = (
    ('bok', r'한은|한국은행|금통위|이창용|\bbank\s+of\s+korea\b|\bbok\b'),
    ('boj', r'일본은행|우에다|\bbank\s+of\s+japan\b|\bboj\b'),
    ('ecb', r'유럽중앙은행|\becb\b|라가르드|lagarde'),
    ('rba', r'호주중앙은행|\brba\b|reserve\s+bank\s+of\s+australia'),
)
RATE_DECISION_WORDS = re.compile(r'금리|기준금리|인상|인하|동결|\d+\s*bp\b|\brates?\b|\bhike\w*|\bcuts?\b|\bhold\w*', re.I)
LABOUR_RELEASE_WORDS = re.compile(r'실업률|고용\s*(?:지표|보고서|동향)|취업자|일자리|\bunemployment\b|\bjobless\b|\bpayrolls?\b|\bjobs\s+report\b|\bemployment\b', re.I)
LABOUR_COUNTRIES = (
    ('us', r'미국|(?-i:\bU\.?S\.?\b)|\bamerican?\b|nonfarm|비농업'),
    ('kr', r'한국|국내|통계청|\bkorea\w*'),
    ('au', r'호주|\baustralia\w*'),
    ('jp', r'일본|\bjapan\w*'),
    ('ca', r'캐나다|\bcanad\w*'),
    ('uk', r'영국|(?-i:\bU\.?K\.?\b)|\bbritain\b|\bbritish\b'),
)
EVENT_FAMILY_LIMITS = {'cb': 2, 'labour': 1, 'kr_exports': 1, 'gaza': 1, 'energy': 1, 'week_ahead': 2, 'chip_export_rules': 1}
WEEK_AHEAD_PATTERN = re.compile(r'다음\s*주|내주|\d{1,2}\s*월\s*\d\s*주\s*(?:차\s*)?(?:글로벌\s*)?(?:증시\s*)?(?:캘린더|일정|전망|경제)|'
                                r'\[\s*n\s*위크\s*\]|캘린더|핫\s*이슈|주간\s*(?:전망|일정|경제)|\bweek\s+ahead\b|\bnext\s+week\b|\bthis\s+week\b', re.I)


def event_family_issue_key(headline: str, display: str = '') -> str | None:
    text = f'{headline} {display}'
    # QA 2026-11-22: six cards were one "next week's calendar" (다음주 경제·내주 핫이슈·11월4주 캘린더·다음주 코스피·
    # Week Ahead…). A schedule preview is one group whatever event it names first; a reported result never matches.
    if WEEK_AHEAD_PATTERN.search(text) and not re.search(r'마감|급락|급등|폭락|\bclosed?\b', headline):
        return 'issue:family:week_ahead:all'
    if INDEX_WRAP_SUBJECT_PATTERN.search(text):
        return None  # an index close that names the event stays in the index wrap groups
    for bank, pattern in CENTRAL_BANK_PATTERNS:
        if re.search(pattern, text, re.I) and RATE_DECISION_WORDS.search(text):
            return f'issue:family:cb:{bank}'
    if LABOUR_RELEASE_WORDS.search(text):
        country = next((code for code, pattern in LABOUR_COUNTRIES if re.search(pattern, text, re.I)), '')
        if country:
            return f'issue:family:labour:{country}'
    if re.search(r'수출', text) and re.search(r'\d[\d,.]*\s*조\s*달러|\d[\d,.]*\s*억\s*달러|역대\s*(?:최대|최고)', text) \
            and not re.search(r'반도체\s*(?:주|株)|코스피|코스닥', text):
        return 'issue:family:kr_exports'
    if re.search(r'가자|\bgaza\b|하마스|\bhamas\b', text, re.I):
        return 'issue:family:gaza'
    # QA 2026-11-22: "美 반도체 수출규제 전면 확대…삼성" and "젠슨황發 美반도체 수출 규제에 삼성·TSCM도 부담" are one rule.
    if re.search(r'수출\s*(?:규제|통제)|\bexport\s+(?:controls?|curbs?|restrictions?|ban)\b', text, re.I) \
            and re.search(r'반도체|ai\s*칩|칩|\bchips?\b|semiconductor|nvidia|엔비디아', text, re.I):
        return 'issue:family:chip_export_rules'
    # One energy incident told by several outlets (11-18: 사우디 송유관 3장). Hormuz and counted incidents keep
    # their own keys; the facility or country names the incident.
    if energy_supply_risk(headline) and not counted_energy_incident(headline) and not re.search(r'호르무즈|\bhormuz\b', text, re.I):
        countries = (('sa', r'\bsaudi\w*|사우디|east[- ]west\s+pipeline|동서\s*송유관'), ('ly', r'\blibya\w*|리비아'),
                     ('ru', r'\brussia\w*|러시아'), ('ir', r'\biran\w*|이란'), ('iq', r'\biraq\w*|이라크'),
                     ('ca', r'\bcanad\w*|캐나다'), ('no', r'\bnorw\w*|노르웨이'))
        name = next((code for code, pattern in countries if re.search(pattern, text, re.I)), '') \
            or energy_event_identity(headline) or 'other'
        return f'issue:family:energy:{name}'
    return None


ISSUE_LIMITS = {HORMUZ_SECURITY_KEY: 2}


def issue_limit(group_key: str, default: int) -> int:
    if group_key in ISSUE_LIMITS:
        return ISSUE_LIMITS[group_key]
    if group_key.startswith('issue:release:'):
        return 1   # QA 2026-11-21: "일본 10월 CPI 2.2%" and "엔화 상승…CPI 발표로" are one release
    if group_key.startswith('issue:family:'):
        return EVENT_FAMILY_LIMITS.get(group_key.split(':')[2], default)
    return default
OIL_PRICE_SUBJECT_PATTERN = re.compile(r'국제\s*유가|유가|브렌트|\bwti\b|\b(?:oil|crude)\s+(?:prices?|futures)\b|\bbrent\b', re.I)
# "유가 급락에 3대 지수 반등" is an index close: the index wrap keys keep it.
INDEX_WRAP_SUBJECT_PATTERN = re.compile(
    r'증시|지수|코스피|코스닥|나스닥|다우|월가|뉴욕\s*마감|\b(?:s&p|nasdaq|dow|wall\s+street|stocks?|kospi)\b', re.I)
OIL_PRICE_MOVE_PATTERN = re.compile(
    r'반등|상승|하락|급등|급락|폭등|폭락|올라|내려|\d+(?:\.\d+)?\s*달러|'
    r'\b(?:rise|rises|rose|jump\w*|surge\w*|climb\w*|fall|falls|fell|drop\w*|slide\w*|slip\w*|rebound\w*|gain\w*)\b',
    re.I,
)


def counted_energy_incident(headline: str) -> bool:
    return bool(is_energy_supply_headline(headline) and re.search(r'\d+\s*(?:곳|척|명|개|기|건)', headline))


RELEASE_COUNTRY_KO = {'us': '미국 ', 'kr': '한국 ', 'jp': '일본 ', 'cn': '중국 ', 'uk': '영국 ', 'eu': '유로존 ', 'ez': '유로존 ',
                      'de': '독일 ', 'fr': '프랑스 ', 'ca': '캐나다 ', 'au': '호주 '}


def release_country_ko(release: dict[str, Any]) -> str:
    """QA 2026-11-21 N8: "CPI 물가 예상 하회" without a country read as the US release on a Japan CPI day."""
    return RELEASE_COUNTRY_KO.get(str(release.get('country') or '').lower(), '')


WRAP_INTRADAY_PATTERN = re.compile(r'장\s*초반|장중|출발|개장|선물|프리마켓|\bat\s+(?:the\s+)?open\b|\bopening\b|'
                                   r'\bpremarket\b|\bfutures\b|\bpre-market\b', re.I)
WRAP_CLOSE_PATTERN = re.compile(r'마감|종가|\bclos(?:e|es|ed|ing)\b|\bends?\b|\bended\b|\bfinish(?:es|ed)?\b', re.I)
KST_ZONE = timezone(timedelta(hours=9))


def stale_wrap_intraday(item: dict[str, Any], group_key: str, now: datetime | None = None) -> bool:
    """QA 2026-11-21 N5/N11: an open/futures report about a session that already closed is not the latest word.
    Stale when it was published before the latest close of its market (US 06:00 KST, Korea 15:30 KST) and that close
    has passed, or (Korea) when it was posted outside 08:30-15:40 KST on a weekday ("20일 장 초반 3.58% 하락" on Saturday)."""
    headline = f"{item.get('headline') or ''} {item.get('originalHeadline') or ''}"
    if not WRAP_INTRADAY_PATTERN.search(headline) or WRAP_CLOSE_PATTERN.search(headline):
        return False
    if '속보' in headline or MACRO_RELEASE_MENTION_PATTERN.search(headline):
        return False   # a release or breaking report that moved futures is news in its own right
    published = parse_utc(item.get('publishedAt'))
    if published is None:
        return False
    now_kst = (now or current_time()).astimezone(KST_ZONE)
    kst = published.astimezone(KST_ZONE)
    minutes = kst.hour * 60 + kst.minute
    close_at = {'issue:kr_market_flow': (15, 30), 'issue:us_index_market_wrap': (6, 0)}.get(group_key)
    if close_at is None:
        return False
    last_close = now_kst.replace(hour=close_at[0], minute=close_at[1], second=0, microsecond=0)
    if now_kst < last_close:
        last_close -= timedelta(days=1)
    if kst < last_close:
        return True
    if group_key == 'issue:kr_market_flow':
        return kst.weekday() >= 5 or not (8 * 60 + 30 <= minutes <= 15 * 60 + 40)
    return False


US_INDEX_NAME_PATTERN = re.compile(r'\b(?:dow|nasdaq|s&p\s*500|wall\s+street)\b|다우|나스닥|뉴욕\s*증시|미국\s*증시|s&p500', re.I)
KR_INDEX_NAME_PATTERN = re.compile(r'코스피|코스닥|\bkospi\b|\bkosdaq\b', re.I)


def stale_index_intraday_key(item: dict[str, Any]) -> str | None:
    """The wrap key an index open/futures report belongs to, whatever cluster it landed in (QA 2026-11-21 N11)."""
    headline = f"{item.get('headline') or ''} {item.get('originalHeadline') or ''}"
    if KR_INDEX_NAME_PATTERN.search(headline):
        return 'issue:kr_market_flow'
    if US_INDEX_NAME_PATTERN.search(headline):
        return 'issue:us_index_market_wrap'
    return None


KR_BRIDGE_PATTERN = re.compile(r'韓|한국\s*(?:증시|증권|주식)|국내\s*증시|코스피|코스닥|\bkospi\b', re.I)


def market_wrap_representative(reports: list[dict[str, Any]], group_key: str = '') -> dict[str, Any]:
    # QA 2026-11-21: with the 11-21 Nasdaq crash reports grouped, "美 나스닥 5%대 하락에…韓 증시 '충격파' 우려"
    # represented the US close, and the app folded it into the KOSPI card, leaving no US close card. A US close is
    # represented by a report about the US close when the group has one.
    if group_key == 'issue:us_index_market_wrap':
        pure = [item for item in reports
                if not KR_BRIDGE_PATTERN.search(str(item.get('displayHeadline') or item.get('headline') or ''))]
        reports = pure or reports
    newest = max(reports, key=lambda item: item.get('publishedAt') or '')
    newest_at = parse_utc(newest.get('publishedAt'))
    if newest_at is None:
        return newest
    recent = [
        item for item in reports
        if (published := parse_utc(item.get('publishedAt'))) is not None
        and (newest_at - published).total_seconds() <= MARKET_WRAP_RECENT_HOURS * 3600
    ] or [newest]
    return max(recent, key=lambda item: (float(item.get('marketImpactScore') or 0), item.get('publishedAt') or ''))


def join_undated_releases(keys: list[str]) -> list[str]:
    """An undated release report joins the single dated release of the same country and measure in the list."""
    out = []
    for key in keys:
        if key.endswith(':' + NOMONTH_SUFFIX):
            prefix = key[:-len(NOMONTH_SUFFIX)]
            dated = {other for other in keys if other.startswith(prefix) and not other.endswith(NOMONTH_SUFFIX)
                     and not other.endswith(':denied')}
            key = dated.pop() if len(dated) == 1 else key
        out.append(key)
    return out


def issue_capped_items(items: list[dict[str, Any]], per_issue_limit: int = 3) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for item, key in zip(items, join_undated_releases([issue_cluster_key(item) for item in items])):
        item['issueClusterKey'] = key
        groups.setdefault(key, []).append(item)
    selected_ids: set[int] = set()
    for group in groups.values():
        group_key = str(group[0].get('issueClusterKey', ''))
        is_ru_ua_ceasefire = group_key.startswith('issue:related:ru_ua_ceasefire:')
        group_limit = max(0, min(per_issue_limit, issue_limit(group_key, per_issue_limit)))
        if is_ru_ua_ceasefire:
            selected = []
            if group_limit:
                representative = max(
                    group,
                    key=lambda item: (
                        item.get('critical') is True,
                        parse_utc(item.get('publishedAt')) or datetime.min.replace(tzinfo=timezone.utc),
                        float(item.get('marketImpactScore') or 0),
                        float(item.get('qualityScore') or 0),
                    ),
                )
                selected = [representative]
        elif group_key in ONE_PER_TONE_KEYS:
            # Plan S5: one card per tone for the same close (7 reports of one US close -> 1 or 2 cards).
            # Each tone keeps its latest report, so the newest close update always survives.
            # Among the reports of that tone published within MARKET_WRAP_RECENT_HOURS of its newest, the
            # strongest one represents it: the newest alone was a weak or odd report on 11-18 (KOSPI 0 cards).
            # The tones are ranked by their representative, so a close report is never dropped for an
            # earlier futures preview of another tone (11-18: "다우 1.64%↓" lost to two previews).
            if group_key in MARKET_WRAP_KEYS:
                fresh = [item for item in group if not stale_wrap_intraday(item, group_key)]
                group = fresh or group
            tones = list(dict.fromkeys(item.get('impactTone') for item in group))
            representatives = [market_wrap_representative([item for item in group if item.get('impactTone') == tone], group_key)
                               for tone in tones]
            representatives.sort(key=lambda item: (float(item.get('marketImpactScore') or 0), item.get('publishedAt') or ''),
                                 reverse=True)
            selected = representatives[:min(2, group_limit)]
        else:
            selected = group[:group_limit]
        if selected:
            if not is_ru_ua_ceasefire and group_key not in ONE_PER_TONE_KEYS:
                latest = max(group, key=lambda item: item.get('publishedAt') or '')
                if not any(item is latest for item in selected):
                    selected[-1] = latest
            if len(group) > len(selected) and str(group[0].get('issueClusterKey', '')).startswith('issue:related:'):
                # Reduction of repetitive slots must not erase new facts.
                # Publish every source headline and URL separately; do not
                # pretend these reports corroborate one identical incident.
                related_reports = [
                    {field: item.get(field) for field in ('headline', 'originalHeadline', 'sourceName', 'publishedAt', 'url')}
                    for item in sorted(group, key=lambda row: row.get('publishedAt') or '', reverse=True)
                ]
                # Later regional selection can omit any one representative.
                # Every retained card therefore carries the full update list.
                for representative in selected:
                    representative['relatedReportCount'] = len(group)
                    representative['relatedReports'] = related_reports
                    representative['issueGrouping'] = 'related_topic_not_confirmed_same_event'
            selected_ids.update(id(item) for item in selected)
    return [item for item in items if id(item) in selected_ids]


def build_report(timeout: int, per_feed_limit: int, max_items: int, ttl_minutes: int,
                 feed_results: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if feed_results is None:
        feed_results = [fetch_feed(feed, timeout=timeout, limit=per_feed_limit) for feed in DEFAULT_FEEDS]
    items, filter_summary = normalize_items(feed_results, max_items=max_items)
    generated_at = utc_now()
    return {
        'mode': 'public_rss_headline_cache',
        'generatedAt': generated_at,
        'ttlMinutes': ttl_minutes,
        'nextRefreshAt': utc_in(ttl_minutes),
        'recommendedSchedule': NEWS_RECOMMENDED_SCHEDULE,
        'status': 'ok' if items else ('partial' if any(result.get('status') == 'ok' for result in feed_results) else 'unavailable'),
        'paidProviderEnabled': False,
        'clientDirectProviderCalls': False,
        'bodyScrapingEnabled': False,
        'imageScrapingEnabled': False,
        'selectionPolicy': 'market_temperature_evidence_only',
        'maxAgeHours': MAX_NEWS_AGE_HOURS,
        **filter_summary,
        'feedResults': feed_results,
        'items': items,
    }


def replay_report(stored: dict[str, Any], *, max_items: int = 30, ttl_minutes: int = DEFAULT_NEWS_TTL_MINUTES,
                  now: datetime | None = None) -> dict[str, Any]:
    """Rebuild the selected news from a stored report's raw feedResults, offline, at the time it was saved.

    The stored file is a previous probe output (or a news-day fixture): only feedResults and
    generatedAt/capturedAt are read. No network call is made.
    """
    feed_results = stored.get('feedResults')
    if not isinstance(feed_results, list):
        raise ValueError('stored report has no feedResults')
    pinned = now or parse_utc(stored.get('capturedAt') or stored.get('generatedAt'))
    if pinned is None:
        raise ValueError('stored report has no capturedAt/generatedAt and no --now was given')
    previous = _CLOCK_OVERRIDE
    previous_reference = os.environ.get(INDEX_REFERENCE_ENV)
    set_clock(pinned)
    # The index levels the live run had (a fixture stores them as indexReference); none -> no number check.
    os.environ[INDEX_REFERENCE_ENV] = str(stored.get('indexReference') or '')
    try:
        return build_report(timeout=0, per_feed_limit=0, max_items=max_items, ttl_minutes=ttl_minutes,
                            feed_results=copy.deepcopy(feed_results))
    finally:
        set_clock(previous)
        if previous_reference is None:
            os.environ.pop(INDEX_REFERENCE_ENV, None)
        else:
            os.environ[INDEX_REFERENCE_ENV] = previous_reference


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False) as tmp:
        json.dump(payload, tmp, ensure_ascii=False, indent=2)
        tmp.write('\n')
        tmp_path = Path(tmp.name)
    tmp_path.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument('--timeout', type=int, default=DEFAULT_TIMEOUT)
    parser.add_argument('--per-feed-limit', type=int, default=25)
    parser.add_argument('--max-items', type=int, default=30)
    parser.add_argument('--ttl-minutes', type=int, default=DEFAULT_NEWS_TTL_MINUTES)
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--replay-feed', type=Path,
                        help='Rebuild items offline from a stored report or news-day fixture (its feedResults), no network')
    parser.add_argument('--now', help='Clock for --replay-feed (ISO time); default: the stored capturedAt/generatedAt')
    args = parser.parse_args()

    if args.replay_feed:
        stored = json.loads(args.replay_feed.read_text(encoding='utf-8'))
        replay_now = parse_utc(args.now) if args.now else None
        if args.now and replay_now is None:
            parser.error(f'--now is not an ISO time: {args.now!r}')
        report = replay_report(stored, max_items=args.max_items, ttl_minutes=args.ttl_minutes, now=replay_now)
    else:
        report = build_report(timeout=args.timeout, per_feed_limit=args.per_feed_limit, max_items=args.max_items, ttl_minutes=args.ttl_minutes)
    atomic_write_json(args.output, report)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"PolarMeter news RSS probe: {report['status']} items={len(report['items'])} output={args.output}")
    return 0 if report['status'] in {'ok', 'partial', 'unavailable'} else 1


if __name__ == '__main__':
    raise SystemExit(main())
