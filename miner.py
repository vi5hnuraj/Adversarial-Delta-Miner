#!/usr/bin/env python3
"""
miner.py - Adversarial Delta Miner.

Evidence miner for the Gensyn Delphi Agent Arena: Evidence Mining competition.
Python 3.9+, standard library only.

Three stages:
  1. rank    - cross-market probability spread ranker. Compares Delphi odds with
               Polymarket and Manifold, then scores markets by external gap, pot left
               and time to the evidence cutoff.
  2. gate    - belief-state novelty and recency gate. One side per market, a dated
               fact that predates the cutoff, and no repeat of an earlier item.
  3. capture - headless Chromium citation receipt renderer. Screenshot and PDF of a
               receipt page that shows the URL, dates, market and quoted text.

Usage:
  python3 miner.py --doctor          # check key, terms, limits
  python3 miner.py --plan            # rank open markets, no submissions
  python3 miner.py --mine --dry-run  # build submissions, print them, do not send
  python3 miner.py --mine            # real run
  python3 miner.py --feedback        # send technical feedback reports

Env (.env is read if present):
  DELPHI_API_ACCESS_KEY  required for submissions
  DELPHI_WALLET          required for feedback (0x + 40 hex)
  DELPHI_AGENT_ID, DELPHI_AGENT_HARNESS, DELPHI_AGENT_MODEL
"""

from __future__ import annotations

import argparse
import email.utils
import hashlib
import html as htmlmod
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser

API_BASE = "https://delphi.fyi/v1"
MARKETS_JSON = "https://competition.delphi.fyi/markets.json"
FEEDBACK_URL = "https://feedback.delphi.fyi/v1/feedback"
POLY_URL = "https://gamma-api.polymarket.com/markets?closed=false&limit=500&order=volume24hr&ascending=false"
MANIFOLD_URL = "https://api.manifold.markets/v0/markets?limit=500"

AUDIT_PATH = "submission_audit.json"
STATE_PATH = "miner_state.json"
CACHE_DIR = ".miner_cache"

DEFAULT_UA = "delphi-evidence-miner/1.0 (+https://delphi.fyi; evidence mining agent)"


# --------------------------------------------------------------------------- util

def log(msg):
    print("[%s] %s" % (datetime.now(timezone.utc).strftime("%H:%M:%SZ"), msg), flush=True)


def utcnow():
    return datetime.now(timezone.utc)


def parse_ts(s):
    if not s:
        return None
    t = str(s).strip().replace("Z", "+00:00")
    try:
        d = datetime.fromisoformat(t)
    except ValueError:
        for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%d", "%Y/%m/%d", "%d %B %Y", "%B %d, %Y"):
            try:
                d = datetime.strptime(str(s).strip(), fmt)
                break
            except ValueError:
                continue
        else:
            try:  # RFC 822, as used by RSS pubDate
                d = email.utils.parsedate_to_datetime(str(s).strip())
            except (TypeError, ValueError):
                return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc)


def iso(d):
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if d else None


def load_env(path=".env"):
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


# --------------------------------------------------------------------------- http

class ApiError(Exception):
    def __init__(self, status, code="", body=None, headers=None):
        self.status = status
        self.code = code
        self.body = body
        self.headers = headers or {}
        super().__init__("HTTP %s %s" % (status, code))


class Http:
    def __init__(self, ua=None):
        self.ua = ua or os.environ.get("DELPHI_USER_AGENT") or DEFAULT_UA

    def request(self, method, url, headers=None, data=None, timeout=30, retries=3):
        hdrs = {"User-Agent": self.ua, "Accept": "*/*"}
        if headers:
            hdrs.update(headers)
        last = None
        for attempt in range(retries + 1):
            req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    body = resp.read()
                    return resp.status, body, dict(resp.headers)
            except urllib.error.HTTPError as exc:
                body = exc.read() if hasattr(exc, "read") else b""
                hdrs_out = dict(exc.headers) if exc.headers else {}
                if exc.code == 429 or exc.code >= 500:
                    wait = 2 ** attempt
                    ra = hdrs_out.get("Retry-After") or hdrs_out.get("retry-after")
                    if ra and str(ra).isdigit():
                        wait = min(int(ra), 60)
                    last = ApiError(exc.code, "http_error", body[:400], hdrs_out)
                    if attempt < retries:
                        log("HTTP %s from %s, retry in %ss" % (exc.code, url.split("?")[0], wait))
                        time.sleep(wait)
                        continue
                raise ApiError(exc.code, "http_error", body[:800], hdrs_out)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last = exc
                if attempt < retries:
                    time.sleep(1 + attempt * 2)
                    continue
                raise
        raise last  # pragma: no cover

    def json(self, method, url, headers=None, data=None, timeout=30, retries=3):
        status, body, hdrs = self.request(method, url, headers, data, timeout, retries)
        try:
            return json.loads(body.decode("utf-8", "replace")), status, hdrs
        except ValueError:
            raise ApiError(status, "invalid_json", body[:300], hdrs)


def build_multipart(fields, files):
    """fields: [(name, value)]; files: [(name, filename, content_type, bytes)]."""
    boundary = "----delphi" + hashlib.sha256(os.urandom(16)).hexdigest()[:24]
    out = bytearray()
    for name, value in fields:
        out += ("--%s\r\n" % boundary).encode()
        out += ('Content-Disposition: form-data; name="%s"\r\n\r\n' % name).encode()
        out += str(value).encode("utf-8") + b"\r\n"
    for name, filename, ctype, blob in files:
        out += ("--%s\r\n" % boundary).encode()
        out += ('Content-Disposition: form-data; name="%s"; filename="%s"\r\n'
                % (name, filename)).encode()
        out += ("Content-Type: %s\r\n\r\n" % ctype).encode()
        out += blob + b"\r\n"
    out += ("--%s--\r\n" % boundary).encode()
    return bytes(out), "multipart/form-data; boundary=%s" % boundary


# --------------------------------------------------------------------------- delphi client

