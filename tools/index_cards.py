"""Optional official index cards. No legacy mapping, publication, archive or CLI."""
import csv
import io
import math
import re
from datetime import date, datetime, timezone
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, build_opener

from public_market_sources import observations

OFR = "https://www.financialresearch.gov/financial-stress-index/data/fsi.csv"
BIS = "https://stats.bis.org/api/v2/data/dataflow/BIS/WS_EER/1.0/D.N.B.US?lastNObservations=10&format=csv"
OFR_HEADER = ("Date,OFR FSI,Credit,Equity valuation,Safe assets,Funding,Volatility,"
              "United States,Other advanced economies,Emerging markets")
BIS_HEADER = ("FREQ,EER_TYPE,EER_BASKET,REF_AREA,UNIT_MEASURE,TIME_FORMAT,COLLECTION,"
              "TITLE_TS,TIME_PERIOD,OBS_VALUE,OBS_STATUS,OBS_CONF,OBS_PRE_BREAK")
POLICY = "independent-index-cards-v1"
LIMIT = 2_000_000


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch(url):
    if url not in (OFR, BIS):
        raise ValueError("unlisted source")
    with build_opener(NoRedirect()).open(url, timeout=12) as response:
        if (response.status != 200 or response.geturl() != url
                or response.headers.get_content_type() != "text/csv"):
            raise ValueError("unexpected response")
        raw = response.read(LIMIT + 1)
        if len(raw) > LIMIT:
            raise ValueError("oversized response")
        return raw.decode("utf-8-sig")


def rows(text, header):
    if len(text) > LIMIT:
        raise ValueError("oversized text")
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    fields = header.split(",")
    if next(reader, None) != fields:
        raise ValueError("schema mismatch")
    for row in reader:
        if len(row) != len(fields):
            raise ValueError("wrong width")
        yield row


def number(s):
    if not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", s) or not math.isfinite(float(s)):
        raise ValueError("invalid index level")
    return float(s)


def day_of(s, now):
    day = date.fromisoformat(s)
    if day.isoformat() != s or day > now:
        raise ValueError("invalid observation day")
    return day


def card(series, now, days, url, label, unit, credit, lag):
    result = observations(series, now, days)
    if not math.isfinite(result["change"]):
        raise ValueError("invalid difference")
    result.update(label=label, unit=unit, source=url, attribution=credit,
                  change=round(result["change"], 8), changeUnit=unit,
                  releaseDate=None, releaseTime=None, publicationLag=lag,
                  ageDays=(now-date.fromisoformat(result["asOf"])).days,
                  policy=POLICY, publishAllowed=False, publicJsonAllowed=False,
                  modelAllowed=False, archiveAllowed=False)
    return result


def ofr(text, now):
    # Only the OFR composite and its volatility contribution, no underlying quotes.
    stress, volatility = [], []
    for row in rows(text, OFR_HEADER):
        d = day_of(row[0], now)
        stress.append((d, number(row[1])))
        volatility.append((d, number(row[6])))
    args = ("FSI 지수점", "Office of Financial Research, U.S. Treasury",
            "미국 영업일 기준 2일 지연")
    return {
        "ofr_fsi": card(stress, now, 7, OFR, "OFR 세계 금융스트레스 지수", *args),
        "ofr_fsi_volatility": card(volatility, now, 7, OFR,
                                   "OFR 금융스트레스 변동성 기여분 (VIX와 별개)", *args),
    }


def bis(text, now):
    points = []
    seen = set()
    for r in rows(text, BIS_HEADER):
        if (r[:5] != ["D", "N", "B", "US", "882"] or r[6] != "A"
                or not r[7].startswith("United States - Nominal - Broad (")
                or r[11] != "F" or r[12]):
            raise ValueError("unexpected series, unit, confidentiality or break")
        d = day_of(r[8], now)
        if d in seen:
            raise ValueError("duplicate BIS day")
        seen.add(d)
        if r[10] == "H" and r[9] in ("NaN", ""):
            continue
        if r[10] != "A" or number(r[9]) <= 0:
            raise ValueError("unsupported observation status or level")
        points.append((d, float(r[9])))
    item = card(points, now, 10, BIS, "BIS 미국 명목실효환율 광의 지수 (DXY와 별개)",
                "지수점 (2020=100)", "Bank for International Settlements (BIS), WS_EER D.N.B.US",
                "일별 관측, 통상 주중 주 1회 갱신")
    item["translationNotice"] = "한국어 번역은 BIS 공식 번역이 아닙니다."
    return {"bis_us_neer_broad": item}


def collect(now, read=fetch):
    """Pass the collection date, not a historical backtest date. Returns a local candidate."""
    cards, diagnostics = {}, {}
    for key, url, parse in (("ofr", OFR, ofr), ("bis", BIS, bis)):
        try:
            data = parse(read(url), now)
            stamp = datetime.now(timezone.utc).isoformat()
            for item in data.values():
                item["collectedAt"] = stamp
            cards.update(data)
            result = {"status": "parsed"}
        except HTTPError as exc:
            result = {"status": "http_error", "httpStatus": exc.code}
            exc.close()
        except (OSError, HTTPException):
            result = {"status": "transport_error"}
        except (ValueError, csv.Error, OverflowError):
            result = {"status": "format_error"}
        diagnostics[key] = dict(result, requestedURL=url)
    return dict(schema=POLICY, cards=cards, diagnostics=diagnostics,
                temperature=None, forecast=None, legacyReleaseReady=False)

