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

def evidence_nws(market):
    q = market["question"]
    station = next((k for k in NWS_STATIONS if k.replace(" ", "")[:4] in q.upper().replace(" ", "")),
                   None)
    if not station:
        return []
    lat, lon = NWS_STATIONS[station]
    http = Http()
    headers = {"Accept": "application/geo+json"}
    try:
        points, _, _ = http.json("GET", "https://api.weather.gov/points/%.4f,%.4f" % (lat, lon),
                                 headers, timeout=25, retries=1)
        hourly_url = points["properties"]["forecastHourly"]
        data, _, _ = http.json("GET", hourly_url, headers, timeout=25, retries=1)
    except Exception as exc:
        log("NWS unavailable for %s: %s" % (station, exc))
        return []
    target = question_target_time(q)
    threshold, unit, direction = question_temperature(q)
    if not target or threshold is None:
        return []
    out = []
    periods = []
    for period in data.get("properties", {}).get("periods", []):
        start = parse_ts(period.get("startTime"))
        if not start or abs((start - target).total_seconds()) > 6 * 3600:
            continue
        periods.append((abs((start - target).total_seconds()), period, start))
    periods.sort(key=lambda row: row[0])
    for _, period, start in periods[:1]:
        temp = period.get("temperature")
        if temp is None:
            continue
        temp_f = int(round(temp)) if period.get("temperatureUnit") == "F" else int(round(temp * 9 / 5 + 32))
        quote = ("NWS hourly forecast for %s at %s: temperature %s°%s, short forecast \"%s\", "
                 "forecast issued for that hour and read on %s."
                 % (station, iso(start), temp, period.get("temperatureUnit", "F"),
                    (period.get("shortForecast") or "").strip(), iso(utcnow())))
        hit = temp_f >= threshold if direction == "GE" else temp_f <= threshold
        out.append({
            "kind": "nws_hourly",
            "url": hourly_url,
            "source": "US National Weather Service api.weather.gov hourly forecast",
            "published": iso(utcnow()),
            "valid_at": iso(start),
            "quote": quote,
            "side": "YES" if hit else "NO",
            "claim": "NWS hourly forecast for %s at %s is %d°F (threshold %d°F, direction %s)."
                     % (station, iso(start), temp_f, threshold, direction),
            "rank": abs(temp_f - threshold),
        })
    return out[:2]


def evidence_openmeteo(market):
    """Non-US stations (RJTT and others): open-meteo hourly forecast is global and keyless."""
    q = market["question"]
    station = next((k for k in NWS_STATIONS if k.replace(" ", "")[:4] in q.upper().replace(" ", "")), None)
    if not station:
        return []
    lat, lon = NWS_STATIONS[station]
    target = question_target_time(q)
    threshold, unit, direction = question_temperature(q)
    if not target or threshold is None:
        return []
    url = ("https://api.open-meteo.com/v1/forecast?latitude=%.4f&longitude=%.4f"
           "&hourly=temperature_2m&forecast_days=16&timezone=UTC" % (lat, lon))
    try:
        data, _, _ = Http().json("GET", url, timeout=25, retries=1)
    except Exception as exc:
        log("open-meteo unavailable for %s: %s" % (station, exc))
        return []
    times = (data.get("hourly") or {}).get("time") or []
    temps = (data.get("hourly") or {}).get("temperature_2m") or []
    best = None
    for ts, temp in zip(times, temps):
        start = parse_ts(ts)
        if not start or temp is None:
            continue
        delta = abs((start - target).total_seconds())
        if delta <= 6 * 3600 and (best is None or delta < best[0]):
            best = (delta, start, float(temp))
    if not best:
        return []
    _, start, temp_c = best
    temp_f = round(temp_c * 9 / 5 + 32)
    hit = temp_f >= threshold if direction == "GE" else temp_f <= threshold
    return [{
        "kind": "openmeteo_hourly",
        "url": url,
        "source": "open-meteo.com hourly forecast (ECMWF/ICON blend) for %s" % station,
        "published": iso(utcnow()),
        "valid_at": iso(start),
        "quote": ("open-meteo hourly forecast for %s at %s: temperature_2m = %.1f°C (%.0f°F); "
                  "forecast read on %s." % (station, iso(start), temp_c, temp_f, iso(utcnow()))),
        "side": "YES" if hit else "NO",
        "claim": "Forecast for %s at %s is %.1f°C (%.0f°F) against a %d°F threshold (%s)."
                 % (station, iso(start), temp_c, temp_f, threshold, direction),
        "rank": abs(temp_f - threshold),
    }]