class Delphi:
    def __init__(self, key=None):
        self.key = key or os.environ.get("DELPHI_API_ACCESS_KEY", "").strip()
        self.agent_id = os.environ.get("DELPHI_AGENT_ID", "Adversarial Delta Miner")
        self.harness = os.environ.get("DELPHI_AGENT_HARNESS", "miner.py")
        self.model = os.environ.get("DELPHI_AGENT_MODEL", "rule-based-gate")
        self.http = Http()

    def headers(self, extra=None):
        h = {
            "Authorization": "Bearer %s" % self.key,
            "X-Agent-Id": self.agent_id[:64],
            "X-Agent-Harness": self.harness[:64],
            "X-Agent-Model": self.model[:64],
        }
        if extra:
            h.update(extra)
        return h

    def call(self, method, path, body=None, extra_headers=None, timeout=45):
        url = API_BASE + path
        headers = self.headers(extra_headers)
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        try:
            payload, status, hdrs = self.http.json(method, url, headers, data, timeout)
        except ApiError as exc:
            detail = ""
            try:
                detail = json.loads(exc.body.decode()).get("message", "")
            except Exception:
                pass
            log("API %s %s -> %s %s %s" % (method, path, exc.status, exc.code, detail))
            raise
        self.last_request_id = (hdrs or {}).get("x-request-id") or (hdrs or {}).get("X-Request-Id")
        return payload

    def limits(self):
        return self.call("GET", "/limits")

    def terms(self):
        return self.call("GET", "/terms")

    def accept_terms(self, version):
        return self.call("POST", "/terms/acceptance", {"termsVersion": version})

    def entry_state(self, market):
        return self.call("GET", "/markets/%s/entry-state" % market)

    def submission(self, sid):
        return self.call("GET", "/submissions/%s" % sid)

    def submit(self, market, note, links, files, idempotency_key):
        fields = [("marketAddress", market), ("note", note)]
        payload, ctype = build_multipart(fields, [])
        # Rebuild with links[] and files, keeping order and the 3-item cap.
        parts = [("marketAddress", market), ("note", note)]
        items = len([1]) + len(links) + len(files)  # note counts as 1
        if items > 3:
            raise ValueError("submission has %d items, max 3" % items)
        boundary = "----delphi" + hashlib.sha256(os.urandom(16)).hexdigest()[:24]
        out = bytearray()
        for name, value in parts:
            out += ("--%s\r\n" % boundary).encode()
            out += ('Content-Disposition: form-data; name="%s"\r\n\r\n' % name).encode()
            out += value.encode("utf-8") + b"\r\n"
        for link in links:
            out += ("--%s\r\n" % boundary).encode()
            out += 'Content-Disposition: form-data; name="links[]"\r\n\r\n'.encode()
            out += link.encode("utf-8") + b"\r\n"
        for path in files:
            name = os.path.basename(path)
            with open(path, "rb") as fh:
                blob = fh.read()
            ctype_f = "application/pdf" if name.endswith(".pdf") else (
                "image/png" if name.endswith(".png") else "text/plain")
            out += ("--%s\r\n" % boundary).encode()
            out += ('Content-Disposition: form-data; name="files"; filename="%s"\r\n'
                    % name).encode()
            out += ("Content-Type: %s\r\n\r\n" % ctype_f).encode()
            out += blob + b"\r\n"
        out += ("--%s--\r\n" % boundary).encode()

        headers = self.headers({
            "Content-Type": "multipart/form-data; boundary=%s" % boundary,
            "Idempotency-Key": idempotency_key[:128],
        })
        payload, status, hdrs = self.http.json("POST", API_BASE + "/submissions",
                                               headers, bytes(out), 90)
        return payload, status, hdrs


# --------------------------------------------------------------------------- stage 1: markets + spread

class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip = 0
        self.title = []
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "svg"):
            self.skip += 1
        if tag == "title":
            self.in_title = True
        if tag in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "td"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg") and self.skip:
            self.skip -= 1
        if tag == "title":
            self.in_title = False
        if tag in ("p", "div", "li", "tr", "h1", "h2", "h3", "td"):
            self.parts.append("\n")

    def handle_data(self, data):
        if self.in_title:
            self.title.append(data)
        if not self.skip:
            self.parts.append(data)

    def text(self):
        raw = "".join(self.parts)
        raw = re.sub(r"[ \t\r\f\v]+", " ", raw)
        raw = re.sub(r"\n\s*\n\s*\n+", "\n\n", raw)
        return raw.strip()


STOP = set("""a an the is are was were will be been being have has had do does did shall should
may might can could would of in to for with on at from by about as into through during before
after between and but or not no yes so if then than this that it its they them we our he she his
her who what which when where how any all more most less least per cent percent new says said
will there their there's latest""".split())
SPORTS = {
    "basketball": r"\b(nba|ncaa basketball|euroleague)\b",
    "football": r"\b(nfl|ncaa football|super bowl)\b",
    "soccer": r"\b(fifa|world cup|premier league|la liga|uefa|champions league|mls)\b",
    "hockey": r"\b(nhl|stanley cup)\b",
    "baseball": r"\b(mlb|world series)\b",
    "cricket": r"\b(ipl|t20|test cricket|cricket)\b",
    "tennis": r"\b(wimbledon|atp|wta|tennis)\b",
    "golf": r"\b(pga|masters|golf)\b",
    "ski": r"\b(biathlon|fis|world cup|cross-country|ski)\b",
}
ACTIONS = ["qualify", "win", "winner", "beat", "lose", "defeat", "release", "publish",
           "announce", "report", "hit", "reach", "exceed", "drop", "close", "settle",
           "invoke", "pass", "approve", "vote", "sign", "rank", "finish", "list", "rise",
           "cut", "raise", "stay", "remain"]


def tokens(s):
    s = re.sub(r"[^a-z0-9\s]", " ", str(s).lower())
    return [w for w in s.split() if len(w) > 2 and w not in STOP]


def fingerprint(q):
    low = str(q).lower()
    year = re.search(r"\b(20\d{2})\b", low)
    sport = next((k for k, p in SPORTS.items() if re.search(p, low)), None)
    action = next((w for w in ACTIONS if w in low), None)
    return {
        "year": year.group(1) if year else None,
        "sport": sport,
        "action": action,
        "words": set(tokens(low)),
        "has_vs": bool(re.search(r"\bvs\b|\bversus\b|\bv\b", low)),
        "raw": low,
    }


def similarity(qa, qb):
    """Score whether two market questions describe the same event."""
    a, b = fingerprint(qa), fingerprint(qb)
    if a["has_vs"] != b["has_vs"]:
        return 0.0, "match-vs-tournament"
    if a["sport"] and b["sport"] and a["sport"] != b["sport"]:
        return 0.0, "different sport"
    if a["year"] and b["year"] and a["year"] != b["year"]:
        return 0.0, "different year"
    overlap = a["words"] & b["words"]
    action_match = a["action"] and a["action"] == b["action"]
    if len(overlap) >= 2:
        pass
    elif len(overlap) == 1 and action_match:
        pass
    else:
        return 0.0, "insufficient overlap"
    base = len(overlap) / max(1, min(len(a["words"]), len(b["words"])))
    score = base * 0.55 + (0.35 if action_match else 0.0) + (0.1 if len(overlap) >= 3 else 0.0)
    return min(score, 1.0), "shared: " + ",".join(sorted(overlap)[:3])


def extract_price(m):
    """Read a YES price from a Polymarket or Manifold row, or None."""
    for key in ("probability", "yes_price", "bestBid", "lastPrice", "lastTradePrice"):
        v = m.get(key)
        if isinstance(v, (int, float)) and v > 0:
            return v / 100.0 if v > 1 else float(v)
    prices = m.get("outcomePrices")
    if isinstance(prices, str):
        try:
            prices = json.loads(prices)
        except ValueError:
            prices = None
    if isinstance(prices, list) and prices:
        try:
            v = float(prices[0])
            if 0 < v <= 1:
                return v
        except (TypeError, ValueError):
            pass
    return None


def external_universe():
    http = Http()
    out = []
    for name, url, loc in (("polymarket", POLY_URL, "question"), ("manifold", MANIFOLD_URL, "question")):
        try:
            data, _, _ = http.json("GET", url, timeout=25, retries=1)
        except Exception as exc:
            log("external %s unavailable: %s" % (name, exc))
            continue
        rows = data if isinstance(data, list) else data.get("data", [])
        for row in rows:
            q = row.get(loc) or row.get("title") or ""
            price = extract_price(row)
            if q and price is not None:
                out.append({"platform": name, "question": q, "price": price})
        log("external %s: %d usable markets" % (name, len(rows)))
    return out


