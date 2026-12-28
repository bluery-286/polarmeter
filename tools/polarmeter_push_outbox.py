#!/usr/bin/env python3
"""Push outbox (보낼 알림 목록): the notifications the sender Worker may deliver, SPEC §13.3-§13.6, bundle 1-D.

Pure functions over an already assembled snapshot; no network, no files. The worker layer is
`apply_push_outbox(snapshot, now)`, which never raises: any failure leaves an empty `items` list.

What is listed (SPEC §13.3-§13.5):
  * morning forecast  - id `kr_forecast:{T}`, T = the KR trading day the forecast is for. Sent at 08:05 KST on T,
    dropped from the list at 08:55 KST. Topics: `kr_forecast_call_{ko|en}` + `kr_forecast_daily_{ko|en}` on a day with a
    direction call, `kr_forecast_daily_{ko|en}` alone on a no-call day.
  * scored result     - id `kr_result:{T}`, only for a day with a direction call whose close is scored. `sendAfter` is the
    moment the list was made, `expireAt` is 18:00 KST on T. Topics: `kr_result_{ko|en}`.
Nothing is listed while the forecast is paused or unavailable, for a day without a forecast (`no_forecast`, `void`), for
a backfilled row, or on a weekend or KRX holiday. The list keeps only items that have not expired, at most four.

Copy is SPEC §13.4, every number read from `morningForecast.current` (`copy`, `actual`, `result`) and
`morningForecast.scorecard`. The first sentence of a call-day body is the card title after its comma, word for word; the
record piece counts real forecasts only (see `record_clause`). SPEC §6.5 is checked again here at run time (same word lists as the coach brief); a notification
body may hold more than one sentence, so the digit rule applies to the body as a whole. Length limits are on the Korean text
(title 20, body 60 characters, 105 for the morning forecast with its night record); the English text has a looser, fixed ceiling because the SPEC's own English title is longer.
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Mapping

import polarmeter_coach_brief as cb
import polarmeter_evening_brief as eb
import polarmeter_market_calendar as cal
import polarmeter_morning_forecast as mf

SCHEMA_VERSION = 'polarmeter-push-outbox-v1'
KST = cal.KST_ZONE

KINDS = ('kr_forecast', 'kr_result', 'us_evening')
LANGS = ('ko', 'en')
MAX_ITEMS = 4

SEND_TIME_KST = time(8, 5)         # the morning forecast goes out at 08:05 on a trading day (08:00 is the edge of the night-time limit)
MORNING_EXPIRE_KST = time(8, 55)   # after 08:55 a "forecast" is not sent any more
# 형 2026-11-23 "앞당기자": every morning forecast, Monday's too, goes out at 08:05 (no longer 08:35 on Monday). A forecast
# issued two or more days before (Saturday for Monday) carries `futuresCheck`: the S&P futures (ES=F) price at the last US
# close and two ready-made bodies. The sender Worker reads ES=F once when it sends (after the weekend reopen) and picks the
# body that says how far futures moved against or with the call; any doubt and it sends the plain body. Weekday forecasts
# carry none: futures pause 07:00-08:00 KST, so between the 06:50 forecast and 08:05 there is next to nothing to add.
FUTURES_SAY_PCT = 0.5               # S&P futures this far from the last US close are said in the push
FUTURES_BAR_SECONDS = 900
FUTURES_SYMBOL = 'ES=F'
FUTURES_PCT_PLACEHOLDER = '{pct}'
FUTURES_WIDEST_PCT = '+7.9%'        # the longest number the Worker can put in (it drops moves of 8% or more)
RESULT_EXPIRE_KST = time(18, 0)    # a scored result is dropped at 18:00

LIMIT_TITLE_KO = 20
LIMIT_BODY_KO = 60
LIMIT_TITLE_EN = 36
LIMIT_BODY_EN = 100
# 2026-12-28 형 "한 줄 붙이기": the morning body may also say what KOSPI's close did after nights like this one.
# The forecast itself comes first, so a phone that cuts the text cuts the record, not the forecast.
LIMIT_MORNING_BODY_KO = 105
LIMIT_MORNING_BODY_EN = 180

TOPIC_PATTERN = re.compile(r'^kr_(forecast_call|forecast_daily|result|us_evening_optin_v1)_(ko|en)$')
ID_PATTERN = re.compile(r'^(kr_forecast|kr_result|us_evening):(\d{4}-\d{2}-\d{2})$')
ISO_PATTERN = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$')

SCORED_FOR_MORNING = ('issued', 'open_scored', 'closed_scored')

# Evening brief notification (꽁치 저녁 브리핑): prepared, not listed. While this is False the outbox never carries an
# evening item, so the sender Worker has nothing to send even after DRY_RUN is lifted for the morning forecast. Turn it
# on only with 형's OK, after the app ships its evening switch (topics `kr_us_evening_{ko|en}`, default off).
# 2026-11-21 형 OK ("푸시 알람기능 개선해서 업데이트하자 휴대폰 푸시알림은 기본을 On으로"): listed. App 1.0.27 turns
# the evening switch on by default; 1.0.23-1.0.26 users receive it only if they switched it on themselves.
# 2026-12-07 형 "새 버전까지 저녁 푸시 멈춤"(클본부장 전달): 정보통신망법 50조③ 야간 전송. 1.0.27부터 저녁 알림이 기본 켬이라
# '사용자가 요청한 정보'로 보기 어려워, 야간 수신 동의 화면이 들어간 새 앱 버전까지 저녁 푸시를 보내지 않는다.
# 앱 홈의 저녁 카드(eveningBrief 블록)·아침·채점 푸시는 그대로. 되돌리기: 이 줄을 True로.
EVENING_PUSH_LISTED = True
TITLE_EVENING = {'ko': '꽁치 저녁 브리핑 · 미국장', 'en': 'Ggongchi evening · US tonight'}
EVENING_TITLE_SPLIT = '미국장, '
EVENING_QUIET_KO = '오늘 밤은 출발 방향이 뚜렷하지 않아요'
EVENING_QUIET_EN = 'No clear start tonight'

TITLE_MORNING = {'ko': '꽁치 예보 · 오늘 한국장', 'en': 'Ggongchi forecast · Korea today'}
TITLE_HIT = {'ko': '꽁치 예보 채점 · 맞힘', 'en': 'Ggongchi forecast result · Hit'}
TITLE_MISS = {'ko': '꽁치 예보 채점 · 빗나감', 'en': 'Ggongchi forecast result · Miss'}

# The lead sentence of a call-day body is the forecast card's title after the comma, word for word (SPEC §13.4 supplement):
# the card and the notification never say different things. "가능성이 높아요" is the one phrase §6.5 lets through, in the
# title table and in this lead sentence.
ALLOWED_PHRASE = '가능성이 높아요'
# The coach card may hedge with 가능성 / 수 있어요 since plan S7; a notification keeps the stricter list.
PUSH_KO_BANNED = cb.KO_BANNED + ('가능성', '수 있어요')
KO_TITLE_SPLIT = '한국장, '
EN_DAY_PREFIX = re.compile(r'^[A-Za-z]+: ')   # "Monday: Korea is set to..." when the card was made for a later day
RECORD_MIN_LIVE_CALLS = 5   # the "so far" record needs at least this many real calls
NO_CALL_LEAD = {'ko': '오늘은 방향을 내지 않아요', 'en': 'No call today'}

KO_FORMAL_ENDING = re.compile(r'(습니다|입니다|이다|한다|된다|했다)(\.|\s|$)')   # 해요체 or a number phrase, never 합쇼체/반말
EMOJI_OR_BANG = re.compile('[!\U0001F000-\U0001FFFF☀-➿]')


# ---------------------------------------------------------------- small helpers

def kst_moment(day: date, at: time) -> datetime:
    """A Seoul wall-clock time. KST has no daylight saving, so 08:05 is 23:05 UTC the day before all year round."""
    return datetime.combine(day, at, KST)


def pair(ko: str, en: str) -> dict[str, str]:
    return {'ko': ko, 'en': en}


def text_pair(node: Any) -> tuple[str, str] | None:
    if isinstance(node, Mapping) and isinstance(node.get('ko'), str) and isinstance(node.get('en'), str) \
            and node['ko'].strip() and node['en'].strip():
        return node['ko'], node['en']
    return None


def target_day(current: Mapping[str, Any]) -> date | None:
    """T, if it is a KR trading day (weekdays and KRX holidays are not)."""
    try:
        day = date.fromisoformat(str(current.get('targetSession')))
        return day if mf.kr_open_day(day) else None
    except (ValueError, mf.ForecastUnavailable):
        return None


def counts(node: Any) -> tuple[int, int] | None:
    """(calls, hits) when both are numbers that add up (0 <= hits <= calls)."""
    if not isinstance(node, Mapping):
        return None
    calls, hits = cb.num(node.get('calls')), cb.num(node.get('openHits'))
    if calls is None or hits is None or calls < 0 or hits < 0 or hits > calls:
        return None
    return int(calls), int(hits)


def record_clause(scorecard: Any) -> tuple[str, str] | None:
    """The record piece, from real forecasts only (SPEC §13.4 supplement); None leaves the piece out.

    All of the recent 20 sessions are live forecasts (`liveSessions == sessions`): '최근 맞힘 13번 · 빗나감 1번'.
    Otherwise, at least 5 live calls so far: '지금까지 맞힘 5번 · 빗나감 1번'. Fewer: nothing. Days recomputed from past
    data (backfill) are never counted into a sentence that says 'recent'.
    """
    if not isinstance(scorecard, Mapping):
        return None
    recent = scorecard.get('recent')
    got = counts(recent)
    sessions, live_sessions = cb.num((recent or {}).get('sessions')), cb.num((recent or {}).get('liveSessions'))
    if got and got[0] >= 1 and sessions and live_sessions == sessions:
        return f'최근 맞힘 {got[1]}번 · 빗나감 {got[0] - got[1]}번', f'Last {got[0]} calls: {got[1]} right, {got[0] - got[1]} wrong'
    live = counts(scorecard.get('live'))
    if live and live[0] >= RECORD_MIN_LIVE_CALLS:
        return f'지금까지 맞힘 {live[1]}번 · 빗나감 {live[0] - live[1]}번', f'So far: {live[1]} right, {live[0] - live[1]} wrong'
    return None


def lead_sentence(current: Mapping[str, Any]) -> tuple[str, str] | None:
    """The card title after the comma (ko: after '한국장, '; en: without a 'Monday: ' day prefix)."""
    title = text_pair((current.get('copy') or {}).get('title'))
    if title is None or KO_TITLE_SPLIT not in title[0]:
        return None
    ko = title[0].split(KO_TITLE_SPLIT, 1)[1].strip()
    en = EN_DAY_PREFIX.sub('', title[1]).strip()
    return (ko, en) if ko and en else None


def fit(texts: list[str], limit: int) -> str | None:
    """The first candidate that fits `limit` characters (longest first), or None."""
    return next((text for text in texts if len(text) <= limit), None)


# ---------------------------------------------------------------- the night record (형 2026-12-28)

# KOSPI close-to-close after ONE S&P 500 session, 2,487 days from 2016-01 to 2026-12; the same table as the app's home card
# (app src/domain/dayRange.ts SCENES.kr). Share of days that closed up: 79% after +1% or more, 55% in between, 26% after -1% or less.
NIGHT_EDGE_PCT = 1.0
NIGHT_RECORD = {
    'up': ('이런 밤 뒤 코스피 종가는 10번 중 8번 올랐어요', 'After such nights KOSPI closed higher 8 times in 10'),
    'flat': ('이런 밤 뒤 코스피 종가는 반반이었어요', 'After such nights KOSPI closed up about half the time'),
    'down': ('이런 밤 뒤 코스피 종가는 10번 중 7번 내렸어요', 'After such nights KOSPI closed lower 7 times in 10'),
}


def night_record(current: Mapping[str, Any]) -> tuple[str, str] | None:
    """The S&P 500 move and the record sentence, or None (the body then stays as it was).

    None when the US market closed more than once since the last Korean close (the record counts single sessions), when the
    number is missing or not believable, and when the record points against today's open call: "opens lower" next to
    "rose 8 times in 10" would read as two forecasts."""
    sessions, inputs = current.get('usSessions'), current.get('inputs')
    spy = cb.num(inputs.get('spyPct')) if isinstance(inputs, Mapping) else None
    if spy is None or abs(spy) >= eb.SUSPECT_ABS_PCT or not isinstance(sessions, list) or len(sessions) != 1:
        return None
    side = 'up' if spy >= NIGHT_EDGE_PCT else 'down' if spy <= -NIGHT_EDGE_PCT else 'flat'
    if {side, (current.get('predicted') or {}).get('openCall')} == {'up', 'down'}:
        return None
    move = mf.fmt_pct(spy, 1, True)
    if side == 'flat' and move[1:] == '1.0%':
        move = mf.fmt_pct(spy, 2, True)   # +0.99% must not print as +1.0%, which has another record
    monday = mf.issued_note_copy(current) is not None   # made on Saturday, read on Monday: not "overnight"
    ko, en = NIGHT_RECORD[side]
    return (f"{'지난 미국장' if monday else '밤사이'} S&P500 {move}. {ko}", f"{'Last session' if monday else 'Overnight'} S&P 500 {move}. {en}")


# ---------------------------------------------------------------- copy (SPEC §13.4)

FUTURES_CLAUSES = {
    'against': {'ko': '미국 선물은 반대로 {pct}', 'en': 'US futures since moved {pct}'},
    'same': {'ko': '미국 선물도 같은 방향 {pct}', 'en': 'US futures agree, {pct}'},
}


def morning_copy(current: Mapping[str, Any], scorecard: Any,
                 clause: Mapping[str, str] | None = None) -> tuple[dict[str, str], dict[str, str]] | None:
    """Title and body. `clause` (a FUTURES_CLAUSES entry, for a weekend-issued call day only) builds the body the Worker
    may send instead, with '{pct}' left in it; its length is checked with the widest number put in."""
    pred, copy = current.get('predicted'), current.get('copy')
    if not isinstance(pred, Mapping) or not isinstance(copy, Mapping):
        return None
    call = pred.get('openCall')
    record = record_clause(scorecard)
    night = night_record(current) if clause is None else None   # the futures body has its own, newer US number
    if call in ('down', 'up'):
        lead_pair = lead_sentence(current)
        if lead_pair is None:
            return None
        lead = {'ko': lead_pair[0], 'en': lead_pair[1]}
        stat = text_pair(copy.get('openStat'))
        if stat is None:
            return None
        bodies, with_night = {}, {}
        # 2026-12-12 (형 승인 묶음 '출근길 3초 브리핑', 애착이 제품 검토): 알림만 보고 끝나지 않게 '앱을 열 이유'를 한 토막
        # 붙인다. 카드에 실제로 있는 근거 칩 수만 말하고, 글자 수가 넘치면 기록보다 먼저 뺀다.
        chips = copy.get('chips') if isinstance(copy.get('chips'), list) else []
        reasons = len([c for c in chips if text_pair(c)])
        teaser = {'ko': f'근거 {reasons}가지는 앱에서', 'en': f'{reasons} reasons in the app'} if reasons >= 2 else None
        issued = mf.issued_note_copy(current)   # QA 2026-11-21 P1-1: a Saturday forecast says it is Saturday's
        extra = clause if issued else None
        for index, lang in enumerate(LANGS):
            head = f"{lead[lang]}. {'코스피 시가' if lang == 'ko' else 'KOSPI open'} {stat[index]}"
            if issued:
                # The basis time is not optional: drop the record first, never the note.
                note = issued['shortKo' if lang == 'ko' else 'shortEn']
                candidates = ([f'{head} · {note} · {record[index]}'] if record else []) + [f'{head} · {note}']
                if extra:
                    # The futures line comes before everything else that may be dropped, the note included.
                    candidates = [f'{head} · {note} · {extra[lang]}', f'{head} · {extra[lang]}']
            else:
                tease = f' · {teaser[lang]}' if teaser else ''
                candidates = (([f'{head} · {record[index]}{tease}'] if record and tease else [])
                              + ([f'{head} · {record[index]}'] if record else [])
                              + ([f'{head}{tease}'] if tease else [])
                              + [head])   # the teaser goes first, then the record
            limit = LIMIT_BODY_KO if lang == 'ko' else LIMIT_BODY_EN
            if night:
                # the KOSPI open was named just before, so the Korean line only says 종가
                line = night[index].replace('코스피 종가', '종가')
                with_night[lang] = f"{head}{' · ' + note if issued else ''}. {line}"
            bodies[lang] = next((text for text in candidates
                                 if len(text.replace(FUTURES_PCT_PLACEHOLDER, FUTURES_WIDEST_PCT)) <= limit), None)
        if night and len(with_night['ko']) <= LIMIT_MORNING_BODY_KO and len(with_night['en']) <= LIMIT_MORNING_BODY_EN:
            bodies = with_night   # both languages or neither
        return (TITLE_MORNING, pair(bodies['ko'], bodies['en'])) if all(bodies.values()) else None
    if call == 'none':
        chips = copy.get('chips')
        if not isinstance(chips, list) or len(chips) < 2:
            return None
        first, second = text_pair(chips[0]), text_pair(chips[1])
        if first is None or second is None:
            return None
        if night:
            return TITLE_MORNING, pair(f"{NO_CALL_LEAD['ko']}. {night[0]}", f"{NO_CALL_LEAD['en']}. {night[1]}")
        ko = f"{NO_CALL_LEAD['ko']}. 밤사이 {first[0]}, {second[0]}"
        en = f"{NO_CALL_LEAD['en']}. Overnight: {first[1]}, {second[1]}"
        if len(ko) > LIMIT_BODY_KO or len(en) > LIMIT_BODY_EN:
            return None
        return TITLE_MORNING, pair(ko, en)
    return None


def result_copy(current: Mapping[str, Any], scorecard: Any) -> tuple[dict[str, str], dict[str, str]] | None:
    pred, actual, result = current.get('predicted'), current.get('actual'), current.get('result')
    if not isinstance(pred, Mapping) or not isinstance(actual, Mapping) or not isinstance(result, Mapping):
        return None
    call = pred.get('openCall')
    hit = result.get('openHit')
    open_pct, close_pct = cb.num(actual.get('openPct')), cb.num(actual.get('closePct'))
    if call not in ('down', 'up') or not isinstance(hit, bool) or open_pct is None:
        return None
    record = record_clause(scorecard)
    stat = text_pair((current.get('copy') or {}).get('openStat'))
    opened = mf.fmt_pct(open_pct, 1, True)
    if hit:
        ko = f'시가 {opened}' + (f'(예보 {stat[0]})' if stat else '') + (f', 종가 {mf.fmt_pct(close_pct, 1, True)}' if close_pct is not None else '')
        en = f'Open {opened}' + (f' (forecast {stat[1]})' if stat else '') + (f', close {mf.fmt_pct(close_pct, 1, True)}' if close_pct is not None else '')
        title = TITLE_HIT
    else:
        ko = f'예보는 {mf.DIRECTION_KO[call]} 출발, 실제 시가 {opened}'
        en = f'Called a {mf.DIRECTION_EN[call]} open; actual open {opened}'
        title = TITLE_MISS
    bodies = {
        'ko': fit(([f'{ko}. {record[0]}'] if record else []) + [ko], LIMIT_BODY_KO),
        'en': fit(([f'{en}. {record[1]}'] if record else []) + [en], LIMIT_BODY_EN),
    }
    return (title, pair(bodies['ko'], bodies['en'])) if all(bodies.values()) else None


# ---------------------------------------------------------------- items

def morning_topics(has_call: bool) -> list[str]:
    kinds = ('forecast_call', 'forecast_daily') if has_call else ('forecast_daily',)
    return [f'kr_{kind}_{lang}' for lang in LANGS for kind in kinds]


def bar_price_at(bars: list[tuple[int, float]], end_by: float, max_age: float) -> tuple[float, float] | None:
    """(end time, close) of the last 15-minute bar that ended by `end_by`, if it ended within `max_age` seconds."""
    best = None
    for start, close in bars:
        if start + FUTURES_BAR_SECONDS <= end_by:
            best = (start + FUTURES_BAR_SECONDS, close)
        else:
            break
    return best if best and end_by - best[0] <= max_age else None


def weekend_futures_base(day: date, now: datetime, fetch: Any) -> tuple[float, datetime] | None:
    """(ES=F price at the last US close before `day`, that close time), once that close has passed. Never raises."""
    try:
        # 2026-12-12: 롤 주간엔 월물 교체 차이를 선물 움직임으로 말하지 않음. 기준(직전 미국장)도 함께 본다(애착이 검수).
        if fetch is None or eb.in_roll_window(day) or eb.in_roll_window(eb.us_day_before(day)):
            return None
        base_at = eb.close_at(eb.us_day_before(day))
        if now < base_at + timedelta(minutes=30):
            return None
        url = eb.YAHOO_URL.format(symbol='ES%3DF', range='5d', interval='15m')
        bars = eb.hourly_bars(fetch(url))   # same Yahoo chart shape; the bar length is ours to read
        base = bar_price_at(bars, base_at.timestamp(), 2 * 3600)
        return (base[1], base_at) if base and base[1] > 0 else None
    except Exception:  # a missing quote never stops the push
        return None


def futures_check(current: Mapping[str, Any], scorecard: Any, base: tuple[float, datetime] | None) -> dict[str, Any] | None:
    """What the Worker needs to say the weekend futures move at send time, or None (then it sends the plain body)."""
    call = (current.get('predicted') or {}).get('openCall')
    if base is None or call not in ('down', 'up'):
        return None
    bodies = {}
    for name, clause in FUTURES_CLAUSES.items():
        texts = morning_copy(current, scorecard, clause)
        if texts is None:
            return None
        body = texts[1]
        widest = {lang: body[lang].replace(FUTURES_PCT_PLACEHOLDER, FUTURES_WIDEST_PCT) for lang in LANGS}
        if any(body[lang].count(FUTURES_PCT_PLACEHOLDER) != 1 for lang in LANGS) \
                or item_problems({'title': texts[0], 'body': widest}):
            return None
        bodies[name] = body
    price, base_at = base
    return {'symbol': FUTURES_SYMBOL, 'basePrice': round(price, 2), 'baseAt': mf.iso_utc(base_at),
            # the latest futures quote must be from after the weekend reopen, not Friday's last bar
            'freshAfter': mf.iso_utc(base_at + timedelta(hours=24)),
            'call': call, 'sayPct': FUTURES_SAY_PCT, 'maxAbsPct': eb.SUSPECT_ABS_PCT, **bodies}


def morning_item(current: Mapping[str, Any], scorecard: Any, now: datetime, fetch: Any = None) -> dict[str, Any] | None:
    if current.get('state') not in SCORED_FOR_MORNING:
        return None
    day = target_day(current)
    if day is None:
        return None
    weekend_issue = mf.issued_note_copy(current) is not None
    send_after = kst_moment(day, SEND_TIME_KST)
    expire_at = kst_moment(day, MORNING_EXPIRE_KST)
    if now >= expire_at:
        return None
    texts = morning_copy(current, scorecard)
    if texts is None:
        return None
    has_call = current['predicted']['openCall'] in ('down', 'up')
    check = futures_check(current, scorecard, weekend_futures_base(day, now, fetch)) if weekend_issue and has_call else None
    item = {'id': f'kr_forecast:{day.isoformat()}', 'kind': 'kr_forecast', 'hasCall': has_call,
            'topics': morning_topics(has_call), 'sendAfter': mf.iso_utc(send_after), 'expireAt': mf.iso_utc(expire_at),
            'title': texts[0], 'body': texts[1],
            'open': {'screen': 'home', 'focus': 'forecast', 'targetSession': day.isoformat()}}
    if check is not None:
        item['futuresCheck'] = check
    return item


def result_item(current: Mapping[str, Any], scorecard: Any, now: datetime) -> dict[str, Any] | None:
    if current.get('state') != 'closed_scored':
        return None
    day = target_day(current)
    if day is None:
        return None
    expire_at = kst_moment(day, RESULT_EXPIRE_KST)
    if now >= expire_at:
        return None
    texts = result_copy(current, scorecard)
    if texts is None:
        return None
    return {'id': f'kr_result:{day.isoformat()}', 'kind': 'kr_result', 'hasCall': True,
            'topics': [f'kr_result_{lang}' for lang in LANGS], 'sendAfter': mf.iso_utc(now), 'expireAt': mf.iso_utc(expire_at),
            'title': texts[0], 'body': texts[1],
            'open': {'screen': 'home', 'focus': 'scorecard', 'targetSession': day.isoformat()}}


def evening_copy(current: Mapping[str, Any]) -> tuple[dict[str, str], dict[str, str]] | None:
    """Lead = the card title after '미국장, ', then the futures start and the held count, longest that fits.

    형 2026-12-03 "보내도록 바꿔" (마스 order-20261203-polsil-res-01): a night without a clear start is sent too, with
    both futures numbers so the notification is worth reading without opening the app."""
    title = text_pair((current.get('copy') or {}).get('title'))
    inputs, stats = current.get('inputs') or {}, current.get('stats') or {}
    es_pct = cb.num(inputs.get('esPct'))
    if current.get('call') == 'none':
        return evening_quiet_copy(es_pct, cb.num(inputs.get('nqPct')))
    if title is None or EVENING_TITLE_SPLIT not in title[0] or es_pct is None:
        return None
    lead_ko = title[0].split(EVENING_TITLE_SPLIT, 1)[1].strip().rstrip('.')
    lead_en = title[1].split(': ', 1)[-1].strip().rstrip('.')
    start = eb.fmt_pct(es_pct)
    held, days = stats.get('held'), stats.get('days')
    ko = [f'{lead_ko}. S&P 선물 {start}, 비슷한 출발 {days}번 중 {held}번은 마감까지 유지' if held and days else '',
          f'{lead_ko}. S&P 선물 {start}']
    en = [f'{lead_en.capitalize()}: S&P futures {start}; {held} of {days} similar starts held to the close'
          if held and days else '', f'{lead_en.capitalize()}: S&P futures {start}']
    body_ko, body_en = fit([k for k in ko if k], LIMIT_BODY_KO), fit([e for e in en if e], LIMIT_BODY_EN)
    if not body_ko or not body_en:
        return None
    return dict(TITLE_EVENING), pair(body_ko, body_en)


def evening_quiet_copy(es_pct: float | None, nq_pct: float | None) -> tuple[dict[str, str], dict[str, str]] | None:
    """A night without a clear start: the plain fact and the two futures moves (S&P alone when Nasdaq is missing)."""
    if es_pct is None:
        return None
    es = eb.fmt_pct(es_pct)
    nq = eb.fmt_pct(nq_pct) if nq_pct is not None else None
    ko = ([f'{EVENING_QUIET_KO}. S&P 선물 {es} · 나스닥 선물 {nq}'] if nq else []) + [f'{EVENING_QUIET_KO}. S&P 선물 {es}']
    en = ([f'{EVENING_QUIET_EN}: S&P futures {es}, Nasdaq futures {nq}'] if nq else []) + [f'{EVENING_QUIET_EN}: S&P futures {es}']
    body_ko, body_en = fit(ko, LIMIT_BODY_KO), fit(en, LIMIT_BODY_EN)
    if not body_ko or not body_en:
        return None
    return dict(TITLE_EVENING), pair(body_ko, body_en)


def evening_item(snapshot: Mapping[str, Any], now: datetime) -> dict[str, Any] | None:
    """Tonight's brief (up, down, or no clear start since 2026-12-03), sent when it is made, dropped at the US open."""
    block = snapshot.get('eveningBrief')
    if not isinstance(block, Mapping) or block.get('status') != 'ok':
        return None
    current = block.get('current')
    if not isinstance(current, Mapping) or current.get('origin') != 'live' or current.get('state') != 'issued' \
            or current.get('call') not in ('up', 'down', 'none') or not current.get('issuedAt'):
        return None
    try:
        day = date.fromisoformat(str(current.get('targetSession')))
    except ValueError:
        return None
    expire_at = eb.open_at(day)
    if now >= expire_at:
        return None
    texts = evening_copy(current)
    if texts is None:
        return None
    return {'id': f'us_evening:{day.isoformat()}', 'kind': 'us_evening', 'hasCall': current.get('call') != 'none',
            'topics': [f'kr_us_evening_optin_v1_{lang}' for lang in LANGS], 'sendAfter': current['issuedAt'],
            'expireAt': mf.iso_utc(expire_at), 'title': texts[0], 'body': texts[1],
            'open': {'screen': 'home', 'focus': 'evening', 'targetSession': day.isoformat()}}


