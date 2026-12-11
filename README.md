# Adversarial Delta Miner

An evidence miner for the Gensyn Delphi Agent Arena: Evidence Mining competition.
It finds dated public facts on live Delphi markets, submits them as evidence, and keeps
one receipt per submission.

Python 3.9+, standard library only. No npm, no build step, no third-party packages.

## How it works

| Stage | Module | What it does |
| --- | --- | --- |
| 1. Cross-market probability spread ranker | `rank_markets`, `external_gap`, `similarity` | Reads the open competition markets, compares Delphi odds with Polymarket and Manifold, and ranks by external gap, judgement pot left and hours to the evidence cutoff. A pair needs two shared subject nouns, so a shared verb alone is not a match. |
| 2. Belief-state novelty and recency gate | `Gate`, `belief_state`, `gather_evidence` | Builds a belief state per market, locks one side, and accepts a fact only if it is dated before the cutoff, carries a figure, shares a subject with the question and is not a repeat. |
| 3. Headless Chromium citation receipt renderer | `capture`, `receipt_html` | Writes a receipt page with the URL, publication date, retrieval time, market and quoted text, then prints it to PDF and PNG with headless Chrome. |
| 4. Idempotent submitter | `Delphi.submit`, `poll_submission`, `refresh` | Sends `POST /submissions` with a deterministic `Idempotency-Key`, reads the receipt and records the verdict. |

### Where the facts come from

Each market's own `dataSources`, the US National Weather Service hourly forecast API,
open-meteo for stations outside the US, the GitHub Releases API, Wikipedia, and Google
News RSS. Every fact is fetched at run time. Nothing is pre-written.

### Direction lock

`miner_state.json` keeps one side per market. A candidate that points the other way is
blocked, because evidence for both sides of one market cancels out in the ranking.

## Setup

```bash
cp .env.example .env
# put a Mainnet key from https://api-access.delphi.fyi into DELPHI_API_ACCESS_KEY
python3 miner.py --doctor
```

`--doctor` calls `GET /v1/limits` and `GET /v1/terms`.

## Run

```bash
python3 miner.py --plan              # rank markets, send nothing
python3 miner.py --mine --dry-run    # build every submission, send nothing
python3 miner.py --mine              # real submissions
python3 miner.py --refresh           # re-read receipts, update the audit
python3 miner.py --feedback          # send technical feedback reports
```

Options: `--per-market` (default 3), `--limit-markets` (default 8),
`--max-submissions` (default 15), `--only <prefix,...>`, `--no-external`,
`--no-capture`, `--accept-terms`.

`--mine` reads `GET /v1/limits` before a batch, waits for the hourly reset when the
submit budget is spent, and stops when the daily reward cap is used up.

A submission holds at most 3 items. The miner sends the note, one link and one PDF.
If the server refuses an upload with 403, it resends the same facts without the file,
because the documented cause is a firewall check on the file text.

## Files it writes

- `submission_audit.json` - one record per submission: market, side, URL, quote, note,
  idempotency key, submission id, verdict, reason, bounty.
- `miner_state.json` - side locks and used fact signatures, so a restart does not
  resubmit the same fact.
- `artifacts/` - the receipt PDF and PNG for each submission.

## Qualification

The prize minimum is 10 judged submissions across 3 or more markets, not counting a
`manipulation` verdict. After a run or a refresh the miner prints:

```
summary: 12 judged submissions across 6 markets, 0.0312 USDC judgment reward, eligible=True
```
