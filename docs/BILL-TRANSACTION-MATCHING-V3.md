# Bill transaction discovery v3

The protected `POST /api/connector/v1/bill-matches` endpoint accepts opt-in
`contractVersion: "3.0"`. Versions 1 and 2 are unchanged. V3 provides advisory
evidence, not a payment, user confirmation, or completed obligation. OWL owns
reviewed mappings and passes them per request; Tyrion does not store them.

Capability discovery uses `GET /api/connector/v1/bill-matches` with the same
server-only bearer authentication, browser-origin rejection, and no-store
semantics as POST. A successful response is
`{"contractVersion":"1.0","billMatchVersions":["1.0","2.0","3.0","4.0"],"unmappedSearchSupported":true}`.
Only a validated successful response containing `3.0` establishes v3 support.
Namespace-free check and discovery additionally require
`unmappedSearchSupported: true`; a missing or false field means unsupported,
including on previously deployed v3 services. Capability consumers should
accept additive fields.
The pre-v3 gateway returns HTTP 405 with
`{"error":{"code":"method_not_allowed","message":"Method not allowed for this operation"}}`
for this GET. Authentication failures, unavailable services, network failures,
unexpected responses, and a missing capability are distinct from successful
discovery and must not be interpreted as permission to silently fall back.
Pre-v3 POST of a small v3 request returns a generic `400 invalid_request`
(larger requests may return 413); neither that nor arbitrary 422 errors proves
that a version is unsupported.

The request uses the v2 bill fields, except that `candidateLimit` is under
`search`. It additionally requires a `search` object. Optional `connectorRef`
must be the exact connector reference used by the payee-pattern projection.
Optional `reviewedPayeeRefs` contains at most 50 `payee-v1_` projection references;
nonempty reviewed references require `connectorRef`. When the capability is
advertised, callers may omit `connectorRef` for either mode only when the
reviewed list is empty or omitted. Older v3 services require `connectorRef`.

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
remain limited to 1 KiB. Searches spanning more than 3,660 inclusive days
and amount bounds beyond the Bridge query range fail closed with
`422 bill_match_query_too_broad`. Saturated account/date windows (a remaining
Bridge cursor/total, or its `400 transaction_query_too_broad` scan cap) are
retried as disjoint inclusive date halves until complete. The entire request,
including all accounts, primary chunks, expansion, and retries, permits at most
128 transaction calls within one 30-second deadline. A saturated single day or
exhausted call budget fails closed with `422 bill_match_search_limit_exceeded`:
`{"error":{"code":"bill_match_search_limit_exceeded","message":"Bill match search exceeded the bounded retrieval limit"}}`.
This is a retrieval density/work limit, not proof that the caller's date range
is excessive. Narrowing dates may not help a saturated single day; narrowing
the amount tolerance or reviewing configured account exclusions may help.
Actual transport/upstream failures remain `503 bill_match_source_unavailable`;
malformed normalized responses remain `502 invalid_bill_match_source_response`.
Changed parent/child totals, missing previously observed normalized rows, or
conflicting/duplicate identities during subdivision also fail with that 502.
No upstream error text is exposed. Other v2 failure codes and
security boundaries apply. Result truncation is separate from incomplete source
search: `resultsTruncated` reports that ranked candidates exceeded the result
limit; an incomplete source search never returns successful results.

## Negotiated v4 check indicator

V4 uses the same request and response as v3, with `contractVersion: "4.0"`
and a required nullable `checkNumberIndicator` on each candidate. When a bank
statement or provider description contains an unambiguous `CHECK # 123`-style
indicator, this is a string of 1–12 digits, preserving leading zeroes.
Conflicting or absent indicators yield null. Merchant names and structured
check-number fields are not used. The indicator is advisory and never writes a
transaction. The v4 request has the same 32 KiB limit as v3; negotiate support
through capability discovery before requesting it.

## Safe incident diagnostics

The capability GET establishes API support, not the deployed image revision.
Successful image publication is likewise not evidence that containers pulled or
recreated it. Operators should compare running UI and Bridge image revision labels
and digests with the trusted publication for the intended commit, using their
private infrastructure tooling. Do not inspect or share container environments,
tokens, volumes, session paths, or live transaction payloads.

For a failed search, retain only the endpoint, contract version, mode, HTTP status,
sanitized error code, and correlation timestamp in restricted operational records.
Do not capture the request body, response candidates, identifiers, amount values,
account lists, or raw upstream errors. An old `bill_match_query_too_broad` alone
cannot distinguish incomplete pages from date/amount bounds, and the screenshot
alone cannot establish which request or deployed revision generated it.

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
changes the identity. Without `connectorRef`, every candidate has `payeeRef: null`
and `reviewedPayeeMatch: false`; ordinary name-based scoring still applies.

Search context retains v2's anchor, actual `windowStart`/`windowEnd`,
`dateWindowDays`, scoring `amountToleranceMinor`, freshness timestamps,
eligible account count, and pre-limit non-excluded `candidatePoolSize`. It adds
`mode`, `searchAmountMinor`, `searchAmountToleranceMinor`,
`scoringAmountMinor`, `resultLimit`, and `resultsTruncated`.
