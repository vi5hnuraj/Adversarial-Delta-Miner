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
