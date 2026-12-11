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
