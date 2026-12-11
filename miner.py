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
