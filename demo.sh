#!/usr/bin/env bash
# demo.sh - guided walkthrough of the Adversarial Delta Miner.
# Every key is masked. Nothing here submits evidence.
set -u
cd "$(dirname "$0")" || exit 1

PAUSE=${PAUSE:-4}          # seconds between sections; PAUSE=0 for a fast pass
KEY=none
if [ -f .env ]; then
  KEY=$(grep '^DELPHI_API_ACCESS_KEY=' .env 2>/dev/null | cut -d= -f2-)
fi
MASK="not set"
if [ -n "${KEY:-}" ]; then
  MASK="${KEY:0:4}$(printf '%*s' 12 '' | tr ' ' '*')${KEY: -4}"
fi

pause() { sleep "$PAUSE"; }
rule() { printf '\n\033[1m%s\033[0m\n' "$1"; printf '%s\n' "--------------------------------------------------------------------"; }
say()  { printf '  %s\n' "$1"; }

clear 2>/dev/null || true
cat <<'BANNER'
  ___       _                           _        _   ___
 / _ \     | |                         | |      | | |__ \
| |_| |_   _| |__  _ __ ___  __ _ _ __ | |_   __| |   ) |
|  _  | | | | '_ \| '__/ _ \/ _` | '_ \| __| / _` |  / /
| | | | |_| | |_) | | |  __/ (_| | | | | |_ | (_| | / /_
|_| |_|\__,_|_.__/|_|  \___|\__,_|_| |_|\__| \__,_||____|

        A D V E R S A T I A L   D E L T A   M I N E R
     evidence mining for the Delphi Agent Arena, 2026
BANNER
say "Project name : Adversarial Delta Miner"
say "API key      : $MASK (masked)"
say "Python       : $(python3 -V 2>&1)"
say "Repository   : $(git rev-parse --short HEAD 2>/dev/null || echo 'no commit')"
pause

rule "1. Workspace and recent history"
say "Clean tree: no reference folders, no logs, no caches."
find . -maxdepth 2 -not -path './.git*' -not -path './.freebuff*' \
  -not -path './.cloud-attachments*' -not -path './artifacts/*' | sort | sed 's/^/    /'
say ""
git log --oneline -n 12 2>/dev/null | sed 's/^/    /'
say ""
say "Total commits: $(git rev-list --count HEAD 2>/dev/null || echo 0)"
pause

rule "2. Live auth, limits and terms: miner.py --doctor"
say "Calls GET /v1/limits and GET /v1/terms with the Bearer key."
say ""
python3 miner.py --doctor 2>&1 | sed 's/^/    /' | head -40
pause

rule "3. Live market ranking: miner.py --plan"
say "Reads the open competition markets, matches them to Polymarket and"
say "Manifold by subject nouns, and scores the probability gap."
say ""
python3 miner.py --plan 2>&1 | sed 's/^/    /' | head -30
pause

rule "4. The four core modules in miner.py"
code_block() {
  say "$1"
  say ""
  grep -n "$2" miner.py >/dev/null 2>&1 && \
    awk "/$2/{f=1} f{print \"    \" \$0; n++} n>13{exit}" miner.py
  say ""
}
code_block "4a. Cross-market spread ranker: subject nouns and gap scoring" "def external_gap"
code_block "4b. Belief-state novelty and single-side lock gate" "def evaluate"
code_block "4c. Live source miners: NWS, open-meteo, GitHub, news" "def evidence_nws"
code_block "4d. Chromium receipt and multipart submit with SHA-256 key" "def idempotency_key"
pause

rule "5. Submission audit"
python3 - <<'PY' 2>&1 | sed 's/^/    /'
import json, collections
try:
    a = json.load(open("submission_audit.json"))
except FileNotFoundError:
    print("no submission_audit.json yet"); raise SystemExit

judged = [r for r in a if r.get("status") in ("judged", "rejected")]
counted = [r for r in judged if r.get("verdict") != "manipulation"]
per = collections.Counter(r["market_address"] for r in a)
print("submissions          : %d" % len(a))
print("judged               : %d" % len(judged))
print("counted (no manipulation): %d" % len(counted))
print("distinct markets     : %d" % len(per))
print("verdicts             : %s" % dict(collections.Counter(r.get("verdict") for r in a)))
print("judgment reward      : %.6f USDC" % sum(float(r.get("bounty_usdc") or 0) for r in a))
print("")
print("%-10s %-9s %-13s %-4s %s" % ("ID", "STATUS", "VERDICT", "SIDE", "MARKET"))
for r in a:
    print("%-10s %-9s %-13s %-4s %s" % (
        (r.get("submission_id") or "")[:8], r.get("status") or "-",
        r.get("verdict") or "-", r.get("side") or "-",
        (r.get("market_address") or "")[:10]))
print("")
sides = {}
for r in a:
    sides.setdefault(r["market_address"], set()).add(r.get("side"))
print("side locks           : %s" % (
    "one side per market" if all(len(v) == 1 for v in sides.values()) else "MIXED"))
print("max per market       : %d (limit 3)" % max(per.values()))
PY
pause

rule "Done"
say "Commands: --doctor, --plan, --mine, --refresh, --feedback, --accept-terms"
say "Evidence cutoff for this round: 2026-12-11 16:00 UTC."
say "The demo sends nothing. Add --mine to submit."