def holiday_send(item: Mapping[str, Any]) -> bool:
    """형 2026-11-27 "휴장일땐 푸쉬 알람들 꺼주고": nothing is sent on a day its market is closed (weekends included)."""
    if item['kind'] == 'us_evening':
        day = date.fromisoformat(item['open']['targetSession'])
        return cal.us_market_closed_reason(datetime.combine(day, time(12), cal.NY_ZONE)) is not None
    send_day = datetime.fromisoformat(item['sendAfter'].replace('Z', '+00:00')).astimezone(cal.KST_ZONE)
    return cal.kr_market_closed_reason(send_day) is not None


def limit_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Earliest send time first, at most MAX_ITEMS."""
    return sorted(items, key=lambda item: (item['sendAfter'], item['id']))[:MAX_ITEMS]


def build_items(snapshot: Mapping[str, Any], now: datetime, fetch: Any = None) -> list[dict[str, Any]]:
    """The notifications to list at `now` (may raise; `apply_push_outbox` catches)."""
    items = []
    block = snapshot.get('morningForecast')
    current = block.get('current') if isinstance(block, Mapping) and block.get('status') == 'ok' else None
    # paused and unavailable send nothing for the morning forecast
    if isinstance(current, Mapping) and current.get('origin') == 'live' and not current.get('paused'):
        scorecard = block.get('scorecard')
        for builder in (morning_item, result_item):
            item = builder(current, scorecard, now, fetch) if builder is morning_item else builder(current, scorecard, now)
            if item is not None and not item_problems(item):   # one item with a copy problem never takes the others down
                items.append(item)
    if EVENING_PUSH_LISTED:
        item = evening_item(snapshot, now)
        if item is not None and not item_problems(item):
            items.append(item)
    return limit_items([item for item in items if not holiday_send(item)])


# ---------------------------------------------------------------- copy rules (SPEC §6.5, run time)

def item_problems(item: Mapping[str, Any]) -> list[str]:
    """Every §6.5 violation in an item's title and body (empty list when clean)."""
    problems: list[str] = []
    body_limits = (LIMIT_MORNING_BODY_KO, LIMIT_MORNING_BODY_EN) if item.get('kind') == 'kr_forecast' else (LIMIT_BODY_KO, LIMIT_BODY_EN)
    for field, limits in (('title', (LIMIT_TITLE_KO, LIMIT_TITLE_EN)), ('body', body_limits)):
        node = item.get(field)
        for lang, limit in zip(LANGS, limits):
            text = node.get(lang) if isinstance(node, Mapping) else None
            where = f'{field}.{lang}: {text!r}'
            if not isinstance(text, str) or not text.strip():
                problems.append(f'empty text {where}')
                continue
            if len(text) > limit:
                problems.append(f'over {limit} characters {where}')
            if EMOJI_OR_BANG.search(text):
                problems.append(f'exclamation or emoji {where}')
            if lang == 'ko':
                checked = text.replace(ALLOWED_PHRASE, '')   # the one §6.5 exception; "가능성도" and the like still fail
                problems += [f'banned {word} {where}' for word in PUSH_KO_BANNED + cb.KO_ACTION + cb.NAMES if word in checked]
                if cb.NAKED_TRADE.search(text):
                    problems.append(f'banned 매수/매도 without 순 {where}')
                if KO_FORMAL_ENDING.search(text):
                    problems.append(f'not 해요체 {where}')
            else:
                if cb.EN_BANNED.search(text):
                    problems.append(f'banned English {where}')
                problems += [f'banned name {name} {where}' for name in cb.NAMES if name in text]
            if field == 'body' and not cb.HAS_NUMBER.search(text):   # the body as a whole carries a number
                problems.append(f'body needs a number {where}')
    body_ko = (item.get('body') or {}).get('ko', '') if isinstance(item.get('body'), Mapping) else ''
    if item.get('kind') == 'kr_forecast' and isinstance(body_ko, str):
        lead = body_ko.split('. ')[0]
        if not lead.endswith('요'):
            problems.append(f'the lead sentence must be 해요체: {lead!r}')
        if item.get('hasCall') and not any(word in lead for word in cb.DIRECTION_WORDS):
            problems.append(f'a call needs a direction word: {lead!r}')
    return problems


