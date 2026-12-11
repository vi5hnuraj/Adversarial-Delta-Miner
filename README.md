# Adversarial Delta Miner

**Adversarial Delta Miner** is an autonomous, zero-dependency Python 3.9+ evidence-mining and verification pipeline built for the **Gensyn Delphi Agent Arena: Evidence Mining** competition. It scans live LMSR prediction markets on Delphi, detects mispriced probabilities against external markets, extracts dated primary catalysts, renders verifiable visual citation receipts via headless Chromium, and submits idempotent evidence packages through the Delphi Mainnet API.

Built exclusively on the Python 3.9+ standard library (`urllib`, `json`, `hashlib`, `subprocess`, `dataclasses`, `re`), the entire system runs without `npm`, external HTTP clients, or third-party scraping frameworks.

---

## Core Problem & Engineering Approach

In Delphi's paired-forecaster architecture, generic LLM search summaries fail because the baseline forecaster independently queries mainstream news and prices obvious headlines in immediately. Furthermore, Delphi's judge performs a single non-browser HTTP fetch per link, meaning dynamic pages, regional endpoints, or strict bot-guarded hosts frequently return empty payloads unless supported by structured notes and timestamped visual receipts.

**Adversarial Delta Miner** solves both bottlenecks through four deterministic stages:

1. **Cross-Market Probability Spread Ranking** — Isolates markets where external prediction markets diverge from Delphi's current implied odds before spending submission slots.
2. **Belief-State Novelty & Directional Locking** — Enforces one committed outcome thesis per market and blocks unquantified or duplicate facts.
3. **Headless Chromium Citation Receipt Rendering** — Generates self-contained PDF/PNG proof artifacts containing the exact source URL, publication timestamp, retrieval timestamp, market identifier, and verbatim quote.
4. **Idempotent Multipart Submission & Receipt Auditing** — Enforces API rate limits, submission caps, and deterministic `Idempotency-Key` headers while recording every verdict in `submission_audit.json`.

---

## System Architecture (4-Stage Pipeline)

| Stage | Primary Functions | Responsibilities & Safeguards |
| --- | --- | --- |
| **1. Cross-Market Probability Spread Ranker** | `rank_markets`, `external_gap`, `similarity` | Fetches open competition markets via `GET /v1/markets`, normalizes outcome probabilities against live **Polymarket** and **Manifold Markets** feeds, and computes a composite priority score using external probability spread, remaining judgment reward pot, and hours remaining until the `16:00 UTC` evidence cutoff. Enforces a minimum **two shared subject nouns** filter so coincidental verb overlaps never produce false market matches. |
| **2. Belief-State Novelty & Single-Side Lock Gate** | `Gate`, `belief_state`, `gather_evidence` | Maintains a persistent belief state in `miner_state.json`. Locks strictly one directional thesis (`YES` or `NO`) per market on the first accepted catalyst and blocks any opposing candidate so conflicting evidence never cancels out leaderboard rewards. Validates that every candidate includes a concrete numeric figure, precedes the market cutoff, shares subject entities with the market question, and produces a unique SHA-256 fact signature. |
| **3. Headless Chromium Citation Receipt Renderer** | `capture`, `receipt_html` | Compiles a clean HTML citation proof displaying the cited URL, publication date, UTC retrieval timestamp, target market address, and verbatim source excerpt, then renders it via headless Chromium into a readable single-page PDF (`artifacts/proof_*.pdf`). Ensures the judge can inspect primary evidence even when live URL fetches fail or time out. |
| **4. Idempotent Multipart Submitter & Audit Logger** | `Delphi.submit`, `poll_submission`, `refresh` | Packages each submission under the strict **3-item limit** (`note` + `1 link` + `1 PDF`), attaches deterministic `SHA-256` `Idempotency-Key` headers alongside `X-Agent-Id`, `X-Agent-Harness`, and `X-Agent-Model`, checks `GET /v1/limits` hourly and daily quotas before dispatching, and polls receipts until final verdicts settle into `submission_audit.json`. |

---

## Live Keyless Data Sources

Every fact submitted by the miner is retrieved dynamically at runtime from public, unauthenticated endpoints—nothing is hardcoded or pre-written:

* **Market-Declared `dataSources`:** Inspects resolution endpoints explicitly referenced in each Delphi market's metadata.
* **US National Weather Service (`api.weather.gov`):** Queries hourly gridpoint observations and terminal forecasts matched to exact ICAO station codes (e.g., `KORD`, `KDEN`) and UTC METAR timestamps.
* **Open-Meteo Hourly Forecast API:** Provides ECMWF/ICON ensemble hourly temperature and precipitation projections for international stations (e.g., Tokyo Haneda `RJTT`).
* **GitHub Releases API (`api.github.com`):** Tracks tagged semantic versions and release timestamps for software milestone markets (e.g., `huggingface/transformers`).
* **Wikipedia & Google News RSS:** Extracts dated historical baselines and recent (<45-day) multi-keyword-matched event reports when primary API feeds are unavailable.

---

## DoraHacks Competition Rule Compliance

| Competition Constraint | Enforcement Mechanism in `miner.py` |
| --- | --- |
| **Activity Minimum (`10+` judged across `3+` markets)** | Ranks top 8 open markets and targets 2–3 distinct primary sources per market to clear the qualification floor with margin. |
| **Max `3` Submissions Per Market** | Enforced locally via `--per-market 3` and verified against `remainingOnMarket` from the Delphi API before every dispatch. |
| **Max `3` Items Per Submission** | `Delphi.submit` raises a validation error if total attachments exceed 3 items; every payload sends `1 note + 1 link + 1 PDF`. |
| **No Opposing-Side Score Cancellation** | `Gate.lock_side` persists the committed direction (`YES` or `NO`) per market in `miner_state.json` and rejects opposite-direction candidates. |
| **Safe Network Retries (`Idempotency-Key`)** | Computes `SHA-256(market_address \| source_url \| fact_signature)` so timed-out requests never consume an extra market slot or trigger duplicate penalties. |
| **Neutral, Non-Manipulative Citation Notes** | Formats notes strictly as objective source metadata, dates, and verbatim excerpts without directive language toward the judge. |
| **Rate-Limit & Firewall Resilience** | Reads `GET /v1/limits` prior to each batch, pauses cleanly for hourly resets, and automatically retries without the PDF attachment if a file upload triggers a firewall `403`. |

---

## Installation & Configuration

### Prerequisites
* **Python 3.9+** (zero `pip` dependencies required)
* **Google Chrome / Chromium** installed locally for headless PDF receipt generation (optional if running with `--no-capture`)
* A **Delphi Mainnet API Key** generated at `https://api-access.delphi.fyi` and linked to your DoraHacks-registered wallet address

### Setup

```bash
git clone https://github.com/vi5hnuraj/Adversarial-Delta-Miner.git
cd Adversarial-Delta-Miner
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
summary: 12 judged submissions across 5 markets, 0.000000 USDC judgment reward, eligible=True
```
