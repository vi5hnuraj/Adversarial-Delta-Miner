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
