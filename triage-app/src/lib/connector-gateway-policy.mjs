import { createHash, timingSafeEqual } from "node:crypto";

export const CONNECTOR_GATEWAY_BASE = "/api/connector/v1";
export const MAX_CONNECTOR_REQUEST_BODY_BYTES = 1_024;
export const MAX_CHECK_WRITEBACK_BODY_BYTES = 2_800_000;
export const MAX_CONNECTOR_RESPONSE_BYTES = 8 * 1_024 * 1_024;

const noQueryRoutes = new Map([
  ["contract", "GET"],
  ["health", "GET"],
  ["accounts", "GET"],
  ["category-groups", "GET"],
  ["categories", "GET"],
  ["recurring", "GET"],
  ["budgets", "GET"],
]);
const transactionQueryParameters = new Set([
  "start_date",
  "end_date",
  "account_id",
  "category_id",
  "merchant_query",
  "tag_id",
  "min_amount",
  "max_amount",
  "is_pending",
  "is_recurring",
  "needs_review",
  "limit",
  "cursor",
]);
const transactionSingletonParameters = new Set(
  [...transactionQueryParameters].filter((name) => name !== "tag_id")
);
const moneyPattern = /^-?(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,2})?$/;
const integerPattern = /^(?:0|[1-9][0-9]*)$/;
const datePattern = /^(\d{4})-(\d{2})-(\d{2})$/;
const cursorPattern = /^[A-Za-z0-9_+/=-]+$/;

const reject = (status, code, message) => ({
  allowed: false,
  status,
  error: { code, message },
});

export function authenticateConnectorRequest(authorization, configuredToken) {
  if (!configuredToken || configuredToken.length < 32) {
    return reject(
      503,
      "connector_auth_not_configured",
      "Connector gateway authentication is not configured"
    );
  }
  if (!authorization) {
    return reject(
      401,
      "connector_auth_required",
      "A bearer credential is required"
    );
  }
  const prefix = "Bearer ";
  if (!authorization.startsWith(prefix)) {
    return reject(
      401,
      "connector_auth_invalid",
      "Service credential is invalid"
    );
  }
  const candidate = authorization.slice(prefix.length);
  if (!candidate || /\s/.test(candidate) || !safeEqual(candidate, configuredToken)) {
    return reject(
      401,
      "connector_auth_invalid",
      "Service credential is invalid"
    );
  }
  return { allowed: true, token: configuredToken };
}

export function isBrowserConnectorRequest(headers) {
  return headers.has("origin") || headers.has("sec-fetch-site");
}

