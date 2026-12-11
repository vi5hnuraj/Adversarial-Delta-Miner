# Demo script (3 to 4 minutes)

Narration for `./demo.sh`. Section times assume `PAUSE=4`.
Run with `PAUSE=0` for a fast check, or `PAUSE=6` for a slower video take.

## Before you record

1. Terminal, 100x32 or larger, dark background.
2. `chmod +x demo.sh` once.
3. Have `.env` filled. The script prints the key masked, never in full.
4. Record the terminal only. No browser needed.

## 0:00 - 0:20 Banner

> "This is the Adversarial Delta Miner, my entry for the Gensyn Delphi Agent
> Arena, Evidence Mining. It finds dated public facts on live Delphi markets,
> submits them as evidence, and keeps one receipt per submission."

The banner shows the project name, the masked key, the Python version and the
current commit.

## 0:20 - 0:45 Workspace and history

> "The tree is clean: one source file, one audit file, one receipt folder.
> No reference projects, no logs, no caches. The history shows the build in
> small steps, from the config skeleton to the submitter."

Point at `git log --oneline -n 12` and the total commit count.

## 0:45 - 1:15 Doctor

> "The doctor proves the key works before anything is spent. It calls
> GET /v1/limits and GET /v1/terms. The limits line shows submits left this
> hour, the per-market cap, the tier and the daily reward cap. Terms are
> accepted once per account."

Expect: `5 submits left this hour`, `3 per market`, `tier standard`.

## 1:15 - 1:55 Plan

> "The planner reads the open competition markets. For each one it looks for
> the same event on Polymarket and Manifold, and it accepts a match only when
> the two questions share at least two subject nouns. A shared verb like
> 'win' is not a match, because that produced junk pairs in testing. The
> score mixes the probability gap, the judgement pot left and the hours to
> the cutoff."

Expect: eight rows, each with a score, YES odds, pot, hours and either an
external price or "no external match".

## 1:55 - 2:50 Four core modules

4a. Spread ranker. `external_gap` shows the two-noun rule and the weak-match
guard.

4b. Gate. `evaluate` shows the date check, the figure check, the subject
overlap, the fact signature and the side lock.

4c. Live miners. `evidence_nws` shows the station lookup, the exact target
hour parsed from the question, and the comparison with the threshold.

4d. Submitter. `idempotency_key` hashes market, URL and fact, so a timeout
retry cannot use a second slot.

## 2:50 - 3:35 Audit

> "Every submission is in the audit with its id, status, verdict, side and
> market. Twelve judged, eleven counted, seven markets, one side per market,
> at most three per market. The one manipulation verdict is excluded by the
> rule that counts any verdict except manipulation."

Expected numbers from the last run:

```
submissions 12 | judged 12 | counted 11 | markets 7
verdicts: accepted 4, duplicate 2, no_information 3,
          irrelevant 1, unverifiable 1, manipulation 1
judgment reward: 0.000000 USDC
```

> "The reward is zero: the judge said the facts were already known or moved
> the forecast too little. The honest reason is that live forecasts are
> public and the forecaster reads them too."

## 3:35 - 3:50 Close

> "The miner qualifies for the prize minimum, keeps a full audit trail and
> never sends both sides of a market."

## Fallback if the API is slow

`--doctor` and `--plan` are network calls. If they hang, start the recording
after the first successful run, or record `--plan` first and cut it in.

## Checks before publishing the video

```bash
python3 -m py_compile miner.py
./demo.sh            # full pass
grep -c "DELPHI_API_ACCESS_KEY=" .env   # 1 line, value never printed
```
