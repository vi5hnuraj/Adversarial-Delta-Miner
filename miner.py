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