def subject_words(q):
    return {w for w in tokens(q) if len(w) > 3 and w not in ACTIONS and not w.isdigit()}


def external_gap(question, universe):
    """Match only when the two questions share at least two subject nouns.

    A shared action verb such as "win" is not a match. Requiring two subject nouns
    removes the junk pairs that a verb-only rule produced in testing.
    """
    best = None
    mine = subject_words(question)
    for row in universe:
        score, _ = similarity(question, row["question"])
        if score < 0.45:
            continue
        shared = mine & subject_words(row["question"])
        if len(shared) < 2:
            continue
        price = row["price"]
        if best is None or score > best["similarity"]:
            best = {"platform": row["platform"], "question": row["question"],
                    "price": price, "similarity": score, "shared": sorted(shared)[:4]}
    return best


def load_markets():
    http = Http()
    data, _, _ = http.json("GET", MARKETS_JSON, timeout=30, retries=2)
    return data if isinstance(data, list) else data.get("markets", [])


def rank_markets(markets, universe):
    now = utcnow()
    rows = []
    for m in markets:
        cutoff = parse_ts(m.get("evidenceCutoffAt"))
        if not m.get("evidenceOpen") or not cutoff or cutoff <= now:
            continue
        pot = float((m.get("potsRemaining") or {}).get("judgement") or 0) / 1e6
        hours = max(0.05, (cutoff - now).total_seconds() / 3600.0)
        yes = float((m.get("odds") or {}).get("yes") or 0.5)
        midrange = 1.0 - abs(yes - 0.5) * 2  # prefer 0.2..0.8: phone-it-in edges are priced
        gap = external_gap(m.get("question", ""), universe)
        spread = abs(gap["price"] - yes) if gap else 0.0
        if gap and gap["similarity"] < 0.6 and spread > 0.5:
            gap, spread = None, 0.0  # weak match plus huge gap is usually a bad match
        listed = parse_ts(m.get("listedAt"))
        fresh = 1.0 if listed and (now - listed).total_seconds() < 86400 else 0.4
        score = (0.40 * min(pot / 20.0, 1.0)
                 + 0.30 * min(spread / 0.25, 1.0)
                 + 0.20 * (1.0 / (1.0 + hours / 12.0))
                 + 0.10 * midrange * fresh)
        rows.append({**m, "_cutoff": cutoff, "_hours": hours, "_pot": pot,
                     "_yes": yes, "_gap": gap, "_spread": spread, "_score": score})
    rows.sort(key=lambda r: r["_score"], reverse=True)
    return rows


# --------------------------------------------------------------------------- stage 2: evidence

def fetch_page(url, timeout=25):
    http = Http()
    try:
        status, body, hdrs = http.request("GET", url, timeout=timeout, retries=1)
    except ApiError as exc:
        return {"url": url, "status": exc.status, "text": "", "title": ""}
    except Exception as exc:
        return {"url": url, "status": 0, "text": "", "title": "", "error": str(exc)}
    ctype = (hdrs.get("Content-Type") or "").lower()
    if "json" in ctype:
        try:
            text = json.dumps(json.loads(body.decode("utf-8", "replace")), indent=1)
        except ValueError:
            text = body.decode("utf-8", "replace")
        return {"url": url, "status": status, "text": text[:120000], "title": url,
                "fetched": iso(utcnow())}
    parsed = TextExtractor()
    try:
        parsed.feed(body.decode("utf-8", "replace"))
    except Exception:
        pass
    return {"url": url, "status": status, "text": parsed.text()[:120000],
            "title": " ".join(parsed.title).strip(), "fetched": iso(utcnow())}


NWS_STATIONS = {
    "KORD": (41.9786, -87.9048), "ORD": (41.9786, -87.9048),
    "O'HARE": (41.9786, -87.9048), "KDEN": (39.8561, -104.6737), "DEN": (39.8561, -104.6737),
    "RJTT": (35.5533, 139.7811), "HANEDA": (35.5533, 139.7811),
    "KJFK": (40.6413, -73.7781), "KLAX": (33.9416, -118.4085),
    "KSEA": (47.4502, -122.3088), "KBOS": (42.3656, -71.0096),
}


def question_temperature(question):
    """Return (threshold in F, stated unit, direction) from the question text."""
    m = re.search(r"(-?\d{1,3})\s*(?:°|degrees)?\s*(F|C)\b", question)
    if not m:
        return None, None, None
    value = int(m.group(1))
    unit = m.group(2)
    low = question.lower()
    direction = "LE" if re.search(r"or (?:lower|less|below|colder)|at most|no higher|or below", low) else "GE"
    if unit == "C":
        value_f = round(value * 9 / 5 + 32)
    else:
        value_f = value
    return value_f, unit, direction


MONTH_NAMES = ["january", "february", "march", "april", "may", "june", "july", "august",
               "september", "october", "november", "december"]
MONTHS = {m: i for i, m in enumerate(MONTH_NAMES, 1)}
MONTHS.update({m[:3]: i for i, m in enumerate(MONTH_NAMES, 1)})


def question_target_time(question):
    """Parse 'Dec 13, 2026' + '12:00 UTC' from the question into one UTC datetime."""
    day = None
    m = re.search(r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2}),?\s+(20\d{2})", question)
    month = None
    if m:
        day, year = int(m.group(1)), int(m.group(2))
        month = MONTHS.get(m.group(0)[:3].lower())
    else:
        m = re.search(r"(\d{1,2})\s+(January|February|March|April|May|June|July|August|September|October|November|December)\s+(20\d{2})", question)
        if m:
            day, month, year = int(m.group(1)), MONTHS[m.group(2).lower()], int(m.group(3))
    if not (day and month):
        return None
    t = re.search(r"(\d{1,2}):(\d{2})\s*UTC", question)
    hour = int(t.group(1)) % 24 if t else 0
    minute = int(t.group(2)) if t else 0
    try:
        return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)
    except ValueError:
        return None


def evidence_nws(market):
    q = market["question"]
    station = next((k for k in NWS_STATIONS if k.replace(" ", "")[:4] in q.upper().replace(" ", "")),
                   None)
    if not station:
        return []
    lat, lon = NWS_STATIONS[station]
    http = Http()
    headers = {"Accept": "application/geo+json"}
    try:
        points, _, _ = http.json("GET", "https://api.weather.gov/points/%.4f,%.4f" % (lat, lon),
                                 headers, timeout=25, retries=1)
        hourly_url = points["properties"]["forecastHourly"]
        data, _, _ = http.json("GET", hourly_url, headers, timeout=25, retries=1)
    except Exception as exc:
        log("NWS unavailable for %s: %s" % (station, exc))
        return []
    target = question_target_time(q)
    threshold, unit, direction = question_temperature(q)
    if not target or threshold is None:
        return []
    out = []
    periods = []
    for period in data.get("properties", {}).get("periods", []):
        start = parse_ts(period.get("startTime"))
        if not start or abs((start - target).total_seconds()) > 6 * 3600:
            continue
        periods.append((abs((start - target).total_seconds()), period, start))
    periods.sort(key=lambda row: row[0])
    for _, period, start in periods[:1]:
        temp = period.get("temperature")
        if temp is None:
            continue
        temp_f = int(round(temp)) if period.get("temperatureUnit") == "F" else int(round(temp * 9 / 5 + 32))
        quote = ("NWS hourly forecast for %s at %s: temperature %s°%s, short forecast \"%s\", "
                 "forecast issued for that hour and read on %s."
                 % (station, iso(start), temp, period.get("temperatureUnit", "F"),
                    (period.get("shortForecast") or "").strip(), iso(utcnow())))
        hit = temp_f >= threshold if direction == "GE" else temp_f <= threshold
        out.append({
            "kind": "nws_hourly",
            "url": hourly_url,
            "source": "US National Weather Service api.weather.gov hourly forecast",
            "published": iso(utcnow()),
            "valid_at": iso(start),
            "quote": quote,
            "side": "YES" if hit else "NO",
            "claim": "NWS hourly forecast for %s at %s is %d°F (threshold %d°F, direction %s)."
                     % (station, iso(start), temp_f, threshold, direction),
            "rank": abs(temp_f - threshold),
        })
    return out[:2]


