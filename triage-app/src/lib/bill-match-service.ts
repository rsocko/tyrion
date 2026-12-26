import {
  defaultBillAmountToleranceMinorV1,
  parseBillMatchRequestV1,
  parseBillMatchRequestV2,
  parseBillMatchRequestV3,
  parseBillMatchRequestV4,
  rankBillMatchCandidatesV1,
  rankBillMatchCandidatesV2,
  rankBillMatchCandidatesV3,
  rankBillMatchCandidatesV4,
  type BillMatchRequestV3,
  type BillMatchRequestV4,
  type BillMatchTransactionV2,
} from "@rsocko/tyrion-finance-insights";
import { FinanceInsightContractValidationError } from "@rsocko/tyrion-finance-insights";
import { NextResponse } from "next/server";
import { financeInsightJson } from "@/lib/finance-insight-http";
import { getFinanceInsightRuntime } from "@/lib/finance-insight-runtime";
import {
  AccountCatalogServerError,
  loadAccountCatalogServer,
} from "@/lib/account-catalog-server";
import { resolveHomelabPolicyActor } from "@/lib/homelab-identity";
import { getPolicyRuntime } from "@/lib/policy-runtime";

const BRIDGE_TIMEOUT_MS = 30_000;
const MAX_BRIDGE_RESPONSE_BYTES = 512 * 1024;
const ACCOUNT_QUERY_CONCURRENCY = 8;
const MAX_TRANSACTION_QUERY_CALLS = 128;
const MAX_BRIDGE_QUERY_SPAN_DAYS = 365;
const MAX_EXPANSION_CHUNKS = 10;
const POST_DUE_SEARCH_BUFFER_DAYS = 30;
const MIN_CALENDAR_DATE = "0000-01-01";
const MAX_CALENDAR_DATE = "9999-12-31";

interface BridgeTransactionSource {
  transactions: BillMatchTransactionV2[];
  incomplete: boolean;
  sourceAsOf: string;
  total: number | null;
}

interface TransactionSearchWindow {
  start: string;
  end: string;
}

interface TransactionSearchBudget {
  remaining: number;
  exhausted: () => NextResponse;
}

export async function matchBillToTransactionsV1(
  body: unknown,
  bridgeBaseUrl: URL,
  bridgeToken: string
): Promise<NextResponse> {
  if (plainObject(body) && body.contractVersion === "2.0") {
    return matchBillToTransactionsV2(body, bridgeBaseUrl, bridgeToken);
  }
  if (plainObject(body) && body.contractVersion === "3.0") {
    return matchBillToTransactionsV3(body, bridgeBaseUrl, bridgeToken);
  }
  if (plainObject(body) && body.contractVersion === "4.0") {
    return matchBillToTransactionsV4(body, bridgeBaseUrl, bridgeToken);
  }
  return matchBillToTransactionsLegacyV1(body, bridgeBaseUrl, bridgeToken);
}

async function matchBillToTransactionsV3(
  body: unknown,
  bridgeBaseUrl: URL,
  bridgeToken: string
): Promise<NextResponse> {
  return matchBillToTransactionsVersioned(body, bridgeBaseUrl, bridgeToken, false);
}

async function matchBillToTransactionsV4(
  body: unknown,
  bridgeBaseUrl: URL,
  bridgeToken: string
): Promise<NextResponse> {
  return matchBillToTransactionsVersioned(body, bridgeBaseUrl, bridgeToken, true);
}

