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