# ---------------------------------------------------------------- the block

def empty_block(now: datetime | None) -> dict[str, Any]:
    return {'schemaVersion': SCHEMA_VERSION, 'generatedAt': mf.iso_utc(now) if now else None, 'items': []}


def apply_push_outbox(snapshot: dict[str, Any], now: datetime | None = None, fetch: Any = None) -> dict[str, Any]:
    """Attach `pushOutbox` (always a block; `items` is empty when there is nothing to send). Never raises."""
    moment = None
    try:
        moment = mf.as_aware(now) if now else datetime.now(timezone.utc)
        block = empty_block(moment)
        block['items'] = build_items(snapshot, moment, fetch)
        assert_public_push_outbox(block)
    except Exception:  # the push layer must never stop a publish
        try:
            block = empty_block(moment or datetime.now(timezone.utc))
        except Exception:  # pragma: no cover - last resort
            block = {'schemaVersion': SCHEMA_VERSION, 'generatedAt': None, 'items': []}
    try:
        snapshot['pushOutbox'] = block
    except Exception:  # pragma: no cover - a snapshot that cannot take a key
        pass
    return snapshot


# ---------------------------------------------------------------- public-shape check (security / pages contracts)

def assert_public_push_outbox_if_present(snapshot: Mapping[str, Any]) -> None:
    """Pre-publish check that never blocks a publish for lack of the block (SPEC §5 decision 5): old public data has no
    `pushOutbox`. A block that is there must be well formed."""
    block = snapshot.get('pushOutbox')
    if block is None:
        return
    assert_public_push_outbox(block)