async function matchBillToTransactionsVersioned(
  body: unknown,
  bridgeBaseUrl: URL,
  bridgeToken: string,
  version4: boolean
): Promise<NextResponse> {
  const input = version4 ? parseBillMatchRequestV4(body) : parseBillMatchRequestV3(body);
  const runtime = await getFinanceInsightRuntime();
  const policy = await readHouseholdCurrency();
  if (policy instanceof NextResponse) return policy;
  if (input.currency !== policy) return currencyMismatch();
  const eligibleAccounts = await readBillMatchAccountRefs();
  if (eligibleAccounts instanceof NextResponse) return eligibleAccounts;
  const anchor = input.dueDate ?? input.billDate;
  if (!anchor) throw new FinanceInsightContractValidationError("A date anchor is required");
  const tolerance = input.amountToleranceMinor ?? defaultBillAmountToleranceMinorV1(input.expectedAmountMinor);
  const searchAmount = input.search.amountMinor ?? input.expectedAmountMinor;
  const searchTolerance = input.search.amountToleranceMinor ?? tolerance;
  if (searchAmount + searchTolerance > 99_999_999_999) return queryTooBroad();
  const searchedAt = new Date().toISOString();
  const today = searchedAt.slice(0, 10);
  const primary = createPrimarySearchWindow(input.billDate, input.dueDate, input.dateWindowDays, today);
  const start = input.search.mode === "check"
    ? primary.start
    : input.search.startDate ?? shiftDate(primary.start, -30);
  const end = input.search.mode === "check" ? today : input.search.endDate ?? today;
  if (start > end || end > today) {
    throw new FinanceInsightContractValidationError("Invalid bill match search dates");
  }
  if ((Date.parse(`${end}T00:00:00Z`) - Date.parse(`${start}T00:00:00Z`)) / 86_400_000 >= 3660) {
    return queryTooBroad();
  }
  const primaryEnd = input.search.mode === "check" ? primary.end : end;
  const primaryChunks = chunkSearchWindow({ start, end: primaryEnd });
  const expansion = input.search.mode === "check" && primaryEnd < end
    ? chunkSearchWindow({ start: shiftDate(primaryEnd, 1), end })
    : [];
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), BRIDGE_TIMEOUT_MS);
  const budget = { remaining: MAX_TRANSACTION_QUERY_CALLS, exhausted: searchLimitExceeded };
  const transactions = new Map<string, BillMatchTransactionV2>();
  const sourceAsOf: string[] = [];
  const makeRank = (windowEnd: string) => {
    const candidates = [...transactions.values()];
    const context = createSearchContext(anchor, start, windowEnd, input.dateWindowDays, sourceAsOf, searchedAt, eligibleAccounts.length, transactions.size);
    return version4
      ? rankBillMatchCandidatesV4(input as BillMatchRequestV4, candidates, context, runtime.identityNamespace)
      : rankBillMatchCandidatesV3(input as BillMatchRequestV3, candidates, context, runtime.identityNamespace);
  };
  try {
    const error = await searchTransactionWindows(primaryChunks, eligibleAccounts, bridgeBaseUrl, bridgeToken, searchAmount, searchTolerance, controller, transactions, sourceAsOf, budget);
    if (error) return error;
    let ranked = makeRank(primaryEnd);
    for (const window of expansion) {
      if (ranked.decisive) break;
      const error = await searchTransactionWindows([window], eligibleAccounts, bridgeBaseUrl, bridgeToken, searchAmount, searchTolerance, controller, transactions, sourceAsOf, budget);
      if (error) return error;
      ranked = makeRank(window.end);
    }
    return financeInsightJson(ranked.response);
  } finally {
    clearTimeout(timeout);
  }
}

async function matchBillToTransactionsLegacyV1(
  body: unknown,
  bridgeBaseUrl: URL,
  bridgeToken: string
): Promise<NextResponse> {
  const input = parseBillMatchRequestV1(body);
  const householdCurrency = await readHouseholdCurrency();
  if (householdCurrency instanceof NextResponse) return householdCurrency;
  if (input.currency !== householdCurrency) return currencyMismatch();

  const tolerance =
    input.amountToleranceMinor ??
    defaultBillAmountToleranceMinorV1(input.amountMinor);
  const query = createTransactionQuery(
    input.dueDate,
    input.dateWindowDays,
    input.amountMinor,
    tolerance,
    input.accountRef
  );
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), BRIDGE_TIMEOUT_MS);
  try {
    const source = await fetchCompleteBridgeTransactions(
      bridgeBaseUrl, bridgeToken, query, false, controller.signal,
      { remaining: MAX_TRANSACTION_QUERY_CALLS, exhausted: queryTooBroad }
    );
    if (source instanceof NextResponse) return source;
    return financeInsightJson(rankBillMatchCandidatesV1(input, source.transactions));
  } finally {
    clearTimeout(timeout);
  }
}

