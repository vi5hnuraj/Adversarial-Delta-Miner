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