export function evaluateConnectorRequest(method, segments, searchParams) {
  const path = Array.isArray(segments) ? segments.join("/") : "";
  if (Array.isArray(segments) && segments[0] === "check-writebacks") {
    if ([...searchParams.keys()].length > 0) return queryNotAccepted();
    const ref = segments[2];
    if (!ref || !/^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/.test(ref)) {
      return reject(404, "connector_route_not_available", "This operation is not available through the connector gateway");
    }
    if (segments.length === 3 && segments[1] === "transactions") {
      if (method !== "GET") return methodNotAllowed();
      return { allowed: true, target: "check-writeback", upstreamPath: `/check-writebacks/transactions/${encodeURIComponent(ref)}`, acceptsBody: false, kind: "snapshot" };
    }
    if (segments[1] === "operations" && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(ref)) {
      if (segments.length === 3 && (method === "GET" || method === "POST")) {
        return { allowed: true, target: "check-writeback", upstreamPath: `/check-writebacks/operations/${ref}`, acceptsBody: method === "POST", kind: method === "POST" ? "write" : "status" };
      }
      if (segments.length === 4 && segments[3] === "reconcile" && method === "POST") {
        return { allowed: true, target: "check-writeback", upstreamPath: `/check-writebacks/operations/${ref}/reconcile`, acceptsBody: true, kind: "reconcile" };
      }
      return methodNotAllowed();
    }
    return reject(404, "connector_route_not_available", "This operation is not available through the connector gateway");
  }
  if (path === "bill-matches") {
    if (method !== "POST" && method !== "GET") return methodNotAllowed();
    if ([...searchParams.keys()].length > 0) return queryNotAccepted();
    if (method === "GET") {
      return { allowed: true, target: "bill-match-capabilities", acceptsBody: false, upstreamPath: "/bill-matches" };
    }
    return {
      allowed: true,
      target: "bill-match",
      acceptsBody: true,
      upstreamPath: "/bill-matches",
    };
  }
  if (path === "tags") {
    if (method !== "GET" && method !== "POST") return methodNotAllowed();
    if ([...searchParams.keys()].length > 0) return queryNotAccepted();
    return allowed("/tags", method === "POST");
  }
  const fixedMethod = noQueryRoutes.get(path);
  if (fixedMethod) {
    if (method !== fixedMethod) return methodNotAllowed();
    if ([...searchParams.keys()].length > 0) return queryNotAccepted();
    return allowed(`/${path}`, false);
  }

  if (
    Array.isArray(segments) &&
    (segments.length === 1 || segments.length === 2) &&
    segments[0] === "document-expectation-signals"
  ) {
    if (method !== "GET") return methodNotAllowed();
    if (segments.length === 1) {
      if ([...searchParams.keys()].length > 0) return queryNotAccepted();
    } else if (
      [...searchParams.keys()].some((key) => key !== "connectorRef") ||
      searchParams.getAll("connectorRef").length !== 1
    ) {
      return reject(
        422,
        "invalid_query",
        "Replay requires exactly one connectorRef parameter"
      );
    }
    return financeInsightAllowed();
  }

  if (
    Array.isArray(segments) &&
    segments.length === 2 &&
    segments[0] === "payee-patterns"
  ) {
    if (method !== "GET") return methodNotAllowed();
    if (
      [...searchParams.keys()].some((key) => key !== "connectorRef") ||
      searchParams.getAll("connectorRef").length !== 1
    ) {
      return reject(
        422,
        "invalid_query",
        "Replay requires exactly one connectorRef parameter"
      );
    }
    return financeInsightAllowed();
  }

  if (path === "sync") {
    if (method !== "POST") return methodNotAllowed();
    const keys = [...searchParams.keys()];
    if (
      keys.some((key) => key !== "days") ||
      searchParams.getAll("days").length > 1
    ) {
      return reject(422, "invalid_query", "Only one days parameter is accepted");
    }
    const rawDays = searchParams.get("days") ?? "90";
    if (!integerPattern.test(rawDays)) {
      return invalidSyncDays();
    }
    const days = Number(rawDays);
    if (days < 1 || days > 365) return invalidSyncDays();
    return allowed(`/sync?days=${days}`, false);
  }

  if (path === "transactions") {
    if (method !== "GET") return methodNotAllowed();
    return evaluateTransactionQuery(searchParams);
  }

  const transactionRoute = matchTransactionRoute(segments);
  if (transactionRoute) {
    const { transactionId, operation } = transactionRoute;
    if (
      operation === "category" ||
      operation === "merchant" ||
      operation === "review" ||
      operation === "tags"
    ) {
      if (method !== "PATCH") return methodNotAllowed();
    } else if (method !== "GET") {
      return methodNotAllowed();
    }
    if ([...searchParams.keys()].length > 0) return queryNotAccepted();
    const suffix = operation === "detail" ? "" : `/${operation}`;
    return allowed(
      `/transactions/${encodeURIComponent(transactionId)}${suffix}`,
      operation === "category" ||
        operation === "merchant" ||
        operation === "review" ||
        operation === "tags"
    );
  }

  return reject(
    404,
    "connector_route_not_available",
    "This operation is not available through the connector gateway"
  );
}

