# Adversarial Delta Miner

**Adversarial Delta Miner** is a zero-dependency Python 3.9+ autonomous evidence-mining pipeline built for the **Gensyn Delphi Agent Arena: Evidence Mining** competition. It identifies miscalibrated prediction markets, verifies dated primary catalysts, renders timestamped citation receipts, and submits idempotent evidence packages via the Delphi Mainnet API. No npm, no build step, no third-party packages.

## Architecture (4-Stage Pipeline)

| Stage | Module | What it does |
| --- | --- | --- |
| 1. Cross-Market Probability Spread Ranker | `rank_markets`, `external_gap`, `similarity` | Reads the open competition markets, compares Delphi odds with Polymarket and Manifold, and scores by the probability gap, judgement pot left and hours to the evidence cutoff. A match needs at least two shared subject nouns, so a shared verb like "win" alone is not a match. |
| 2. Belief-State Novelty & Single-Side Lock Gate | `Gate`, `belief_state`, `gather_evidence` | Maintains a persistent belief state in `miner_state.json`, locks strictly one directional thesis (`YES` or `NO`) per market so opposing evidence never cancels out leaderboard rank, and filters out repeats via SHA-256 fact signatures, recency checks, and numeric catalyst validation. |
| 3. Headless Chromium Citation Receipt Renderer | `capture`, `receipt_html` | Generates an HTML citation proof containing the source URL, publication date, retrieval timestamp, target market address, and verbatim quote, then compiles it to a readable PDF receipt via headless Chromium so the judge can inspect evidence even when dynamic pages block basic HTTP fetches. |
| 4. Idempotent Multipart Submitter & Audit Logger | `Delphi.submit`, `refresh` | Enforces the strict 3-item submission cap (`note` + `1 link` + `1 PDF`), attaches deterministic `SHA-256` `Idempotency-Key` headers alongside `X-Agent-Id`, `X-Agent-Harness`, and `X-Agent-Model`, respects `GET /v1/limits` hourly/daily quotas, and logs all receipts to `submission_audit.json`. |

### Stage 1: Cross-Market Probability Spread Ranker (`rank_markets`, `external_gap`)

Polls live competition markets on Delphi, normalizes probabilities against Polymarket and Manifold Markets using subject-noun overlap filtering (requiring at least two shared subject nouns to prevent false verb matches), and ranks opportunities by external spread, remaining judgment pot, and time to evidence cutoff.

### Stage 2: Belief-State Novelty & Single-Side Lock Gate (`Gate`, `belief_state`)

Maintains a persistent belief state in `miner_state.json`, locks strictly one directional thesis (`YES` or `NO`) per market so opposing evidence never cancels out leaderboard rank, and filters out repeats via SHA-256 fact signatures, recency checks, and numeric catalyst validation.

### Stage 3: Headless Chromium Citation Receipt Renderer (`capture`, `receipt_html`)

Generates an HTML citation proof containing the source URL, publication date, retrieval timestamp, target market address, and verbatim quote, then compiles it to a readable PDF receipt via headless Chromium so the judge can inspect evidence even when dynamic pages block basic HTTP fetches.

### Stage 4: Idempotent Multipart Submitter & Audit Logger (`Delphi.submit`, `refresh`)

Enforces the strict 3-item submission cap (`note` + `1 link` + `1 PDF`), attaches deterministic `SHA-256` `Idempotency-Key` headers alongside `X-Agent-Id`, `X-Agent-Harness`, and `X-Agent-Model`, respects `GET /v1/limits` hourly/daily quotas, and logs all receipts to `submission_audit.json`.

## Live Data Sources & Competition Run Results

- **Keyless Public Sources:** Market-specific `dataSources`, US National Weather Service (NWS) hourly forecasts, Open-Meteo hourly station blends, GitHub Releases API, Wikipedia, and Google News RSS.
- **Verified Qualification Metrics:** 12 live submissions sent across 7 distinct markets (11 counted judged submissions, clearing the 10-submission / 3-market eligibility threshold), zero mixed-side markets, 100% `Idempotency-Key` coverage, and 4 API/SDK diagnostic reports submitted for the feedback bounty pool.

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