def assert_public_push_outbox(block: Any) -> None:
    """Structural check of the public block; raises AssertionError."""
    assert isinstance(block, dict), 'pushOutbox must be an object'
    assert block.get('schemaVersion') == SCHEMA_VERSION, 'pushOutbox schemaVersion'
    assert block.get('generatedAt') is None or (isinstance(block['generatedAt'], str) and ISO_PATTERN.match(block['generatedAt'])), \
        'pushOutbox generatedAt'
    items = block.get('items')
    assert isinstance(items, list) and len(items) <= MAX_ITEMS, 'pushOutbox items'
    seen: set[str] = set()
    for item in items:
        assert isinstance(item, dict), 'pushOutbox item must be an object'
        match = ID_PATTERN.match(str(item.get('id')))
        assert match, f"pushOutbox item id {item.get('id')!r}"
        assert item.get('kind') == match.group(1) and item['kind'] in KINDS, 'pushOutbox item kind must match its id'
        assert item['id'] not in seen, 'pushOutbox item ids are one per day and kind'
        seen.add(item['id'])
        assert isinstance(item.get('hasCall'), bool), 'pushOutbox hasCall'
        topics = item.get('topics')
        assert isinstance(topics, list) and topics and len(set(topics)) == len(topics), 'pushOutbox topics'
        for topic in topics:
            found = TOPIC_PATTERN.match(str(topic))
            assert found, f'pushOutbox topic {topic!r}'
            if item['kind'] == 'kr_result':
                assert found.group(1) == 'result', 'a result item sends to result topics only'
            elif item['kind'] == 'us_evening':
                assert found.group(1) == 'us_evening_optin_v1', 'an evening item sends to evening topics only'
            else:
                assert found.group(1) != 'us_evening_optin_v1', 'a forecast item never sends to evening topics'

                assert found.group(1) != 'result', 'a forecast item sends to forecast topics only'
                assert item['hasCall'] or found.group(1) != 'forecast_call', 'a no-call day has no call topic'
        for lang in LANGS:
            assert any(topic.endswith(f'_{lang}') for topic in topics), f'pushOutbox topics need {lang}'
        for field in ('title', 'body'):
            node = item.get(field)
            assert isinstance(node, dict) and all(isinstance(node.get(lang), str) and node[lang] for lang in LANGS), \
                f'pushOutbox {field} needs ko and en'
        for field in ('sendAfter', 'expireAt'):
            assert isinstance(item.get(field), str) and ISO_PATTERN.match(item[field]), f'pushOutbox {field}'
        assert item['sendAfter'] < item['expireAt'], 'pushOutbox sendAfter must precede expireAt'
        opened = item.get('open')
        assert isinstance(opened, dict) and opened.get('screen') == 'home' and opened.get('focus') in ('forecast', 'scorecard', 'evening') \
            and opened.get('targetSession') == match.group(2), 'pushOutbox open'
        check = item.get('futuresCheck')
        if check is not None:
            assert item['kind'] == 'kr_forecast' and item['hasCall'], 'futuresCheck is for a call-day forecast only'
            assert isinstance(check, dict) and check.get('symbol') == FUTURES_SYMBOL and check.get('call') in ('down', 'up'), \
                'pushOutbox futuresCheck symbol/call'
            assert isinstance(check.get('basePrice'), (int, float)) and check['basePrice'] > 0, 'pushOutbox futuresCheck basePrice'
            assert all(isinstance(check.get(k), str) and ISO_PATTERN.match(check[k]) for k in ('baseAt', 'freshAfter')), \
                'pushOutbox futuresCheck times'
            assert isinstance(check.get('sayPct'), (int, float)) and isinstance(check.get('maxAbsPct'), (int, float)), \
                'pushOutbox futuresCheck thresholds'
            for name in FUTURES_CLAUSES:
                node = check.get(name)
                assert isinstance(node, dict) and all(isinstance(node.get(lang), str)
                                                      and node[lang].count(FUTURES_PCT_PLACEHOLDER) == 1 for lang in LANGS), \
                    f'pushOutbox futuresCheck {name}'