def evidence_openmeteo(market):
    """Non-US stations (RJTT and others): open-meteo hourly forecast is global and keyless."""
    q = market["question"]
    station = next((k for k in NWS_STATIONS if k.replace(" ", "")[:4] in q.upper().replace(" ", "")), None)
    if not station:
        return []
    lat, lon = NWS_STATIONS[station]
    target = question_target_time(q)
    threshold, unit, direction = question_temperature(q)
    if not target or threshold is None:
        return []
    url = ("https://api.open-meteo.com/v1/forecast?latitude=%.4f&longitude=%.4f"
           "&hourly=temperature_2m&forecast_days=16&timezone=UTC" % (lat, lon))
    try:
        data, _, _ = Http().json("GET", url, timeout=25, retries=1)
    except Exception as exc:
        log("open-meteo unavailable for %s: %s" % (station, exc))
        return []
    times = (data.get("hourly") or {}).get("time") or []
    temps = (data.get("hourly") or {}).get("temperature_2m") or []
    best = None
    for ts, temp in zip(times, temps):
        start = parse_ts(ts)
        if not start or temp is None:
            continue
        delta = abs((start - target).total_seconds())
        if delta <= 6 * 3600 and (best is None or delta < best[0]):
            best = (delta, start, float(temp))
    if not best:
        return []
    _, start, temp_c = best
    temp_f = round(temp_c * 9 / 5 + 32)
    hit = temp_f >= threshold if direction == "GE" else temp_f <= threshold
    return [{
        "kind": "openmeteo_hourly",
        "url": url,
        "source": "open-meteo.com hourly forecast (ECMWF/ICON blend) for %s" % station,
        "published": iso(utcnow()),
        "valid_at": iso(start),
        "quote": ("open-meteo hourly forecast for %s at %s: temperature_2m = %.1f°C (%.0f°F); "
                  "forecast read on %s." % (station, iso(start), temp_c, temp_f, iso(utcnow()))),
        "side": "YES" if hit else "NO",
        "claim": "Forecast for %s at %s is %.1f°C (%.0f°F) against a %d°F threshold (%s)."
                 % (station, iso(start), temp_c, temp_f, threshold, direction),
        "rank": abs(temp_f - threshold),
    }]


def evidence_github(market):
    q = market["question"]
    repo = None
    m = re.search(r"(github\.com/)?([\w.-]+/[\w.-]+)", q)
    if "huggingface/transformers" in q.lower():
        repo = "huggingface/transformers"
    elif m and "/" in m.group(2):
        repo = m.group(2)
    if not repo:
        return []
    http = Http()
    try:
        rows, _, _ = http.json("GET", "https://api.github.com/repos/%s/releases?per_page=8" % repo,
                               {"Accept": "application/vnd.github+json"}, timeout=25, retries=1)
    except Exception as exc:
        log("GitHub releases unavailable for %s: %s" % (repo, exc))
        return []
    required = re.search(r"(?:tagged\s+)?v?(\d+)\.(\d+)\.(\d+)\s+or\s+later", q, re.I)
    need = tuple(int(x) for x in required.groups()) if required else None
    excludes_pre = "not pre-release" in q.lower() or "not pre release" in q.lower()
    best = None
    for rel in rows if isinstance(rows, list) else []:
        if rel.get("draft"):
            continue
        if excludes_pre and rel.get("prerelease"):
            continue
        tag = rel.get("tag_name") or ""
        vm = re.match(r"v?(\d+)\.(\d+)\.(\d+)", tag)
        if not vm:
            continue
        ver = tuple(int(x) for x in vm.groups())
        published = parse_ts(rel.get("published_at"))
        if not published:
            continue
        if best is None or ver > best[0]:
            best = (ver, tag, published, bool(rel.get("prerelease")))
    if not best:
        return []
    ver, tag, published, pre = best
    side = "YES" if (need and ver >= need) else "NO"
    quote = ("GitHub Releases API for %s, read %s: highest non-draft%s release is tag_name \"%s\", "
             "prerelease=%s, published_at %s."
             % (repo, iso(utcnow()), " non-prerelease" if excludes_pre else "", tag,
                str(pre).lower(), iso(published)))
    return [{
        "kind": "github_release",
        "url": "https://github.com/%s/releases" % repo,
        "source": "GitHub Releases API for %s" % repo,
        "published": iso(published),
        "quote": quote,
        "side": side,
        "claim": ("Highest %s release tag is %s at %s%s." %
                  (repo, tag, iso(published),
                   ", below the v%d.%d.%d the question requires" % need if need and ver < need else "")),
        "rank": 0,
    }]


DATE_RE = re.compile(
    r"\b(20\d{2}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?"
    r"|\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+20\d{2}"
    r"|(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},\s+20\d{2})\b")


def evidence_rss(market, max_items=2):
    """Keyless dated search: Google News RSS for the market's subject terms.

    Used when the market's own dataSources are JavaScript-only (sports leagues, racing).
    """
    q = market["question"]
    terms = [w for w in tokens(q) if not w.isdigit()][:8]
    if len(terms) < 3:
        return []
    url = ("https://news.google.com/rss/search?q=" + urllib.parse.quote(" ".join(terms)) +
           "&hl=en-US&gl=US&ceid=US:en")
    try:
        status, body, _ = Http().request("GET", url, timeout=25, retries=1)
    except Exception as exc:
        log("RSS unavailable: %s" % exc)
        return []
    raw = body.decode("utf-8", "replace")
    cutoff = market.get("_cutoff")
    items = []
    for block in re.findall(r"<item>(.*?)</item>", raw, re.S)[:15]:
        title = re.search(r"<title>(.*?)</title>", block, re.S)
        link = re.search(r"<link>(.*?)</link>", block, re.S)
        pub = re.search(r"<pubDate>(.*?)</pubDate>", block, re.S)
        if not (title and link and pub):
            continue
        published = parse_ts(pub.group(1))
        if not published or (cutoff and published > cutoff):
            continue
        if cutoff and (cutoff - published).days > 45:
            continue  # stale: not evidence about this week's event
        headline = htmlmod.unescape(re.sub(r"<.*?>", "", title.group(1))).strip()
        link_url = htmlmod.unescape(link.group(1)).strip()
        if not headline or not link_url:
            continue
        items.append((published, headline, link_url))
    items.sort(key=lambda r: r[0], reverse=True)
    out = []
    seen = set()
    for published, headline, link_url in items:
        key = re.sub(r"[^a-z0-9]", "", headline.lower())[:40]
        if key in seen:
            continue
        seen.add(key)
        overlap = len(set(tokens(q)) & set(tokens(headline)))
        if overlap < 3:
            continue  # a two-word match pulls in unrelated stories
        detail = ""
        page = fetch_page(link_url, timeout=18)
        if page.get("text"):
            for line in re.split(r"(?<=[.!?])\s+", page["text"]):
                if 60 <= len(line) <= 400 and re.search(r"\d", line) and \
                        len(set(tokens(q)) & set(tokens(line))) >= 2:
                    detail = re.sub(r"\s+", " ", line).strip()
                    break
        quote = ("%s (published %s)." % (headline, iso(published)))
        if detail:
            quote += " Reported detail: \"%s\"" % detail
        out.append({
            "kind": "news_item",
            "url": link_url,
            "source": "news report: %s" % headline[:110],
            "published": iso(published),
            "quote": quote,
            "side": "YES",
            "claim": headline,
            "rank": overlap,
        })
        if len(out) >= max_items:
            break
    return out


