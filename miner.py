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

def refresh(args):
    """Re-read every submission receipt and update the audit (verdicts land later)."""
    client = Delphi()
    if not client.key:
        log("DELPHI_API_ACCESS_KEY is empty")
        return 2
    audit = read_json(AUDIT_PATH, [])
    by_id = {r.get("submission_id"): r for r in audit if r.get("submission_id")}
    # Pick up submissions the local audit does not know about (for example after a crash).
    try:
        listing = client.call("GET", "/submissions?limit=100")
    except ApiError:
        listing = {}
    rows = (listing.get("items") or listing.get("submissions") or listing.get("data") or []) \
        if isinstance(listing, dict) else []
    for row in rows:
        sid = row.get("id")
        if not sid or sid in by_id:
            continue
        try:
            data = client.submission(sid)
        except ApiError:
            continue
        line = (data.get("markets") or [{}])[0]
        record = {
            "ts": data.get("createdAt"), "market_address": line.get("marketAddress"),
            "market_question": "", "side": None, "source": "recovered from GET /submissions",
            "url": (data.get("links") or [""])[0], "published": None, "quote": "",
            "note": data.get("note", ""), "idempotency_key": "recovered", "files": [],
            "submission_id": sid, "recovered": True,
            "status": data.get("status"), "verdict": line.get("verdict"),
            "reason": line.get("reason"), "bounty_usdc": usdc(line.get("bounty")),
            "settlement_up_to": usdc(line.get("settlementUpTo")),
            "zero_pay_reason": line.get("zeroPayReason"),
        }
        audit.append(record)
        log("recovered unrecorded submission %s (%s)" % (sid[:8], record["status"]))
    changed = 0
    for record in audit:
        sid = record.get("submission_id")
        if not sid:
            continue
        try:
            data = client.submission(sid)
        except ApiError as exc:
            log("receipt %s failed: %s" % (sid[:8], exc.status))
            continue
        line = (data.get("markets") or [{}])[0]
        new = {
            "status": data.get("status"),
            "verdict": line.get("verdict"),
            "reason": line.get("reason"),
            "bounty_usdc": usdc(line.get("bounty")),
            "bounty_state": (line.get("bounty") or {}).get("state")
            if isinstance(line.get("bounty"), dict) else None,
            "settlement_up_to": usdc(line.get("settlementUpTo")),
            "zero_pay_reason": line.get("zeroPayReason"),
        }
        if any(record.get(k) != v for k, v in new.items()):
            record.update(new)
            changed += 1
        log("  %s %-9s %-12s %.4f USDC %s" % (sid[:8], new["status"], new["verdict"],
                                              new["bounty_usdc"], new["zero_pay_reason"] or ""))
    write_json(AUDIT_PATH, audit)
    summary = judged_summary(audit)
    log("updated %d receipt(s); %d judged across %d markets, %.4f USDC, eligible=%s"
        % (changed, summary["judged"], summary["markets"], summary["earned_usdc"], summary["eligible"]))
    return 0


def send_feedback(args):
    wallet = os.environ.get("DELPHI_WALLET", "").strip()
    key = os.environ.get("DELPHI_API_ACCESS_KEY", "").strip()
    if not key or not re.fullmatch(r"0x[0-9a-fA-F]{40}", wallet or ""):
        log("feedback needs DELPHI_API_ACCESS_KEY and DELPHI_WALLET (0x + 40 hex)")
        return 2
    http = Http()
    sent = 0
    for report in FEEDBACK_REPORTS[:3]:
        body = {"wallet": wallet, "area": report["area"], "title": report["title"],
                "text": report["text"], "topic": "agent-competition-evidence-mining"}
        data = json.dumps(body).encode()
        headers = {"x-api-key": key, "Content-Type": "application/json",
                   "X-Agent-Id": os.environ.get("DELPHI_AGENT_ID", "adversarial-delta-miner")}
        if args.dry_run:
            log("DRY RUN feedback (%s): %s" % (report["area"], report["title"]))
            sent += 1
            continue
        try:
            payload, status, _ = http.json("POST", FEEDBACK_URL, headers, data, timeout=30)
            log("feedback sent: %s" % payload.get("id"))
            sent += 1
        except ApiError as exc:
            log("feedback failed: %s %s" % (exc.status, exc.code))
    return 0 if sent else 1
