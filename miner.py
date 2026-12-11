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
