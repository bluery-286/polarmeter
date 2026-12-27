"""Optional OFR originals only, independent of the BIS section and market model."""
import csv
import math
from datetime import timezone
from http.client import HTTPException
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

import index_cards as idx

# A per-series release decision for the *projection*. Internal collector cards stay private.
# Edit only at integration review. Neither a response nor a CLI argument can grant permission.
APP = frozenset()
PUBLIC_JSON = frozenset()
SERIES = {"ofr_fsi": "OFR FSI", "ofr_fsi_volatility": "Volatility"}
CREDIT = "Office of Financial Research, U.S. Treasury"
SOURCE = "https://www.financialresearch.gov/financial-stress-index/"
TERMS = "https://www.financialresearch.gov/legal-notices/"
NOTICE = "OFR does not endorse this product."
LAG = "Two US business days"


def project(read):
    keys = SERIES.keys() & APP & PUBLIC_JSON
    if not keys:
        return None
    try:
        raw, at = read("ofr")
        if at.utcoffset() is None:
            return None
        cards = idx.ofr(raw.decode("utf-8-sig"), at.astimezone(ZoneInfo("America/New_York")).date())
        rows = {}
        for key in sorted(keys):
            c = cards.get(key, {})
            if (c.get("status") != "ok" or c.get("policy") != idx.POLICY or c.get("source") != idx.OFR
                    or c.get("attribution") != CREDIT or c.get("unit") != "FSI 지수점"
                    or c.get("modelAllowed") is not False or c.get("archiveAllowed") is not False
                    or type(c.get("price")) not in (int, float) or not math.isfinite(c["price"])):
                continue
            rows[key] = dict(series=SERIES[key], observed=c["asOf"], value=c["price"], unit="FSI points")
        if rows:
            return dict(schema="ofr-display-v1", attribution=CREDIT, source=SOURCE, terms=TERMS,
                        notice=NOTICE, lag=LAG, rows=rows,
                        collected=at.astimezone(timezone.utc).isoformat(timespec="seconds"))
    except HTTPError as exc:
        exc.close()
    except (OSError, HTTPException, ValueError, TypeError, KeyError, OverflowError, csv.Error):
        pass
    return None