export function parseCheckWritebackMutation(value, kind) {
  const invalid = () => reject(400, "invalid_request", "Check write-back body is invalid");
  if (!plainObject(value) || value.contractVersion !== "1.0") return invalid();
  if (kind === "reconcile") {
    if (Object.keys(value).length !== 3 || value.confirmed !== true ||
        !["attached", "not_attached", "applied", "not_applied"].includes(value.outcome)) return invalid();
    return { allowed: true, body: JSON.stringify(value) };
  }
  if (kind !== "write" || Object.keys(value).length !== 4 ||
      typeof value.transactionRef !== "string" ||
      !/^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/.test(value.transactionRef) ||
      typeof value.snapshotToken !== "string" || !/^[a-f0-9]{64}$/.test(value.snapshotToken) ||
      !plainObject(value.action) || value.action.confirmed !== true) return invalid();
  const action = value.action;
  if (action.type === "payee") {
    if (Object.keys(action).length !== 3 || typeof action.merchantName !== "string" ||
        !action.merchantName.trim() || action.merchantName.length > 120 ||
        hasControlCharacter(action.merchantName)) return invalid();
  } else if (action.type === "attachment") {
    if (Object.keys(action).length !== 4 ||
        !["application/pdf", "image/png", "image/jpeg"].includes(action.contentType) ||
        typeof action.contentBase64 !== "string" || action.contentBase64.length > 2_796_204 ||
        action.contentBase64.length % 4 !== 0 ||
        !/^[A-Za-z0-9+/]+={0,2}$/.test(action.contentBase64) ||
        !action.contentBase64.length ||
        Buffer.byteLength(action.contentBase64, "base64") > 2 * 1024 * 1024) return invalid();
  } else return invalid();
  return { allowed: true, body: JSON.stringify(value) };
}

export function parseCategoryMutation(value) {
  if (
    !value ||
    typeof value !== "object" ||
    Array.isArray(value) ||
    Object.getPrototypeOf(value) !== Object.prototype
  ) {
    return reject(400, "invalid_request", "Category update body is invalid");
  }
  const keys = Object.keys(value);
  if (keys.length !== 1 || keys[0] !== "categoryId") {
    return reject(400, "invalid_request", "Category update body is invalid");
  }
  const categoryId = normalizeId(value.categoryId);
  if (!categoryId) {
    return reject(400, "invalid_request", "categoryId is invalid");
  }
  return {
    allowed: true,
    body: JSON.stringify({ categoryId }),
  };
}

export function parseMerchantMutation(value) {
  if (
    !value ||
    typeof value !== "object" ||
    Array.isArray(value) ||
    Object.getPrototypeOf(value) !== Object.prototype
  ) {
    return reject(400, "invalid_request", "Merchant update body is invalid");
  }
  const keys = Object.keys(value);
  if (keys.length !== 1 || keys[0] !== "merchantName") {
    return reject(400, "invalid_request", "Merchant update body is invalid");
  }
  if (typeof value.merchantName !== "string") {
    return reject(400, "invalid_request", "merchantName is invalid");
  }
  const merchantName = value.merchantName.trim().replace(/\s+/g, " ");
  if (
    !merchantName ||
    merchantName.length > 120 ||
    hasControlCharacter(merchantName)
  ) {
    return reject(400, "invalid_request", "merchantName is invalid");
  }
  return {
    allowed: true,
    body: JSON.stringify({ merchantName }),
  };
}

export function parseReviewMutation(value) {
  if (
    !value ||
    typeof value !== "object" ||
    Array.isArray(value) ||
    Object.getPrototypeOf(value) !== Object.prototype ||
    Object.keys(value).length !== 1 ||
    value.reviewed !== true
  ) {
    return reject(400, "invalid_request", "Review update body is invalid");
  }
  return {
    allowed: true,
    body: '{"reviewed":true}',
  };
}

export function parseTagCreateMutation(value) {
  if (!plainObject(value) || Object.keys(value).length !== 2) {
    return reject(400, "invalid_request", "Tag creation body is invalid");
  }
  if (typeof value.name !== "string" || typeof value.color !== "string") {
    return reject(400, "invalid_request", "Tag creation body is invalid");
  }
  const name = value.name.trim().replace(/\s+/g, " ");
  if (
    !name ||
    name.length > 80 ||
    hasControlCharacter(name) ||
    !/^#[0-9A-Fa-f]{6}$/.test(value.color)
  ) {
    return reject(400, "invalid_request", "Tag creation body is invalid");
  }
  return {
    allowed: true,
    body: JSON.stringify({ name, color: value.color }),
  };
}

