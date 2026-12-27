"""How far a large Korean stock moved in the regular session (09:00-15:30 KST), from public delayed quotes.

Naver's per-stock price keeps moving in after-hours trading, so its own change is not the session's: on 2026-12-23 it
showed SK hynix +0.42% while the session closed at -0.42%. Only Naver's base price (the close before) is used here,
with the regular-session price from Yahoo. When either is missing or they do not fit together there is no number.
"""
from __future__ import annotations

import json
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from polarmeter_v3_inputs import REQUEST_HEADERS, number

KST = timezone(timedelta(hours=9))
NAVER = 'https://m.stock.naver.com/api/stock/{code}/price?pageSize=5&page=1'
YAHOO = 'https://query1.finance.yahoo.com/v8/finance/chart/{code}.{board}?range=7d&interval=1d'
PRICE_SECONDS = 25   # for all stocks together; the caller has 180 seconds for everything
KOSDAQ = {'알테오젠', '에코프로', '에코프로비엠'}
CODES = {
    '삼성전자': '005930', 'SK하이닉스': '000660', '현대차': '005380', '기아': '000270', 'LG에너지솔루션': '373220', '삼성SDI': '006400',
    '삼성바이오로직스': '207940', '셀트리온': '068270', '알테오젠': '196170', '한화에어로스페이스': '012450', '한화오션': '042660',
    '한화시스템': '272210', '현대로템': '064350', 'HD현대중공업': '329180', 'HD한국조선해양': '009540', '삼성중공업': '010140',
    '두산에너빌리티': '034020', '네이버': '035420', '카카오': '035720', '카카오뱅크': '323410', 'LG전자': '066570', 'LG화학': '051910',
    '삼성전기': '009150', 'LG이노텍': '011070', '포스코홀딩스': '005490', '포스코퓨처엠': '003670', '에코프로': '086520', '에코프로비엠': '247540',
    'SK이노베이션': '096770', 'SK텔레콤': '017670', 'KT': '030200', '한국전력': '015760', 'KB금융': '105560', '신한지주': '055550',
    '고려아연': '010130', '크래프톤': '259960', '하이브': '352820', '한미반도체': '042700', '대한항공': '003490', '삼성물산': '028260',
    'GS건설': '006360', '현대건설': '000720', 'LIG D&A': '079550', '아모레퍼시픽': '090430', '삼양식품': '003230', 'HMM': '011200',
}


def fetch_json(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=REQUEST_HEADERS), timeout=6) as reply:
        return json.loads(reply.read(2_000_000).decode('utf-8'))


def moves(rows, chart):
    """{session day: percent, or None when the day traded but its regular-session move is not known}, last sessions only."""
    result = chart['chart']['result'][0]
    closes = {}
    for stamp, close in zip(result.get('timestamp') or [], result['indicators']['quote'][0].get('close') or []):
        if number(close) is not None:   # a second, empty row for a day must not erase its price
            closes[datetime.fromtimestamp(stamp, KST).date().isoformat()] = number(close)
    out = {}
    for row in rows:
        day, price, change = str(row['localTradedAt'])[:10], number(row.get('closePrice')), number(row.get('compareToPreviousClosePrice'))
        low, high, close = number(row.get('lowPrice')), number(row.get('highPrice')), closes.get(day)
        out[day] = None
        if None in (price, change, low, high, close) or price - change <= 0 or not low <= close <= high:
            continue
        percent = (close / (price - change) - 1) * 100
        if abs(percent) <= 30.5:   # the exchange's daily limit is 30%
            out[day] = percent
    return out


def official_moves(names, fetch=fetch_json):
    """{name: moves()} for the names whose two quotes could be read in time."""
    until = time.monotonic() + PRICE_SECONDS

    def one(name):
        if name not in CODES or time.monotonic() > until:
            return None
        try:
            return moves(fetch(NAVER.format(code=CODES[name])),
                         fetch(YAHOO.format(code=CODES[name], board='KQ' if name in KOSDAQ else 'KS')))
        except Exception:   # a quote that cannot be read is a move that is not shown
            return None

    names = list(dict.fromkeys(names))
    with ThreadPoolExecutor(4) as pool:
        return {name: found for name, found in zip(names, pool.map(one, names)) if found}


def session_of(seen, days):
    """The session a report seen at this UTC time is about: the last one that had opened by then. None on a weekday
    after 09:00 that the quotes do not list (they are late, or it is a holiday): yesterday's number must not stand in."""
    local = datetime.fromisoformat(seen.replace('Z', '+00:00')).astimezone(KST)
    today = local.date().isoformat()
    if local.weekday() < 5 and local.hour >= 9 and today not in days:
        return None
    opened = [day for day in days if day < today or day == today and local.hour >= 9]
    return max(opened, default=None)