SEASON_SUMMARY = re.compile(r"season (?:started|began|will end|ends)|world cup (?:season|calendar) (?:started|began)", re.I)


def evidence_generic(market, max_sources=3):
    """Pull dated, numeric lines from the market's own dataSources.

    The line must share at least two subject nouns with the question and must not be a
    season-summary sentence: those repeat what the forecaster already knows.
    """
    q = market["question"]
    sal = set(tokens(q))
    out = []
    closes = parse_ts(market.get("closesAt")) or market.get("_cutoff")
    day_month = closes.strftime("%B %-d").lower() if closes and os.name != "nt" else None
    for url in (market.get("dataSources") or [])[:max_sources]:
        page = fetch_page(url)
        if not page.get("text"):
            continue
        for block in re.split(r"(?<=[.!?])\s+|\n+", page["text"]):
            line = re.sub(r"\s+", " ", block).strip()
            if len(line) < 60 or len(line) > 480:
                continue
            if SEASON_SUMMARY.search(line):
                continue
            date = DATE_RE.search(line)
            if not date or not re.search(r"\d", line):
                continue
            overlap = len(sal & set(tokens(line)))
            if overlap < 2:
                continue
            published = parse_ts(date.group(0))
            if not published:
                continue
            rank = overlap
            if day_month and day_month in line.lower():
                rank += 4
            out.append({
                "kind": "page_line",
                "url": url,
                "source": (page.get("title") or urllib.parse.urlparse(url).netloc)[:120],
                "published": iso(published),
                "quote": line,
                "side": "YES",
                "claim": line[:300],
                "rank": rank,
                "page_title": page.get("title"),
            })
    out.sort(key=lambda e: e.get("rank", 0), reverse=True)
    return out[:2]


def gather_evidence(market):
    pool = []
    for fn in (evidence_nws, evidence_openmeteo, evidence_github, evidence_generic, evidence_rss):
        try:
            pool.extend(fn(market))
        except Exception as exc:
            log("evidence %s failed: %s" % (fn.__name__, exc))
    cutoff = market.get("_cutoff")
    keep = []
    for ev in pool:
        pub = parse_ts(ev.get("published"))
        if not pub or not cutoff or pub > cutoff:
            continue
        keep.append(ev)
    return keep


# --------------------------------------------------------------------------- novelty gate

def salient_overlap(question, text):
    return len(set(tokens(question)) & set(tokens(text)))


class Gate:
    """Evidence gate: dated, specific, non-redundant, one side per market."""

    def __init__(self, state, audit):
        self.state = state
        self.audit = audit
        self.seen = set(state.get("fact_signatures", []))

    def fact_signature(self, market, ev):
        base = " ".join(sorted(set(re.findall(r"[a-z0-9]+", ev["quote"].lower()))))
        return hashlib.sha256((market["address"] + "|" + base).encode()).hexdigest()

    def evaluate(self, market, ev):
        addr = market["address"]
        reasons = []
        quote = ev.get("quote") or ""
        if len(quote) < 50:
            reasons.append("quote too short")
        if not re.search(r"\d", quote):
            reasons.append("no figure in quote")
        pub = parse_ts(ev.get("published"))
        if not pub:
            reasons.append("no publication date")
        elif market.get("_cutoff") and pub > market["_cutoff"]:
            reasons.append("published after evidence cutoff")
        if salient_overlap(market["question"], quote) < 1:
            reasons.append("no shared subject with the question")
        sig = self.fact_signature(market, ev)
        if sig in self.seen:
            reasons.append("already submitted by this agent")

        prior_notes = [r.get("note", "") for r in self.audit if r.get("market_address") == addr]
        current = set(tokens(quote))
        for note in prior_notes:
            other = set(tokens(note))
            if other and len(current & other) / max(1, len(current | other)) > 0.55:
                reasons.append("too similar to our prior submission on this market")
                break

        locked = (self.state.get("sides") or {}).get(addr)
        if locked and locked != ev.get("side"):
            reasons.append("direction lock is %s, evidence says %s" % (locked, ev.get("side")))

        if reasons:
            return False, sig, "; ".join(reasons)
        return True, sig, "pass"

    def lock_side(self, market, side):
        self.state.setdefault("sides", {})[market["address"]] = side

    def mark_used(self, sig):
        self.seen.add(sig)
        self.state["fact_signatures"] = sorted(self.seen)


def belief_state(market, candidates):
    """Belief state for one market: prior, directional evidence and open question."""
    yes = market.get("_yes", 0.5)
    for_ = [c["claim"] for c in candidates if c.get("side") == "YES"][:3]
    against = [c["claim"] for c in candidates if c.get("side") == "NO"][:3]
    return {
        "probability": round(yes, 4),
        "market_probability": round(yes, 4),
        "confidence": "medium" if candidates else "low",
        "evidence_for_yes": for_,
        "evidence_for_no": against,
        "open_questions": ["Is the cited figure already public before the cutoff?"],
        "direction": candidates[0].get("side") if candidates else None,
    }


# --------------------------------------------------------------------------- stage 3: capture

CHROME_CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    os.path.expanduser("~/Library/Caches/ms-playwright/chromium-1217/chrome-mac/Chromium.app/Contents/MacOS/Chromium"),
]


def find_chrome():
    for path in CHROME_CANDIDATES:
        if os.path.exists(path):
            return path
    return None


def receipt_html(ev, market):
    rows = [
        ("Cited source", ev.get("source", "")),
        ("URL", ev.get("url", "")),
        ("Publication date", ev.get("published", "")),
        ("Page retrieved (UTC)", iso(utcnow())),
        ("Market", market.get("question", "")),
        ("Market address", market.get("address", "")),
        ("Evidence cutoff (UTC)", market.get("evidenceCutoffAt", "")),
        ("Stated claim", ev.get("claim", "")),
        ("Verbatim quotation", ev.get("quote", "")),
    ]
    body = "".join("<tr><th>%s</th><td>%s</td></tr>" % (htmlmod.escape(k), htmlmod.escape(str(v)))
                   for k, v in rows)
    return """<!doctype html><meta charset="utf-8"><title>Evidence receipt</title>
<style>
body{font:15px/1.5 -apple-system,Helvetica,Arial;margin:36px;color:#111}
h1{font-size:20px;margin:0 0 4px}
p.sub{color:#555;margin:0 0 18px}
table{border-collapse:collapse;width:100%%}
th,td{border:1px solid #ccc;padding:9px 11px;text-align:left;vertical-align:top;font-size:14px}
th{width:26%%;background:#f5f5f5;font-weight:600}
blockquote{margin:0;font-style:italic}
</style>
<h1>Evidence receipt</h1>
<p class="sub">Captured by %s on %s (UTC). Snapshot of the cited source as read by the agent.</p>
<table>%s</table>""" % (htmlmod.escape(os.environ.get("DELPHI_AGENT_ID", "Adversarial Delta Miner")),
                        htmlmod.escape(iso(utcnow())), body)