async function matchBillToTransactionsV2(
  body: unknown,
  bridgeBaseUrl: URL,
  bridgeToken: string
): Promise<NextResponse> {
  const input = parseBillMatchRequestV2(body);
  const householdCurrency = await readHouseholdCurrency();
  if (householdCurrency instanceof NextResponse) return householdCurrency;
  if (input.currency !== householdCurrency) return currencyMismatch();

  const eligibleAccounts = await readBillMatchAccountRefs();
  if (eligibleAccounts instanceof NextResponse) return eligibleAccounts;
  const anchorDate = input.dueDate ?? input.billDate;
  if (!anchorDate) {
    throw new FinanceInsightContractValidationError(
      "Invalid bill match request v2: dueDate or billDate is required"
    );
  }
  const tolerance =
    input.amountToleranceMinor ??
    defaultBillAmountToleranceMinorV1(input.expectedAmountMinor);
  const searchedAt = new Date().toISOString();
  const observableEnd = searchedAt.slice(0, 10);
  const primaryWindow = createPrimarySearchWindow(
    input.billDate,
    input.dueDate,
    input.dateWindowDays,
    observableEnd
  );
  const primaryChunks = chunkSearchWindow(primaryWindow);
  const allExpansionChunks =
    primaryWindow.end < observableEnd
      ? chunkSearchWindow({
          start: shiftDate(primaryWindow.end, 1),
          end: observableEnd,
        })
      : [];
  const expansionChunks = allExpansionChunks.slice(0, MAX_EXPANSION_CHUNKS);
  const expansionTruncated =
    expansionChunks.length < allExpansionChunks.length;
  const queryController = new AbortController();
  const budget = { remaining: MAX_TRANSACTION_QUERY_CALLS, exhausted: queryTooBroad };
  const queryTimeout = setTimeout(
    () => queryController.abort(),
    BRIDGE_TIMEOUT_MS
  );
  const transactionsByRef = new Map<string, BillMatchTransactionV2>();
  const sourceAsOfValues: string[] = [];
  let searchedWindowEnd = primaryWindow.end;
  try {
    const primaryError = await searchTransactionWindows(
      primaryChunks,
      eligibleAccounts,
      bridgeBaseUrl,
      bridgeToken,
      input.expectedAmountMinor,
      tolerance,
      queryController,
      transactionsByRef,
      sourceAsOfValues,
      budget
    );
    if (primaryError) return primaryError;

    let ranked = rankBillMatchCandidatesV2(
      input,
      [...transactionsByRef.values()],
      createSearchContext(
        anchorDate,
        primaryWindow.start,
        searchedWindowEnd,
        input.dateWindowDays,
        sourceAsOfValues,
        searchedAt,
        eligibleAccounts.length,
        transactionsByRef.size
      )
    );
    for (const expansionChunk of expansionChunks) {
      if (ranked.matchStatus === "matched") break;
      const expansionError = await searchTransactionWindows(
        [expansionChunk],
        eligibleAccounts,
        bridgeBaseUrl,
        bridgeToken,
        input.expectedAmountMinor,
        tolerance,
        queryController,
        transactionsByRef,
        sourceAsOfValues,
        budget
      );
      if (expansionError) return expansionError;
      searchedWindowEnd = expansionChunk.end;
      ranked = rankBillMatchCandidatesV2(
        input,
        [...transactionsByRef.values()],
        createSearchContext(
          anchorDate,
          primaryWindow.start,
          searchedWindowEnd,
          input.dateWindowDays,
          sourceAsOfValues,
          searchedAt,
          eligibleAccounts.length,
          transactionsByRef.size
        )
      );
    }
    if (ranked.matchStatus !== "matched" && expansionTruncated) {
      return queryTooBroad();
    }
    return financeInsightJson(ranked);
  } finally {
    clearTimeout(queryTimeout);
  }
}

