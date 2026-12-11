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