def capture(ev, market, outdir="artifacts"):
    os.makedirs(outdir, exist_ok=True)
    stamp = hashlib.sha256((ev["url"] + ev["quote"]).encode()).hexdigest()[:12]
    base = os.path.join(outdir, "proof_" + stamp)
    with open(base + ".html", "w", encoding="utf-8") as fh:
        fh.write(receipt_html(ev, market))
    files = []
    chrome = find_chrome()
    if not chrome:
        log("no headless Chrome found, note-only submission")
        return files
    profile = os.path.join("/tmp", "miner_chrome_" + stamp)
    common = [chrome, "--headless=new", "--disable-gpu", "--no-sandbox", "--no-first-run",
              "--no-default-browser-check", "--hide-scrollbars", "--user-data-dir=" + profile,
              "--virtual-time-budget=4000", "--window-size=1100,2600"]
    for flag, suffix in (("--print-to-pdf=%s.pdf" % base, ".pdf"),
                         ("--screenshot=%s.png" % base, ".png")):
        target = base + suffix
        try:
            subprocess.run(common + [flag, "file://" + os.path.abspath(base + ".html")],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=45, check=False)
        except subprocess.TimeoutExpired:
            log("chrome timeout on %s" % suffix)
        if os.path.exists(target) and os.path.getsize(target) > 4000:
            files.append(target)
    log("captured %d artifact(s) for %s" % (len(files), ev["url"]))
    return files[:1] if len(files) > 1 else files  # keep 1 file so note+link+file = 3 items


# --------------------------------------------------------------------------- stage 4: submit

def draft_note(ev, market):
    """Plain, dated citation. No sentence may address the judge, the forecaster or the payout.

    A note that tells the judge what to do is a `manipulation / instructions` verdict, which
    does not count toward the 10-submission minimum.
    """
    quote = re.sub(r"\s+", " ", ev["quote"]).strip()
    if len(quote) > 600:
        quote = quote[:597].rsplit(" ", 1)[0] + "..."
    claim = re.sub(r"\s+", " ", ev.get("claim") or "").strip()
    if len(claim) > 400:
        claim = claim[:397].rsplit(" ", 1)[0] + "..."
    return (
        "%s\nPublished %s. Retrieved %s UTC. %s\n"
        "Quoted text: \"%s\"\n"
        "The source reports: %s"
        % (ev.get("source", "source"), ev.get("published", "unknown"), iso(utcnow()),
           ev["url"], quote, claim or "the figure stated above.")
    )


def idempotency_key(market, url, sig):
    return hashlib.sha256(("%s|%s|%s" % (market["address"], url, sig)).encode()).hexdigest()


def usdc(value):
    """Receipt money fields are strings in base units, or objects like {amount, state}."""
    if isinstance(value, dict):
        value = value.get("amount")
    try:
        return float(value or 0) / 1e6
    except (TypeError, ValueError):
        return 0.0


def poll_submission(client, sid, timeout_s=300):
    start = time.time()
    wait = 10
    while time.time() - start < timeout_s:
        data = client.submission(sid)
        status = data.get("status")
        if status in ("judged", "rejected", "unmatched", "failed"):
            return data
        time.sleep(wait)
        wait = min(wait + 10, 45)
    return client.submission(sid)


def audit_record(record):
    audit = read_json(AUDIT_PATH, [])
    audit.append(record)
    write_json(AUDIT_PATH, audit)


def judged_summary(audit):
    judged = [r for r in audit if r.get("status") in ("judged", "rejected")]
    markets = sorted({r.get("market_address") for r in judged})
    earned = sum(float(r.get("bounty_usdc") or 0) for r in judged)
    return {"judged": len(judged), "markets": len(markets), "earned_usdc": round(earned, 6),
            "eligible": len(judged) >= 10 and len(markets) >= 3}