async function searchTransactionWindows(
  windows: readonly TransactionSearchWindow[],
  eligibleAccounts: readonly string[],
  bridgeBaseUrl: URL,
  bridgeToken: string,
  amountMinor: number,
  tolerance: number,
  queryController: AbortController,
  transactionsByRef: Map<string, BillMatchTransactionV2>,
  sourceAsOfValues: string[],
  budget: TransactionSearchBudget
): Promise<NextResponse | null> {
  for (const window of windows) {
    const sourceResults = await mapWithConcurrency(
      eligibleAccounts,
      ACCOUNT_QUERY_CONCURRENCY,
      async (accountRef) => ({
        accountRef,
        source: await fetchCompleteBridgeTransactions(
          bridgeBaseUrl,
          bridgeToken,
          createTransactionQueryForWindow(
            window.start,
            window.end,
            amountMinor,
            tolerance,
            accountRef
          ),
          true,
          queryController.signal,
          budget
        ),
      }),
      (result) => result.source instanceof NextResponse,
      () => queryController.abort()
    );
    for (const result of sourceResults) {
      if (result.source instanceof NextResponse) return result.source;
      if (result.source.incomplete) return queryTooBroad();
      sourceAsOfValues.push(result.source.sourceAsOf);
      for (const transaction of result.source.transactions) {
        if (transaction.accountRef !== result.accountRef) {
          return invalidSourceResponse();
        }
        const previous = transactionsByRef.get(transaction.transactionRef);
        if (
          previous &&
          JSON.stringify(previous) !== JSON.stringify(transaction)
        ) {
          return invalidSourceResponse();
        }
        transactionsByRef.set(transaction.transactionRef, transaction);
      }
    }
  }
  return null;
}

function createPrimarySearchWindow(
  billDate: string | undefined,
  dueDate: string | undefined,
  dateWindowDays: number,
  observableEnd: string
): TransactionSearchWindow {
  const meaningfulDates = [billDate, dueDate].filter(
    (value): value is string => value !== undefined
  );
  const earliestMeaningfulDate = meaningfulDates.reduce((earliest, candidate) =>
    candidate < earliest ? candidate : earliest
  );
  const latestMeaningfulDate = meaningfulDates.reduce((latest, candidate) =>
    candidate > latest ? candidate : latest
  );
  const requestedStart = shiftDate(earliestMeaningfulDate, -dateWindowDays);
  const requestedEnd = shiftDate(
    latestMeaningfulDate,
    Math.max(dateWindowDays, POST_DUE_SEARCH_BUFFER_DAYS)
  );
  return {
    start: requestedStart > observableEnd ? observableEnd : requestedStart,
    end: requestedEnd > observableEnd ? observableEnd : requestedEnd,
  };
}

function chunkSearchWindow(
  window: TransactionSearchWindow
): TransactionSearchWindow[] {
  const chunks: TransactionSearchWindow[] = [];
  let start = window.start;
  while (start <= window.end) {
    const maximumEnd = shiftDate(start, MAX_BRIDGE_QUERY_SPAN_DAYS);
    const end = maximumEnd < window.end ? maximumEnd : window.end;
    chunks.push({ start, end });
    start = shiftDate(end, 1);
  }
  return chunks;
}

function createSearchContext(
  anchorDate: string,
  windowStart: string,
  windowEnd: string,
  dateWindowDays: number,
  sourceAsOfValues: readonly string[],
  searchedAt: string,
  eligibleAccountCount: number,
  candidatePoolSize: number
) {
  const sourceAsOf =
    sourceAsOfValues.length === 0
      ? searchedAt
      : sourceAsOfValues.reduce((oldest, candidate) =>
          Date.parse(candidate) < Date.parse(oldest) ? candidate : oldest
        );
  return {
    anchorDate,
    windowStart,
    windowEnd,
    dateWindowDays,
    sourceAsOf,
    searchedAt,
    eligibleAccountCount,
    candidatePoolSize,
  };
}

