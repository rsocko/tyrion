# Bill transaction discovery v3

The protected `POST /api/connector/v1/bill-matches` endpoint accepts opt-in
`contractVersion: "3.0"`. Versions 1 and 2 are unchanged. V3 provides advisory
evidence, not a payment, user confirmation, or completed obligation. OWL owns
reviewed mappings and passes them per request; Tyrion does not store them.

Capability discovery uses `GET /api/connector/v1/bill-matches` with the same
server-only bearer authentication, browser-origin rejection, and no-store
semantics as POST. A successful response is
`{"contractVersion":"1.0","billMatchVersions":["1.0","2.0","3.0"]}`.
Only a validated successful response containing `3.0` establishes support.
The pre-v3 gateway returns HTTP 405 with
`{"error":{"code":"method_not_allowed","message":"Method not allowed for this operation"}}`
for this GET. Authentication failures, unavailable services, network failures,
unexpected responses, and a missing capability are distinct from successful
discovery and must not be interpreted as permission to silently fall back.
Pre-v3 POST of a small v3 request returns a generic `400 invalid_request`
(larger requests may return 413); neither that nor arbitrary 422 errors proves
that a version is unsupported.

The request uses the v2 bill fields, except that `candidateLimit` is under
`search`. It additionally requires `connectorRef`, the exact connector reference
used by the payee-pattern projection, and a `search` object. Optional
`reviewedPayeeRefs` contains at most 50 `payee-v1_` projection references.

```json
{
  "contractVersion": "3.0",
  "requestRef": "request-example",
  "billRef": "bill-example",
  "connectorRef": "connector-example",
  "payee": "Example Correspondent",
  "expectedAmountMinor": 12345,
  "currency": "USD",
  "dueDate": "2026-08-15",
  "accountScope": "configuredEligible",
  "reviewedPayeeRefs": [],
  "search": {
    "mode": "discovery",
    "amountMinor": 15000,
    "amountToleranceMinor": 500,
    "candidateLimit": 20,
    "excludedTransactionRefs": []
  }
}
```

`search.mode` is required: `check` uses the ordinary v2 primary interval and
forward expansion, stopping at a decisive suggestion. `discovery` searches from
30 days before the v2 primary start through today, without early stopping.
Discovery alone permits optional `startDate`, `endDate`, `amountMinor`, and
`amountToleranceMinor` overrides. Dates are inclusive ISO calendar dates and
cannot be reversed or end in the future. Search amount defaults to the original
bill amount; search tolerance defaults to the bill tolerance, which defaults to
the larger of 100 minor units or 2% of the original amount. Explicit amounts are
positive and at most 100,000,000,000 minor units; explicit tolerances are
0..1,000,000. The original amount, tolerance, anchor date, and date window
remain the scoring basis even when discovery uses different search bounds.

`candidateLimit` defaults to 20 and is limited to 1..50. The optional
`excludedTransactionRefs` list is bounded to 100 and is applied before
ranking and limiting. The request body is bounded to 32 KiB for v3; v1/v2
remain limited to 1 KiB. Searches spanning more than 3,660 inclusive days,
amount bounds beyond the Bridge query range, and incomplete upstream pages
fail closed with `422 bill_match_query_too_broad`. Other v2 failure codes and
security boundaries apply. Result truncation is separate from incomplete source
search: `resultsTruncated` reports that ranked candidates exceeded the result
limit; an incomplete source search never returns successful results.

The response contains `contractVersion`, `requestRef`, `billRef`,
`disposition`, `advisoryTransactionRef`, `candidates`, and `searchContext`.
Disposition is `noCandidates`, `belowThreshold`, `ambiguous`, or `suggested`.
Only `suggested` carries an advisory transaction reference. A suggestion is not
a payment assertion; its candidate's `transactionState` is `posted` or
`pending`.

Candidates retain v2's transaction reference, date/state, payee, amount,
currency, account display/mask, rank, score, confidence, score gap, signals,
and optional receipt association. They add `payeeRef` and
`reviewedPayeeMatch`. A reviewed match receives the full payee signal, but no
other score or user decision is implied. Payee references use the exact
payee-pattern v1 identity derivation and supplied connector scope: they are
opaque name-derived references, not Monarch merchant IDs, and a merchant rename
changes the identity.

Search context retains v2's anchor, actual `windowStart`/`windowEnd`,
`dateWindowDays`, scoring `amountToleranceMinor`, freshness timestamps,
eligible account count, and pre-limit non-excluded `candidatePoolSize`. It adds
`mode`, `searchAmountMinor`, `searchAmountToleranceMinor`,
`scoringAmountMinor`, `resultLimit`, and `resultsTruncated`.
