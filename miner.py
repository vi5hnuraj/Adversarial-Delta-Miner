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

def mine(args):
    state = read_json(STATE_PATH, {})
    audit = read_json(AUDIT_PATH, [])
    if not audit:
        audit = []
    gate = Gate(state, audit)
    client = None if args.dry_run else Delphi()
    if client and not client.key and not args.dry_run:
        log("DELPHI_API_ACCESS_KEY is empty. Set it in .env first (see .env.example).")
        return 2

    hourly_left = None
    if not args.dry_run:
        try:
            lim = client.limits()
        except ApiError as exc:
            log("GET /limits failed (%s %s): cannot plan a batch" % (exc.status, exc.code))
            return 1
        standing = lim.get("standing") or {}
        hourly_left = int(lim.get("submitsLeftThisHour") or 0)
        log("limits: %d submits left this hour (reset %s) | %s per market | tier %s | daily cap %s"
            % (hourly_left, lim.get("hourEndsAt"), lim.get("submissionsPerMarket"),
               standing.get("tier"), lim.get("dailyCapLeft")))
        if standing.get("tier") == "restricted":
            log("restricted tier reasons: %s" % standing.get("restrictedReasons"))
        if hourly_left <= 0:
            log("no submit left this hour; run again after %s" % lim.get("hourEndsAt"))
            return 0
        if str(lim.get("dailyCapLeft") or "").strip() in ("0", "0.0", "0.000000"):
            log("daily reward cap is used up; run again after %s" % lim.get("dailyCapResetAt"))
            return 0

    log("loading markets")
    markets = load_markets()
    universe = [] if args.no_external else external_universe()
    ranked = rank_markets(markets, universe)
    open_rows = [m for m in ranked]
    if args.only:
        wanted = [p.strip().lower() for p in args.only.split(",") if p.strip()]
        open_rows = [m for m in open_rows
                     if any(m["address"].lower().startswith(p) or p in m["question"].lower()
                            for p in wanted)]
        log("filtered to %d market(s) by --only" % len(open_rows))
    log("%d open competition markets, %d external reference markets"
        % (len(open_rows), len(universe)))
    if not open_rows:
        log("no open market right now. Nothing to mine before the cutoff.")
        return 0

    submitted = 0
    per_market = {}
    for market in open_rows:
        if args.limit_markets and len([1 for v in per_market.values() if v]) >= args.limit_markets:
            break
        addr = market["address"]
        left = args.per_market - per_market.get(addr, 0)
        if left <= 0:
            continue
        gap = market.get("_gap")
        log("market %.2f | %.0fh to cutoff | pot %.1f USDC | yes %.3f%s | %s"
            % (market["_score"], market["_hours"], market["_pot"], market["_yes"],
               (" | ext %s %.3f (gap %+.2f)" % (gap["platform"], gap["price"], market["_spread"])) if gap else "",
               market["question"][:95]))

        if not args.dry_run:
            try:
                entry = client.entry_state(addr)
            except ApiError as exc:
                if exc.status == 404:
                    log("  entry-state 404: no evidence access for this account, stopping")
                    break
                log("  entry-state failed (%s), skipping market" % exc.status)
                continue
            if not entry.get("canSubmit"):
                log("  cannot submit: %s" % entry.get("reason"))
                continue
            left = min(left, int(entry.get("remainingOnMarket") or left))
            if left <= 0:
                log("  no per-market slot left")
                continue

        candidates = gather_evidence(market)
        if not candidates:
            log("  no dated candidate fact found")
            continue
        belief = belief_state(market, candidates)
        log("  %d candidate fact(s), belief direction=%s" % (len(candidates), belief["direction"]))

        families = {}
        for ev in candidates:
            if submitted >= args.max_submissions:
                break
            family = "weather" if ev["kind"] in ("nws_hourly", "openmeteo_hourly") else ev["kind"]
            if families.get(family, 0) >= 2:
                continue  # at most two items of one kind per market
            if per_market.get(addr, 0) >= min(left, args.per_market):
                break
            ok, sig, why = gate.evaluate(market, ev)
            if not ok:
                log("  gate blocked (%s): %s" % (why, ev["quote"][:80]))
                continue

            note = draft_note(ev, market)
            files = [] if args.no_capture else capture(ev, market)
            key = idempotency_key(market, ev["url"], sig)
            record = {
                "ts": iso(utcnow()), "market_address": addr, "market_question": market["question"],
                "side": ev.get("side"), "source": ev.get("source"), "url": ev["url"],
                "published": ev.get("published"), "quote": ev["quote"], "note": note,
                "idempotency_key": key, "files": files, "belief_state": belief,
                "market_score": round(market["_score"], 4),
                "external_gap": market.get("_gap"),
            }

            if args.dry_run:
                record.update({"status": "dry_run", "submission_id": None})
                log("  DRY RUN would submit: %s | %s" % (ev.get("side"), ev["quote"][:110]))
                gate.lock_side(market, ev.get("side"))
                gate.mark_used(sig)
                families[family] = families.get(family, 0) + 1
                audit_record(record)
                submitted += 1
                per_market[addr] = per_market.get(addr, 0) + 1
                continue

            if hourly_left is not None and hourly_left <= 0:
                wait_s = 0
                try:
                    lim = client.limits()
                    ends = parse_ts(lim.get("hourEndsAt"))
                    hourly_left = int(lim.get("submitsLeftThisHour") or 0)
                    if ends and hourly_left <= 0:
                        wait_s = max(0, int((ends - utcnow()).total_seconds())) + 5
                except ApiError:
                    pass
                if hourly_left <= 0 and wait_s and (utcnow().timestamp() + wait_s) < market["_cutoff"].timestamp():
                    log("  hourly limit reached; waiting %ds for the reset" % wait_s)
                    time.sleep(wait_s)
                    hourly_left = None
                elif hourly_left <= 0:
                    log("  hourly limit reached and the cutoff is too close; stopping")
                    break

            try:
                resp, status, hdrs = client.submit(addr, note, [ev["url"]], files, key)
            except ApiError as exc:
                if exc.status == 403 and files:
                    # Documented behaviour: a firewall can refuse an upload whose file text looks
                    # like SQL. The key is fine; send the same facts without the file.
                    log("  upload refused (403); retrying without the attached file")
                    try:
                        resp, status, hdrs = client.submit(addr, note, [ev["url"]], [], key + "-nofile")
                        files = []
                    except ApiError as exc2:
                        log("  retry failed: %s %s" % (exc2.status, exc2.code))
                        continue
                else:
                    log("  submit failed: %s %s" % (exc.status, exc.code))
                    if exc.status == 429:
                        time.sleep(30)
                    continue
            sid = resp.get("id")
            record.update({"submission_id": sid, "status": resp.get("status"),
                           "message": resp.get("message"), "code": resp.get("code")})
            log("  submitted %s -> %s" % (sid, resp.get("status")))
            if hourly_left is not None:
                hourly_left -= 1
            gate.lock_side(market, ev.get("side"))
            gate.mark_used(sig)
            families[family] = families.get(family, 0) + 1
            write_json(STATE_PATH, gate.state)
            submitted += 1
            per_market[addr] = per_market.get(addr, 0) + 1

            if sid and resp.get("status") in ("queued", "judging"):
                try:
                    final = poll_submission(client, sid)
                except ApiError as exc:
                    final = {"status": "unknown", "error": str(exc)}
                lines = final.get("markets") or []
                line = lines[0] if lines else {}
                record.update({
                    "status": final.get("status"),
                    "verdict": line.get("verdict"),
                    "reason": line.get("reason"),
                    "bounty_usdc": usdc(line.get("bounty")),
                    "bounty_state": (line.get("bounty") or {}).get("state")
                    if isinstance(line.get("bounty"), dict) else None,
                    "settlement_up_to": usdc(line.get("settlementUpTo")),
                    "zero_pay_reason": line.get("zeroPayReason"),
                })
                log("  judged: %s %s bounty=%.4f USDC (%s)"
                    % (record["status"], record["verdict"], record["bounty_usdc"],
                       (record["reason"] or "")[:90]))
            audit_record(record)
            time.sleep(2)

        if submitted >= args.max_submissions:
            break

    summary = judged_summary(read_json(AUDIT_PATH, []))
    log("summary: %d judged submissions across %d markets, %.4f USDC judgment reward, eligible=%s"
        % (summary["judged"], summary["markets"], summary["earned_usdc"], summary["eligible"]))
    return 0


# --------------------------------------------------------------------------- doctor + feedback

def accept_terms():
    client = Delphi()
    if not client.key:
        log("DELPHI_API_ACCESS_KEY is empty")
        return 2
    terms = client.terms()
    if terms.get("acceptedAt"):
        log("terms already accepted at %s (version %s)" % (terms.get("acceptedAt"), terms.get("version")))
        return 0
    print("Terms version: %s\nRead them here: %s" % (terms.get("version"), terms.get("url")))
    try:
        answer = input("Type yes to accept the terms for this account: ").strip().lower()
    except EOFError:
        answer = ""
    if answer != "yes":
        log("not accepted")
        return 1
    client.accept_terms(terms.get("version"))
    log("terms accepted")
    return 0