async function readHouseholdCurrency(): Promise<string | NextResponse> {
  try {
    const runtime = await getFinanceInsightRuntime();
    const policy = await runtime.store.policies.current();
    if (policy) return policy.currency;
  } catch {
    // Return the stable configuration error below.
  }
  return gatewayError(
    503,
    "bill_match_configuration_unavailable",
    "Bill matching configuration is unavailable"
  );
}

async function readBillMatchAccountRefs(): Promise<string[] | NextResponse> {
  try {
    const actor = resolveHomelabPolicyActor();
    const [accounts, policy] = await Promise.all([
      loadAccountCatalogServer(),
      getPolicyRuntime().policyService.getPolicy(actor, actor.householdId),
    ]);
    const excluded = new Set(policy?.billMatchExcludedAccountRefs ?? []);
    return accounts
      .map((account) => account.accountRef)
      .filter((accountRef) => !excluded.has(accountRef));
  } catch (error) {
    if (error instanceof AccountCatalogServerError) {
      return gatewayError(
        error.code === "invalid" ? 502 : 503,
        error.code === "invalid"
          ? "invalid_bill_match_account_catalog"
          : "bill_match_account_catalog_unavailable",
        "Bill matching account catalog is unavailable"
      );
    }
    return gatewayError(
      503,
      "bill_match_configuration_unavailable",
      "Bill matching configuration is unavailable"
    );
  }
}

async function mapWithConcurrency<T, R>(
  values: readonly T[],
  concurrency: number,
  operation: (value: T) => Promise<R>,
  shouldStop: (result: R) => boolean = () => false,
  onStop: () => void = () => undefined
): Promise<R[]> {
  const results: R[] = [];
  let nextIndex = 0;
  let stopped = false;
  async function worker() {
    while (!stopped && nextIndex < values.length) {
      const index = nextIndex;
      nextIndex += 1;
      const result = await operation(values[index]);
      results.push(result);
      if (shouldStop(result)) {
        stopped = true;
        onStop();
      }
    }
  }
  await Promise.all(
    Array.from(
      { length: Math.min(concurrency, values.length) },
      () => worker()
    )
  );
  return results;
}

function createTransactionQuery(
  anchorDate: string,
  dateWindowDays: number,
  amountMinor: number,
  tolerance: number,
  accountRef?: string
): URLSearchParams {
  const query = new URLSearchParams({
    start_date: shiftDate(anchorDate, -dateWindowDays),
    end_date: shiftDate(anchorDate, dateWindowDays),
    min_amount: minorToMoney(-(amountMinor + tolerance)),
    max_amount: minorToMoney(-Math.max(0, amountMinor - tolerance)),
    limit: "100",
  });
  if (accountRef) query.set("account_id", accountRef);
  return query;
}

function createTransactionQueryForWindow(
  windowStart: string,
  windowEnd: string,
  amountMinor: number,
  tolerance: number,
  accountRef: string
): URLSearchParams {
  return new URLSearchParams({
    start_date: windowStart,
    end_date: windowEnd,
    min_amount: minorToMoney(-(amountMinor + tolerance)),
    max_amount: minorToMoney(-Math.max(0, amountMinor - tolerance)),
    limit: "100",
    account_id: accountRef,
  });
}