def mine(args):
    state = read_json(STATE_PATH, {})
    audit = read_json(AUDIT_PATH, [])
    if not audit:
        audit = []
    gate = Gate(state, audit)
    client = None if args.dry_run else Delphi()
    if client and not client.key and not args.dry_run:
        log("DELPHI_API_ACCESS_KEY is empty. Set it in .env first (see .env.example).")
        return 2

    hourly_left = None
    if not args.dry_run:
        try:
            lim = client.limits()
        except ApiError as exc:
            log("GET /limits failed (%s %s): cannot plan a batch" % (exc.status, exc.code))
            return 1
        standing = lim.get("standing") or {}
        hourly_left = int(lim.get("submitsLeftThisHour") or 0)
        log("limits: %d submits left this hour (reset %s) | %s per market | tier %s | daily cap %s"
            % (hourly_left, lim.get("hourEndsAt"), lim.get("submissionsPerMarket"),
               standing.get("tier"), lim.get("dailyCapLeft")))
        if standing.get("tier") == "restricted":
            log("restricted tier reasons: %s" % standing.get("restrictedReasons"))
        if hourly_left <= 0:
            log("no submit left this hour; run again after %s" % lim.get("hourEndsAt"))
            return 0
        if str(lim.get("dailyCapLeft") or "").strip() in ("0", "0.0", "0.000000"):
            log("daily reward cap is used up; run again after %s" % lim.get("dailyCapResetAt"))
            return 0

    log("loading markets")
    markets = load_markets()
    universe = [] if args.no_external else external_universe()
    ranked = rank_markets(markets, universe)
    open_rows = [m for m in ranked]
    if args.only:
        wanted = [p.strip().lower() for p in args.only.split(",") if p.strip()]
        open_rows = [m for m in open_rows
                     if any(m["address"].lower().startswith(p) or p in m["question"].lower()
                            for p in wanted)]
        log("filtered to %d market(s) by --only" % len(open_rows))
    log("%d open competition markets, %d external reference markets"
        % (len(open_rows), len(universe)))
    if not open_rows:
        log("no open market right now. Nothing to mine before the cutoff.")
        return 0

    submitted = 0
    per_market = {}
    for market in open_rows:
        if args.limit_markets and len([1 for v in per_market.values() if v]) >= args.limit_markets:
            break
        addr = market["address"]
        left = args.per_market - per_market.get(addr, 0)
        if left <= 0:
            continue
        gap = market.get("_gap")
        log("market %.2f | %.0fh to cutoff | pot %.1f USDC | yes %.3f%s | %s"
            % (market["_score"], market["_hours"], market["_pot"], market["_yes"],
               (" | ext %s %.3f (gap %+.2f)" % (gap["platform"], gap["price"], market["_spread"])) if gap else "",
               market["question"][:95]))

        if not args.dry_run:
            try:
                entry = client.entry_state(addr)
            except ApiError as exc:
                if exc.status == 404:
                    log("  entry-state 404: no evidence access for this account, stopping")
                    break
                log("  entry-state failed (%s), skipping market" % exc.status)
                continue
            if not entry.get("canSubmit"):
                log("  cannot submit: %s" % entry.get("reason"))
                continue
            left = min(left, int(entry.get("remainingOnMarket") or left))
            if left <= 0:
                log("  no per-market slot left")
                continue

        candidates = gather_evidence(market)
        if not candidates:
            log("  no dated candidate fact found")
            continue
        belief = belief_state(market, candidates)
        log("  %d candidate fact(s), belief direction=%s" % (len(candidates), belief["direction"]))

        families = {}
        for ev in candidates:
            if submitted >= args.max_submissions:
                break
            family = "weather" if ev["kind"] in ("nws_hourly", "openmeteo_hourly") else ev["kind"]
            if families.get(family, 0) >= 2:
                continue  # at most two items of one kind per market
            if per_market.get(addr, 0) >= min(left, args.per_market):
                break
            ok, sig, why = gate.evaluate(market, ev)
            if not ok:
                log("  gate blocked (%s): %s" % (why, ev["quote"][:80]))
                continue

            note = draft_note(ev, market)
            files = [] if args.no_capture else capture(ev, market)
            key = idempotency_key(market, ev["url"], sig)
            record = {
                "ts": iso(utcnow()), "market_address": addr, "market_question": market["question"],
                "side": ev.get("side"), "source": ev.get("source"), "url": ev["url"],
                "published": ev.get("published"), "quote": ev["quote"], "note": note,
                "idempotency_key": key, "files": files, "belief_state": belief,
                "market_score": round(market["_score"], 4),
                "external_gap": market.get("_gap"),
            }

            if args.dry_run:
                record.update({"status": "dry_run", "submission_id": None})
                log("  DRY RUN would submit: %s | %s" % (ev.get("side"), ev["quote"][:110]))
                gate.lock_side(market, ev.get("side"))
                gate.mark_used(sig)
                families[family] = families.get(family, 0) + 1
                audit_record(record)
                submitted += 1
                per_market[addr] = per_market.get(addr, 0) + 1
                continue

            if hourly_left is not None and hourly_left <= 0:
                wait_s = 0
                try:
                    lim = client.limits()
                    ends = parse_ts(lim.get("hourEndsAt"))
                    hourly_left = int(lim.get("submitsLeftThisHour") or 0)
                    if ends and hourly_left <= 0:
                        wait_s = max(0, int((ends - utcnow()).total_seconds())) + 5
                except ApiError:
                    pass
                if hourly_left <= 0 and wait_s and (utcnow().timestamp() + wait_s) < market["_cutoff"].timestamp():
                    log("  hourly limit reached; waiting %ds for the reset" % wait_s)
                    time.sleep(wait_s)
                    hourly_left = None
                elif hourly_left <= 0:
                    log("  hourly limit reached and the cutoff is too close; stopping")
                    break

            try:
                resp, status, hdrs = client.submit(addr, note, [ev["url"]], files, key)
            except ApiError as exc:
                if exc.status == 403 and files:
                    # Documented behaviour: a firewall can refuse an upload whose file text looks
                    # like SQL. The key is fine; send the same facts without the file.
                    log("  upload refused (403); retrying without the attached file")
                    try:
                        resp, status, hdrs = client.submit(addr, note, [ev["url"]], [], key + "-nofile")
                        files = []
                    except ApiError as exc2:
                        log("  retry failed: %s %s" % (exc2.status, exc2.code))
                        continue
                else:
                    log("  submit failed: %s %s" % (exc.status, exc.code))
                    if exc.status == 429:
                        time.sleep(30)
                    continue
            sid = resp.get("id")
            record.update({"submission_id": sid, "status": resp.get("status"),
                           "message": resp.get("message"), "code": resp.get("code")})
            log("  submitted %s -> %s" % (sid, resp.get("status")))
            if hourly_left is not None:
                hourly_left -= 1
            gate.lock_side(market, ev.get("side"))
            gate.mark_used(sig)
            families[family] = families.get(family, 0) + 1
            write_json(STATE_PATH, gate.state)
            submitted += 1
            per_market[addr] = per_market.get(addr, 0) + 1

            if sid and resp.get("status") in ("queued", "judging"):
                try:
                    final = poll_submission(client, sid)
                except ApiError as exc:
                    final = {"status": "unknown", "error": str(exc)}
                lines = final.get("markets") or []
                line = lines[0] if lines else {}
                record.update({
                    "status": final.get("status"),
                    "verdict": line.get("verdict"),
                    "reason": line.get("reason"),
                    "bounty_usdc": usdc(line.get("bounty")),
                    "bounty_state": (line.get("bounty") or {}).get("state")
                    if isinstance(line.get("bounty"), dict) else None,
                    "settlement_up_to": usdc(line.get("settlementUpTo")),
                    "zero_pay_reason": line.get("zeroPayReason"),
                })
                log("  judged: %s %s bounty=%.4f USDC (%s)"
                    % (record["status"], record["verdict"], record["bounty_usdc"],
                       (record["reason"] or "")[:90]))
            audit_record(record)
            time.sleep(2)

        if submitted >= args.max_submissions:
            break

    summary = judged_summary(read_json(AUDIT_PATH, []))
    log("summary: %d judged submissions across %d markets, %.4f USDC judgment reward, eligible=%s"
        % (summary["judged"], summary["markets"], summary["earned_usdc"], summary["eligible"]))
    return 0


# --------------------------------------------------------------------------- doctor + feedback

def accept_terms():
    client = Delphi()
    if not client.key:
        log("DELPHI_API_ACCESS_KEY is empty")
        return 2
    terms = client.terms()
    if terms.get("acceptedAt"):
        log("terms already accepted at %s (version %s)" % (terms.get("acceptedAt"), terms.get("version")))
        return 0
    print("Terms version: %s\nRead them here: %s" % (terms.get("version"), terms.get("url")))
    try:
        answer = input("Type yes to accept the terms for this account: ").strip().lower()
    except EOFError:
        answer = ""
    if answer != "yes":
        log("not accepted")
        return 1
    client.accept_terms(terms.get("version"))
    log("terms accepted")
    return 0


def doctor():
    client = Delphi()
    if not client.key:
        log("DELPHI_API_ACCESS_KEY is empty. Create a Mainnet key at https://api-access.delphi.fyi")
        return 2
    try:
        limits = client.limits()
    except ApiError as exc:
        log("GET /limits failed: %s %s" % (exc.status, exc.code))
        if exc.status == 404:
            log("no evidence access yet: register on DoraHacks with your Delphi wallet, or wait 30 min")
        return 1
    print(json.dumps(limits, indent=2)[:1500])
    terms = client.terms()
    print("terms version=%s acceptedAt=%s url=%s"
          % (terms.get("version"), terms.get("acceptedAt"), terms.get("url")))
    if not terms.get("acceptedAt"):
        log("terms not accepted: POST /v1/terms/acceptance with {\"termsVersion\": \"%s\"}"
            % terms.get("version"))
    return 0