export function parseTagMutation(value) {
  if (
    !plainObject(value) ||
    Object.keys(value).length !== 2 ||
    !Array.isArray(value.tagIds) ||
    !Array.isArray(value.expectedTagIds)
  ) {
    return reject(400, "invalid_request", "Tag update body is invalid");
  }
  const tagIds = normalizeUniqueIds(value.tagIds);
  const expectedTagIds = normalizeUniqueIds(value.expectedTagIds);
  if (tagIds === null || expectedTagIds === null) {
    return reject(400, "invalid_request", "Tag update body is invalid");
  }
  return {
    allowed: true,
    body: JSON.stringify({ tagIds, expectedTagIds }),
  };
}

export function resolveConnectorBridgeUrl(rawUrl) {
  let baseUrl;
  try {
    baseUrl = new URL(rawUrl || "");
  } catch {
    return { configured: false };
  }
  if (
    !["http:", "https:"].includes(baseUrl.protocol) ||
    baseUrl.username ||
    baseUrl.password ||
    baseUrl.search ||
    baseUrl.hash ||
    (baseUrl.pathname !== "/" && baseUrl.pathname !== "")
  ) {
    return { configured: false };
  }
  return { configured: true, baseUrl };
}

function evaluateTransactionQuery(searchParams) {
  const pairs = [...searchParams.entries()];
  if (pairs.length > 32) {
    return reject(422, "invalid_query", "Too many query parameters");
  }
  const unknown = [...new Set(pairs.map(([name]) => name))].filter(
    (name) => !transactionQueryParameters.has(name)
  );
  if (unknown.length > 0) {
    return reject(422, "invalid_query", "Query parameter is not accepted");
  }
  for (const name of transactionSingletonParameters) {
    if (searchParams.getAll(name).length > 1) {
      return reject(422, "invalid_query", `${name} may be provided only once`);
    }
  }

  const output = new URLSearchParams();
  const startDate = optionalDate(searchParams.get("start_date"));
  const endDate = optionalDate(searchParams.get("end_date"));
  if (startDate === false || endDate === false) return invalidQuery();
  if (startDate && endDate) {
    const inclusiveDays = Math.floor((endDate.time - startDate.time) / 86_400_000) + 1;
    if (inclusiveDays < 1 || inclusiveDays > 366) {
      return reject(422, "invalid_query", "Transaction date range is invalid");
    }
  }
  appendIfPresent(output, "start_date", startDate?.text);
  appendIfPresent(output, "end_date", endDate?.text);

  for (const name of ["account_id", "category_id"]) {
    const raw = searchParams.get(name);
    if (raw !== null) {
      const normalized = normalizeId(raw);
      if (!normalized) return invalidQuery();
      output.set(name, normalized);
    }
  }

  const rawMerchant = searchParams.get("merchant_query");
  if (rawMerchant !== null) {
    const merchant = rawMerchant.trim().replace(/\s+/g, " ");
    if (!merchant || merchant.length > 120 || hasControlCharacter(merchant)) {
      return invalidQuery();
    }
    output.set("merchant_query", merchant);
  }

  const rawTags = searchParams.getAll("tag_id");
  if (rawTags.length > 20) return invalidQuery();
  const tags = [];
  for (const rawTag of rawTags) {
    const tag = normalizeId(rawTag);
    if (!tag) return invalidQuery();
    if (!tags.includes(tag)) tags.push(tag);
  }
  for (const tag of tags) output.append("tag_id", tag);

  const minAmount = optionalMoney(searchParams.get("min_amount"));
  const maxAmount = optionalMoney(searchParams.get("max_amount"));
  if (minAmount === false || maxAmount === false) return invalidQuery();
  if (minAmount !== null && maxAmount !== null && minAmount > maxAmount) {
    return invalidQuery();
  }
  appendIfPresent(output, "min_amount", searchParams.get("min_amount"));
  appendIfPresent(output, "max_amount", searchParams.get("max_amount"));

  for (const name of ["is_pending", "is_recurring", "needs_review"]) {
    const value = searchParams.get(name);
    if (value !== null) {
      if (value !== "true" && value !== "false") return invalidQuery();
      output.set(name, value);
    }
  }

  const rawLimit = searchParams.get("limit");
  if (rawLimit !== null) {
    if (!integerPattern.test(rawLimit)) return invalidQuery();
    const limit = Number(rawLimit);
    if (limit < 1 || limit > 500) return invalidQuery();
    output.set("limit", String(limit));
  }

  const cursor = searchParams.get("cursor");
  if (cursor !== null) {
    if (
      cursor.length < 1 ||
      cursor.length > 128 ||
      !cursorPattern.test(cursor) ||
      hasControlCharacter(cursor)
    ) {
      return invalidQuery();
    }
    output.set("cursor", cursor);
  }

  const query = output.toString();
  return allowed(`/transactions${query ? `?${query}` : ""}`, false);
}