async function fetchCompleteBridgeTransactions(
  bridgeBaseUrl: URL,
  bridgeToken: string,
  query: URLSearchParams,
  requireDecisionGradeFields: boolean,
  signal: AbortSignal,
  budget: TransactionSearchBudget
): Promise<BridgeTransactionSource | NextResponse> {
  if (budget.remaining === 0) return budget.exhausted();
  if (signal.aborted) return sourceUnavailable();
  budget.remaining -= 1;
  const source = await fetchBridgeTransactions(
    bridgeBaseUrl, bridgeToken, query, requireDecisionGradeFields, signal
  );
  if (source instanceof NextResponse) return source;
  const start = query.get("start_date");
  const end = query.get("end_date");
  if (start === null || end === null || !validCalendarDate(start) ||
    !validCalendarDate(end) || start > end) return invalidSourceResponse();
  const accountRef = query.get("account_id");
  const sourceRefs = new Set(source.transactions.map((transaction) => transaction.transactionRef));
  if (sourceRefs.size !== source.transactions.length) return invalidSourceResponse();
  if (source.transactions.some((transaction) =>
    transaction.occurredOn < start || transaction.occurredOn > end ||
    (accountRef !== null && transaction.accountRef !== accountRef)
  )) return invalidSourceResponse();
  if (!source.incomplete) return source;
  if (start === end) return budget.exhausted();

  // Refetch disjoint dates rather than repeatedly scanning the same amount-filtered page.
  const span = (Date.parse(`${end}T00:00:00Z`) - Date.parse(`${start}T00:00:00Z`)) / 86_400_000;
  const midpoint = shiftDate(start, Math.floor(span / 2));
  const leftQuery = new URLSearchParams(query);
  leftQuery.set("end_date", midpoint);
  const left = await fetchCompleteBridgeTransactions(
    bridgeBaseUrl, bridgeToken, leftQuery, requireDecisionGradeFields, signal, budget
  );
  if (left instanceof NextResponse) return left;
  const rightQuery = new URLSearchParams(query);
  rightQuery.set("start_date", shiftDate(midpoint, 1));
  const right = await fetchCompleteBridgeTransactions(
    bridgeBaseUrl, bridgeToken, rightQuery, requireDecisionGradeFields, signal, budget
  );
  if (right instanceof NextResponse) return right;
  const refs = new Set(left.transactions.map((transaction) => transaction.transactionRef));
  for (const transaction of right.transactions) {
    if (refs.has(transaction.transactionRef)) return invalidSourceResponse();
    refs.add(transaction.transactionRef);
  }
  const transactions = [...left.transactions, ...right.transactions];
  const byRef = new Map(transactions.map((transaction) => [transaction.transactionRef, transaction]));
  if ((source.total !== null && source.total !== transactions.length) ||
    source.transactions.some((transaction) =>
      JSON.stringify(byRef.get(transaction.transactionRef)) !== JSON.stringify(transaction)
    )) return invalidSourceResponse();
  return {
    transactions,
    incomplete: false,
    sourceAsOf: left.sourceAsOf < right.sourceAsOf ? left.sourceAsOf : right.sourceAsOf,
    total: transactions.length,
  };
}

async function fetchBridgeTransactions(
  bridgeBaseUrl: URL,
  bridgeToken: string,
  query: URLSearchParams,
  requireDecisionGradeFields: boolean,
  externalSignal?: AbortSignal
): Promise<BridgeTransactionSource | NextResponse> {
  const controller = externalSignal ? null : new AbortController();
  const timeout = controller
    ? setTimeout(() => controller.abort(), BRIDGE_TIMEOUT_MS)
    : null;
  try {
    const headers = new Headers({ Accept: "application/json" });
    headers.set("Authorization", ["Bearer", bridgeToken].join(" "));
    const response = await fetch(
      new URL(`/transactions?${query.toString()}`, bridgeBaseUrl),
      {
        method: "GET",
        headers,
        cache: "no-store",
        redirect: "error",
        signal: externalSignal ?? controller?.signal,
      }
    );
    if (!response.ok) {
      if (response.status === 400 &&
        response.headers.get("content-type")?.toLowerCase().includes("application/json")) {
        const payload = await readBoundedJson(response);
        if (plainObject(payload) && plainObject(payload.error) &&
          payload.error.code === "transaction_query_too_broad") {
          return { transactions: [], incomplete: true, sourceAsOf: "1970-01-01T00:00:00.000Z", total: null };
        }
      }
      await response.body?.cancel().catch(() => undefined);
      return sourceUnavailable();
    }
    if (
      !response.headers
        .get("content-type")
        ?.toLowerCase()
        .includes("application/json")
    ) {
      await response.body?.cancel().catch(() => undefined);
      return invalidSourceResponse();
    }
    const payload = await readBoundedJson(response);
    if (payload === null) return invalidSourceResponse();
    try {
      return parseBridgeTransactions(payload, requireDecisionGradeFields);
    } catch {
      return invalidSourceResponse();
    }
  } catch (error) {
    if (error instanceof FinanceInsightContractValidationError) throw error;
    return sourceUnavailable();
  } finally {
    if (timeout) clearTimeout(timeout);
  }
}