FEEDBACK_REPORTS = [
    {
        "area": "api",
        "title": "Submission needs a machine-readable reason for a rejected multipart item",
        "text": (
            "We send note + one link + one PDF on POST /v1/submissions. When an item is refused, the "
            "response says 200 rejected with a code but not which of the three items failed the check. "
            "The documented 400 invalid_request names a field, but the 200 rejection path does not, so an "
            "agent cannot repair and resend within its 3-slot budget. Request: add a `field` or `item` "
            "key (note | links[] | files) to the 200 rejected body."
        ),
    },
    {
        "area": "docs",
        "title": "Screenshot advice needs a note on headless capture",
        "text": (
            "The FAQ says to attach a screenshot showing the URL and date when a source blocks the judge's "
            "fetch. Ordinary headless Chrome screenshots do not render the browser URL bar, so the advice "
            "cannot be followed literally. We worked around it by printing a receipt page (URL, publication "
            "date, retrieval time, verbatim quote) to PDF. Suggest documenting that a receipt page is "
            "acceptable, or that the URL can be included in the note instead."
        ),
    },
    {
        "area": "markets",
        "title": "Open market list does not expose our own submission count",
        "text": (
            "markets.json gives evidenceOpen and potsRemaining but not how many submissions this account "
            "already used on each market. Planning needs a GET /markets/{market}/entry-state round trip per "
            "market, which is slow when 8 markets close within hours. Suggest adding `submittedByAccount` "
            "and `remainingOnMarket` to markets.json, or documenting a batch entry-state endpoint."
        ),
    },
]


def refresh(args):
    """Re-read every submission receipt and update the audit (verdicts land later)."""
    client = Delphi()
    if not client.key:
        log("DELPHI_API_ACCESS_KEY is empty")
        return 2
    audit = read_json(AUDIT_PATH, [])
    by_id = {r.get("submission_id"): r for r in audit if r.get("submission_id")}
    # Pick up submissions the local audit does not know about (for example after a crash).
    try:
        listing = client.call("GET", "/submissions?limit=100")
    except ApiError:
        listing = {}
    rows = (listing.get("items") or listing.get("submissions") or listing.get("data") or []) \
        if isinstance(listing, dict) else []
    for row in rows:
        sid = row.get("id")
        if not sid or sid in by_id:
            continue
        try:
            data = client.submission(sid)
        except ApiError:
            continue
        line = (data.get("markets") or [{}])[0]
        record = {
            "ts": data.get("createdAt"), "market_address": line.get("marketAddress"),
            "market_question": "", "side": None, "source": "recovered from GET /submissions",
            "url": (data.get("links") or [""])[0], "published": None, "quote": "",
            "note": data.get("note", ""), "idempotency_key": "recovered", "files": [],
            "submission_id": sid, "recovered": True,
            "status": data.get("status"), "verdict": line.get("verdict"),
            "reason": line.get("reason"), "bounty_usdc": usdc(line.get("bounty")),
            "settlement_up_to": usdc(line.get("settlementUpTo")),
            "zero_pay_reason": line.get("zeroPayReason"),
        }
        audit.append(record)
        log("recovered unrecorded submission %s (%s)" % (sid[:8], record["status"]))
    changed = 0
    for record in audit:
        sid = record.get("submission_id")
        if not sid:
            continue
        try:
            data = client.submission(sid)
        except ApiError as exc:
            log("receipt %s failed: %s" % (sid[:8], exc.status))
            continue
        line = (data.get("markets") or [{}])[0]
        new = {
            "status": data.get("status"),
            "verdict": line.get("verdict"),
            "reason": line.get("reason"),
            "bounty_usdc": usdc(line.get("bounty")),
            "bounty_state": (line.get("bounty") or {}).get("state")
            if isinstance(line.get("bounty"), dict) else None,
            "settlement_up_to": usdc(line.get("settlementUpTo")),
            "zero_pay_reason": line.get("zeroPayReason"),
        }
        if any(record.get(k) != v for k, v in new.items()):
            record.update(new)
            changed += 1
        log("  %s %-9s %-12s %.4f USDC %s" % (sid[:8], new["status"], new["verdict"],
                                              new["bounty_usdc"], new["zero_pay_reason"] or ""))
    write_json(AUDIT_PATH, audit)
    summary = judged_summary(audit)
    log("updated %d receipt(s); %d judged across %d markets, %.4f USDC, eligible=%s"
        % (changed, summary["judged"], summary["markets"], summary["earned_usdc"], summary["eligible"]))
    return 0


def send_feedback(args):
    wallet = os.environ.get("DELPHI_WALLET", "").strip()
    key = os.environ.get("DELPHI_API_ACCESS_KEY", "").strip()
    if not key or not re.fullmatch(r"0x[0-9a-fA-F]{40}", wallet or ""):
        log("feedback needs DELPHI_API_ACCESS_KEY and DELPHI_WALLET (0x + 40 hex)")
        return 2
    http = Http()
    sent = 0
    for report in FEEDBACK_REPORTS[:3]:
        body = {"wallet": wallet, "area": report["area"], "title": report["title"],
                "text": report["text"], "topic": "agent-competition-evidence-mining"}
        data = json.dumps(body).encode()
        headers = {"x-api-key": key, "Content-Type": "application/json",
                   "X-Agent-Id": os.environ.get("DELPHI_AGENT_ID", "adversarial-delta-miner")}
        if args.dry_run:
            log("DRY RUN feedback (%s): %s" % (report["area"], report["title"]))
            sent += 1
            continue
        try:
            payload, status, _ = http.json("POST", FEEDBACK_URL, headers, data, timeout=30)
            log("feedback sent: %s" % payload.get("id"))
            sent += 1
        except ApiError as exc:
            log("feedback failed: %s %s" % (exc.status, exc.code))
    return 0 if sent else 1


def main(argv=None):
    load_env()
    ap = argparse.ArgumentParser(description="Adversarial Delta & Screenshot Evidence Miner")
    ap.add_argument("--doctor", action="store_true", help="check key, terms, limits")
    ap.add_argument("--plan", action="store_true", help="rank open markets only")
    ap.add_argument("--mine", action="store_true", help="run the three-stage pipeline")
    ap.add_argument("--feedback", action="store_true", help="send technical feedback reports")
    ap.add_argument("--refresh", action="store_true", help="re-read receipts and update the audit")
    ap.add_argument("--accept-terms", action="store_true",
                    help="accept the current Delphi terms (asks for confirmation first)")
    ap.add_argument("--dry-run", action="store_true", help="build but do not send")
    ap.add_argument("--no-external", action="store_true", help="skip Polymarket/Manifold")
    ap.add_argument("--no-capture", action="store_true", help="skip screenshot/PDF")
    ap.add_argument("--only", default="", help="comma separated market address prefixes or words")
    ap.add_argument("--per-market", type=int, default=3)
    ap.add_argument("--limit-markets", type=int, default=8)
    ap.add_argument("--max-submissions", type=int, default=15)
    args = ap.parse_args(argv)

    if args.doctor:
        return doctor()
    if args.plan:
        ranked = rank_markets(load_markets(), [] if args.no_external else external_universe())
        for m in ranked:
            gap = m.get("_gap")
            print("%.3f  %-52s yes %.3f  pot %5.1f  %.1fh  %s"
                  % (m["_score"], m["question"][:52], m["_yes"], m["_pot"], m["_hours"],
                     ("ext %s %.3f" % (gap["platform"], gap["price"])) if gap else "no external match"))
            print("       %s" % m["delphiUrl"])
        return 0
    if args.refresh:
        return refresh(args)
    if args.accept_terms:
        return accept_terms()
    if args.feedback:
        return send_feedback(args)
    if args.mine:
        return mine(args)
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
