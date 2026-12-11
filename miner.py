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

def evidence_github(market):
    q = market["question"]
    repo = None
    m = re.search(r"(github\.com/)?([\w.-]+/[\w.-]+)", q)
    if "huggingface/transformers" in q.lower():
        repo = "huggingface/transformers"
    elif m and "/" in m.group(2):
        repo = m.group(2)
    if not repo:
        return []
    http = Http()
    try:
        rows, _, _ = http.json("GET", "https://api.github.com/repos/%s/releases?per_page=8" % repo,
                               {"Accept": "application/vnd.github+json"}, timeout=25, retries=1)
    except Exception as exc:
        log("GitHub releases unavailable for %s: %s" % (repo, exc))
        return []
    required = re.search(r"(?:tagged\s+)?v?(\d+)\.(\d+)\.(\d+)\s+or\s+later", q, re.I)
    need = tuple(int(x) for x in required.groups()) if required else None
    excludes_pre = "not pre-release" in q.lower() or "not pre release" in q.lower()
    best = None
    for rel in rows if isinstance(rows, list) else []:
        if rel.get("draft"):
            continue
        if excludes_pre and rel.get("prerelease"):
            continue
        tag = rel.get("tag_name") or ""
        vm = re.match(r"v?(\d+)\.(\d+)\.(\d+)", tag)
        if not vm:
            continue
        ver = tuple(int(x) for x in vm.groups())
        published = parse_ts(rel.get("published_at"))
        if not published:
            continue
        if best is None or ver > best[0]:
            best = (ver, tag, published, bool(rel.get("prerelease")))
    if not best:
        return []
    ver, tag, published, pre = best
    side = "YES" if (need and ver >= need) else "NO"
    quote = ("GitHub Releases API for %s, read %s: highest non-draft%s release is tag_name \"%s\", "
             "prerelease=%s, published_at %s."
             % (repo, iso(utcnow()), " non-prerelease" if excludes_pre else "", tag,
                str(pre).lower(), iso(published)))
    return [{
        "kind": "github_release",
        "url": "https://github.com/%s/releases" % repo,
        "source": "GitHub Releases API for %s" % repo,
        "published": iso(published),
        "quote": quote,
        "side": side,
        "claim": ("Highest %s release tag is %s at %s%s." %
                  (repo, tag, iso(published),
                   ", below the v%d.%d.%d the question requires" % need if need and ver < need else "")),
        "rank": 0,
    }]


DATE_RE = re.compile(
    r"\b(20\d{2}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?"
    r"|\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+20\d{2}"
    r"|(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},\s+20\d{2})\b")


def evidence_rss(market, max_items=2):
    """Keyless dated search: Google News RSS for the market's subject terms.

    Used when the market's own dataSources are JavaScript-only (sports leagues, racing).
    """
    q = market["question"]
    terms = [w for w in tokens(q) if not w.isdigit()][:8]
    if len(terms) < 3:
        return []
    url = ("https://news.google.com/rss/search?q=" + urllib.parse.quote(" ".join(terms)) +
           "&hl=en-US&gl=US&ceid=US:en")
    try:
        status, body, _ = Http().request("GET", url, timeout=25, retries=1)
    except Exception as exc:
        log("RSS unavailable: %s" % exc)
        return []
    raw = body.decode("utf-8", "replace")
    cutoff = market.get("_cutoff")
    items = []
    for block in re.findall(r"<item>(.*?)</item>", raw, re.S)[:15]:
        title = re.search(r"<title>(.*?)</title>", block, re.S)
        link = re.search(r"<link>(.*?)</link>", block, re.S)
        pub = re.search(r"<pubDate>(.*?)</pubDate>", block, re.S)
        if not (title and link and pub):
            continue
        published = parse_ts(pub.group(1))
        if not published or (cutoff and published > cutoff):
            continue
        if cutoff and (cutoff - published).days > 45:
            continue  # stale: not evidence about this week's event
        headline = htmlmod.unescape(re.sub(r"<.*?>", "", title.group(1))).strip()
        link_url = htmlmod.unescape(link.group(1)).strip()
        if not headline or not link_url:
            continue
        items.append((published, headline, link_url))
    items.sort(key=lambda r: r[0], reverse=True)
    out = []
    seen = set()
    for published, headline, link_url in items:
        key = re.sub(r"[^a-z0-9]", "", headline.lower())[:40]
        if key in seen:
            continue
        seen.add(key)
        overlap = len(set(tokens(q)) & set(tokens(headline)))
        if overlap < 3:
            continue  # a two-word match pulls in unrelated stories
        detail = ""
        page = fetch_page(link_url, timeout=18)
        if page.get("text"):
            for line in re.split(r"(?<=[.!?])\s+", page["text"]):
                if 60 <= len(line) <= 400 and re.search(r"\d", line) and \
                        len(set(tokens(q)) & set(tokens(line))) >= 2:
                    detail = re.sub(r"\s+", " ", line).strip()
                    break
        quote = ("%s (published %s)." % (headline, iso(published)))
        if detail:
            quote += " Reported detail: \"%s\"" % detail
        out.append({
            "kind": "news_item",
            "url": link_url,
            "source": "news report: %s" % headline[:110],
            "published": iso(published),
            "quote": quote,
            "side": "YES",
            "claim": headline,
            "rank": overlap,
        })
        if len(out) >= max_items:
            break
    return out


SEASON_SUMMARY = re.compile(r"season (?:started|began|will end|ends)|world cup (?:season|calendar) (?:started|began)", re.I)