async function readBoundedJson(response: Response): Promise<unknown | null> {
  const declared = response.headers.get("content-length");
  if (
    declared !== null &&
    (!Number.isSafeInteger(Number(declared)) ||
      Number(declared) < 0 ||
      Number(declared) > MAX_BRIDGE_RESPONSE_BYTES)
  ) {
    await response.body?.cancel().catch(() => undefined);
    return null;
  }
  const reader = response.body?.getReader();
  if (!reader) return null;
  const chunks: Uint8Array[] = [];
  let size = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > MAX_BRIDGE_RESPONSE_BYTES) {
      await reader.cancel().catch(() => undefined);
      return null;
    }
    chunks.push(value);
  }
  const bytes = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  try {
    return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
  } catch {
    return null;
  }
}

function parseBridgeTransactions(
  value: unknown,
  requireDecisionGradeFields: boolean
): BridgeTransactionSource {
  const normalizedSourceAsOf =
    plainObject(value) && plainObject(value.provenance)
      ? normalizeUtcTimestamp(value.provenance.fetchedAt)
      : "";
  if (
    !plainObject(value) ||
    (value.contractVersion !== "1.0" && value.contractVersion !== "1.1") ||
    (requireDecisionGradeFields && !normalizedSourceAsOf)
  ) {
    throw new Error("invalid bridge transaction response");
  }
  if (!Array.isArray(value.transactions) || value.transactions.length > 100) {
    throw new Error("invalid bridge transaction response");
  }
  if (
    !Number.isSafeInteger(value.total) ||
    (value.total as number) < value.transactions.length ||
    !plainObject(value.page) ||
    !Number.isSafeInteger(value.page.limit) ||
    (value.page.limit as number) < 1 ||
    (value.page.limit as number) > 500 ||
    !(
      value.page.nextCursor === null ||
      (typeof value.page.nextCursor === "string" &&
        value.page.nextCursor.length >= 1 &&
        value.page.nextCursor.length <= 128)
    )
  ) {
    throw new Error("invalid bridge transaction response");
  }
  const transactions = value.transactions.map((candidate) => {
    if (
      !plainObject(candidate) ||
      typeof candidate.id !== "string" ||
      !validReference(candidate.id) ||
      typeof candidate.date !== "string" ||
      !validCalendarDate(candidate.date) ||
      typeof candidate.amount !== "number" ||
      !Number.isFinite(candidate.amount) ||
      !plainObject(candidate.merchant) ||
      typeof candidate.merchant.name !== "string" ||
      !validDisplay(candidate.merchant.name, 160) ||
      !plainObject(candidate.account) ||
      typeof candidate.account.id !== "string" ||
      !validReference(candidate.account.id) ||
      (requireDecisionGradeFields &&
        (typeof candidate.account.displayName !== "string" ||
          !validDisplay(candidate.account.displayName, 120) ||
          !(
            candidate.account.mask === null ||
            candidate.account.mask === undefined ||
            typeof candidate.account.mask === "string"
          ))) ||
      typeof candidate.isPending !== "boolean"
    ) {
      throw new Error("invalid bridge transaction response");
    }
    const amountMinor = Math.round(candidate.amount * 100);
    if (
      !Number.isSafeInteger(amountMinor) ||
      Math.abs(amountMinor) > 100_000_000_000
    ) {
      throw new Error("invalid bridge transaction response");
    }
    const displayName = candidate.account.displayName;
    const mask = candidate.account.mask;
    return {
      transactionRef: candidate.id,
      occurredOn: candidate.date,
      amountMinor,
      merchantName: candidate.merchant.name,
      payee: candidate.merchant.name,
      statementDescriptors: parseBridgeStatementDescriptors(candidate.statementDescriptors),
      accountRef: candidate.account.id,
      accountDisplayName:
        typeof displayName === "string" && validDisplay(displayName, 120)
          ? displayName
          : "Unavailable",
      accountLastFour:
        typeof mask === "string" && /^[0-9]{4}$/.test(mask) ? mask : null,
      pending: candidate.isPending,
    };
  });
  return {
    transactions,
    total: value.total as number,
    incomplete:
      (value.total as number) > transactions.length ||
      value.page.nextCursor !== null,
    sourceAsOf: normalizedSourceAsOf || "1970-01-01T00:00:00.000Z",
  };
}

