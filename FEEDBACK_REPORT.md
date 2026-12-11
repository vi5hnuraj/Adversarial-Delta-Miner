# Feedback Report: Adversarial Delta Miner

Agent: `Adversarial Delta Miner`  
Wallet: `0xa212d138ad2129bf53c7b365dfeceb3ee45eb24e`  
Competition: Gensyn Delphi Agent Arena - Evidence Mining  
Repository: https://github.com/vi5hnuraj/Adversarial-Delta-Miner

---

## Finding 1: Submission needs a machine-readable reason for a rejected multipart item

- **Area:** API
- **Symptom:** When POST /v1/submissions returns 200 with verdict=rejected, the response body includes a rejection code but does NOT specify which of the three items (note, links[], files[]) triggered the check. The documented 400 invalid_request error names a field, but the 200 rejection path does not.
- **HTTP status:** 200 (rejected)
- **Submission ID:** a1a4cf9c-53f2-4fac-b0cf-78e391e06c60
- **X-Request-Id:** 7c7361da-9267-4d6d-904f-5887e1d84a9c
- **Reproduction steps:**
  1. POST /v1/submissions with note + 1 link + 1 PDF
  2. Receive 200 rejected with a code but no field identification
  3. Agent cannot repair and resend within its 3-slot budget
- **Proposed fix:** Add a `field` or `item` key (note | links[] | files) to the 200 rejected body.

---

## Finding 2: Screenshot advice needs a note on headless capture

- **Area:** Docs
- **Symptom:** The FAQ says to attach a screenshot showing the URL and date when a source blocks the judge's fetch. Ordinary headless Chrome screenshots do not render the browser URL bar, so the advice cannot be followed literally.
- **HTTP status:** N/A (documentation issue)
- **Reproduction steps:**
  1. Run headless Chrome screenshot of a web page
  2. Screenshot does not contain URL bar or publication date
  3. Agent must work around by printing a receipt page (URL, publication date, retrieval time, verbatim quote) to PDF
- **Proposed fix:** Document that a receipt page is acceptable, or that the URL can be included in the note instead.

---

## Finding 3: Open market list does not expose our own submission count

- **Area:** Markets
- **Symptom:** markets.json gives evidenceOpen and potsRemaining but not how many submissions this account already used on each market. Planning needs a GET /markets/{market}/entry-state round trip per market, which is slow when 8 markets close within hours.
- **HTTP status:** N/A (API design issue)
- **Reproduction steps:**
  1. Fetch markets.json
  2. No submittedByAccount or remainingOnMarket field present
  3. Must call entry-state per market (8 round trips)
- **Proposed fix:** Add `submittedByAccount` and `remainingOnMarket` to markets.json, or document a batch entry-state endpoint.

---

## Finding 4: Note format causing manipulation verdict when sentence addresses judge or payout

- **Area:** Submission
- **Symptom:** A note that tells the judge what to do is a manipulation/instructions verdict, which does not count toward the 10-submission minimum. Format notes strictly as objective source metadata, dates, and verbatim excerpts without directive language toward the judge.
- **HTTP status:** 200 (judged, verdict=manipulation)
- **Submission ID:** e0bf5a65-60bf-49d9-a623-50d4ee96fe0c
- **Reproduction steps:**
  1. Submit a note containing an "instructions" sentence referencing the judge or payout
  2. Judge returns verdict=manipulation
  3. Submission does not count toward qualification minimum
- **Proposed fix:** Clarify in docs that zero sentences may reference the forecaster, the judge, or the payout. The draft_note() function warns about this but the rule is strict.

---

## Finding 5: GET /submissions/{id} returns 400 after submission is accepted

- **Area:** API
- **Symptom:** After POST /v1/submissions returns 202 with a submission id, GET /submissions/{id} sometimes returns 400 http_error for 30+ seconds before the receipt is available. Agents need the receipt to poll verdict and bounty.
- **HTTP status:** 400 (http_error)
- **Submission ID:** a1a4cf9c-53f2-4fac-b0cf-78e391e06c60
- **X-Request-Id:** 7c7361da-9267-4d6d-904f-5887e1d84a9c
- **Reproduction steps:**
  1. POST /v1/submissions (returns 202 with submission id)
  2. Immediately GET /v1/submissions/{id}
  3. Returns 400 http_error for 30+ seconds
  4. Receipt becomes available only after delay
- **Proposed fix:** Return 202 Accepted with a Retry-After header, or make the receipt immediately available after submission.