function matchTransactionRoute(segments) {
  if (!Array.isArray(segments) || segments[0] !== "transactions") return null;
  if (segments.length < 2 || segments.length > 3) return null;
  const transactionId = normalizeId(segments[1]);
  if (!transactionId || transactionId !== segments[1]) return null;
  if (segments.length === 2) {
    return { transactionId, operation: "detail" };
  }
  if (
    segments[2] === "splits" ||
    segments[2] === "category" ||
    segments[2] === "merchant" ||
    segments[2] === "review" ||
    segments[2] === "tags"
  ) {
    return { transactionId, operation: segments[2] };
  }
  return null;
}

function plainObject(value) {
  return (
    value &&
    typeof value === "object" &&
    !Array.isArray(value) &&
    Object.getPrototypeOf(value) === Object.prototype
  );
}

function normalizeUniqueIds(values) {
  if (values.length > 16) return null;
  const normalized = [];
  for (const value of values) {
    const id = normalizeId(value);
    if (!id || id !== value || normalized.includes(id)) return null;
    normalized.push(id);
  }
  return normalized;
}

function normalizeId(value) {
  if (typeof value !== "string") return null;
  const normalized = value.trim();
  if (
    !normalized ||
    normalized.length > 512 ||
    hasControlCharacter(normalized)
  ) {
    return null;
  }
  return normalized;
}

function optionalDate(value) {
  if (value === null) return null;
  const match = datePattern.exec(value);
  if (!match) return false;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  if (year < 1) return false;
  const parsed = new Date(0);
  parsed.setUTCHours(0, 0, 0, 0);
  parsed.setUTCFullYear(year, month - 1, day);
  if (
    parsed.getUTCFullYear() !== year ||
    parsed.getUTCMonth() !== month - 1 ||
    parsed.getUTCDate() !== day
  ) {
    return false;
  }
  return { text: value, time: parsed.getTime() };
}

function optionalMoney(value) {
  if (value === null) return null;
  if (!moneyPattern.test(value)) return false;
  const amount = Number(value);
  if (!Number.isFinite(amount) || Math.abs(amount) > 999_999_999.99) return false;
  return amount;
}

function safeEqual(left, right) {
  const leftDigest = createHash("sha256").update(left, "utf8").digest();
  const rightDigest = createHash("sha256").update(right, "utf8").digest();
  return timingSafeEqual(leftDigest, rightDigest);
}

function hasControlCharacter(value) {
  return /[\u0000-\u001f\u007f]/.test(value);
}

function appendIfPresent(searchParams, name, value) {
  if (value !== null && value !== undefined) searchParams.set(name, value);
}

function allowed(upstreamPath, acceptsBody) {
  return { allowed: true, target: "bridge", upstreamPath, acceptsBody };
}

function financeInsightAllowed() {
  return { allowed: true, target: "finance-insight", acceptsBody: false };
}

function methodNotAllowed() {
  return reject(405, "method_not_allowed", "Method not allowed for this operation");
}

function queryNotAccepted() {
  return reject(422, "invalid_query", "Query parameters are not accepted for this operation");
}

function invalidQuery() {
  return reject(422, "invalid_query", "Transaction query is invalid");
}

function invalidSyncDays() {
  return reject(422, "invalid_query", "Sync days must be an integer from 1 through 365");
}