function parseBridgeStatementDescriptors(value: unknown): { text: string }[] {
  if (!Array.isArray(value) || value.length > 2) return [];
  const descriptors: { text: string }[] = [];
  for (const descriptor of value) {
    if (
      !plainObject(descriptor) ||
      typeof descriptor.text !== "string" ||
      new TextEncoder().encode(descriptor.text).byteLength > 2_048
    ) {
      return [];
    }
    descriptors.push({ text: descriptor.text });
  }
  return descriptors;
}

function shiftDate(value: string, days: number): string {
  const shifted =
    Date.parse(`${value}T00:00:00Z`) + days * 24 * 60 * 60 * 1_000;
  const minimum = Date.parse(`${MIN_CALENDAR_DATE}T00:00:00Z`);
  const maximum = Date.parse(`${MAX_CALENDAR_DATE}T00:00:00Z`);
  if (shifted <= minimum) return MIN_CALENDAR_DATE;
  if (shifted >= maximum) return MAX_CALENDAR_DATE;
  return new Date(shifted).toISOString().slice(0, 10);
}

function minorToMoney(value: number): string {
  return (value / 100).toFixed(2);
}

function validReference(value: string): boolean {
  return (
    value.length >= 1 &&
    value.length <= 160 &&
    /^[A-Za-z0-9][A-Za-z0-9._:-]*$/.test(value)
  );
}

function validCalendarDate(value: string): boolean {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const parsed = new Date(`${value}T00:00:00Z`);
  return (
    !Number.isNaN(parsed.getTime()) &&
    parsed.toISOString().slice(0, 10) === value
  );
}

function normalizeUtcTimestamp(value: unknown): string {
  if (typeof value !== "string") return "";
  const parsed = new Date(value);
  if (
    !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$/.test(value) ||
    Number.isNaN(parsed.getTime())
  ) {
    return "";
  }
  return parsed.toISOString();
}

function validDisplay(value: string, maximum: number): boolean {
  return (
    value === value.trim() &&
    value.length >= 1 &&
    value.length <= maximum &&
    !/[\u0000-\u001f\u007f-\u009f]/.test(value)
  );
}

function plainObject(value: unknown): value is Record<string, unknown> {
  return (
    value !== null &&
    typeof value === "object" &&
    !Array.isArray(value) &&
    Object.getPrototypeOf(value) === Object.prototype
  );
}

function invalidSourceResponse(): NextResponse {
  return gatewayError(
    502,
    "invalid_bill_match_source_response",
    "Transaction source returned an invalid response"
  );
}

function sourceUnavailable(): NextResponse {
  return gatewayError(
    503,
    "bill_match_source_unavailable",
    "Transaction source is unavailable"
  );
}

function queryTooBroad(): NextResponse {
  return gatewayError(
    422,
    "bill_match_query_too_broad",
    "Bill match lookup must be narrowed"
  );
}

function searchLimitExceeded(): NextResponse {
  return gatewayError(
    422,
    "bill_match_search_limit_exceeded",
    "Bill match search exceeded the bounded retrieval limit"
  );
}

function currencyMismatch(): NextResponse {
  return gatewayError(
    422,
    "bill_currency_mismatch",
    "Bill currency does not match the configured household currency"
  );
}

function gatewayError(
  status: number,
  code: string,
  message: string
): NextResponse {
  return NextResponse.json(
    { error: { code, message } },
    { status, headers: { "Cache-Control": "no-store" } }
  );
}
