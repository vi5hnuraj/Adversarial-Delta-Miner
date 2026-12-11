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
