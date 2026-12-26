import { NextRequest, NextResponse } from "next/server";
import {
  authenticateConnectorRequest,
  evaluateConnectorRequest,
  isBrowserConnectorRequest,
  MAX_CHECK_WRITEBACK_BODY_BYTES,
  MAX_CONNECTOR_REQUEST_BODY_BYTES,
  MAX_CONNECTOR_RESPONSE_BYTES,
  parseCategoryMutation,
  parseCheckWritebackMutation,
  parseMerchantMutation,
  parseReviewMutation,
  parseTagCreateMutation,
  parseTagMutation,
  resolveConnectorBridgeUrl,
} from "@/lib/connector-gateway-policy.mjs";
import {
  composeConnectorHealth,
  MONARCH_CONTRACT_VERSION,
} from "@/lib/connector-health.mjs";
import { financeInsightJson, handleFinanceInsightError } from "@/lib/finance-insight-http";
import {
  readDocumentExpectationSignalsV1,
  readPayeePatternsV1,
} from "@/lib/finance-insight-service";
import { matchBillToTransactionsV1 } from "@/lib/bill-match-service";
import { loadAccountCatalogServer } from "@/lib/account-catalog-server";
import { resolveHomelabPolicyActor } from "@/lib/homelab-identity";
import { getPolicyRuntime } from "@/lib/policy-runtime";

const BRIDGE_TIMEOUT_MS = 30_000;
const FORWARDED_RESPONSE_HEADERS = [
  "cache-control",
  "content-type",
  "retry-after",
  "x-monarch-contract-version",
] as const;

type ConnectorRouteContext = RouteContext<"/api/connector/v1/[...path]">;

function jsonError(status: number, code: string, message: string) {
  return NextResponse.json(
    { error: { code, message } },
    { status, headers: { "Cache-Control": "no-store" } }
  );
}

function connectorHealthJson(
  body:
    | {
        contractVersion: "1.1";
        status: "ok" | "degraded";
        mode: "demo" | "live";
        reachable: boolean;
        authenticated: boolean;
        authState: "unauthenticated" | "connected" | "expired" | "degraded";
      }
    | { contractVersion: "1.1"; error: { code: string; message: string } },
  status: number
) {
  return NextResponse.json(body, {
    status,
    headers: {
      "Cache-Control": "no-store",
      "X-Monarch-Contract-Version": MONARCH_CONTRACT_VERSION,
    },
  });
}

async function readBoundedBody(request: NextRequest, maximumBytes: number) {
  const contentLength = request.headers.get("content-length");
  if (contentLength) {
    const parsedLength = Number(contentLength);
    if (!Number.isSafeInteger(parsedLength) || parsedLength < 0) {
      return { error: jsonError(400, "invalid_request", "Content-Length is invalid") };
    }
    if (parsedLength > maximumBytes) {
      return {
        error: jsonError(413, "payload_too_large", "Request payload is too large"),
      };
    }
  }

  const reader = request.body?.getReader();
  if (!reader) return { bytes: new Uint8Array() };
  const chunks: Uint8Array[] = [];
  let size = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > maximumBytes) {
      await reader.cancel().catch(() => undefined);
      return {
        error: jsonError(413, "payload_too_large", "Request payload is too large"),
      };
    }
    chunks.push(value);
  }
  const bytes = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return { bytes };
}

async function readBoundedResponse(response: Response) {
  const contentLength = response.headers.get("content-length");
  if (contentLength) {
    const parsedLength = Number(contentLength);
    if (
      !Number.isSafeInteger(parsedLength) ||
      parsedLength < 0 ||
      parsedLength > MAX_CONNECTOR_RESPONSE_BYTES
    ) {
      await response.body?.cancel().catch(() => undefined);
      return null;
    }
  }

  const reader = response.body?.getReader();
  if (!reader) return null;
  const chunks: Uint8Array[] = [];
  let size = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > MAX_CONNECTOR_RESPONSE_BYTES) {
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
  return bytes;
}

async function checkWritebackAccountEligible(accountRef: unknown): Promise<boolean | null> {
  if (typeof accountRef !== "string") return null;
  try {
    const actor = resolveHomelabPolicyActor();
    const [accounts, policy] = await Promise.all([
      loadAccountCatalogServer(),
      getPolicyRuntime().policyService.getPolicy(actor, actor.householdId),
    ]);
    return accounts.some((account) => account.accountRef === accountRef) &&
      !(policy?.billMatchExcludedAccountRefs ?? []).includes(accountRef);
  } catch {
    return null;
  }
}

async function preflightWritebackAccount(
  transactionRef: string,
  baseUrl: URL,
  token: string,
): Promise<NextResponse | null> {
  try {
    const response = await fetch(
      new URL(`/check-writebacks/transactions/${encodeURIComponent(transactionRef)}`, baseUrl),
      { headers: { Authorization: `Bearer ${token}` }, cache: "no-store", redirect: "error", signal: AbortSignal.timeout(BRIDGE_TIMEOUT_MS) }
    );
    if (!response.ok) {
      await response.body?.cancel();
      return jsonError(409, "writeback_preflight_failed", "Transaction could not be checked for write-back");
    }
    const bytes = await readBoundedResponse(response);
    if (!bytes) return jsonError(502, "invalid_bridge_response", "Bridge returned an invalid response");
    const snapshot: unknown = JSON.parse(new TextDecoder().decode(bytes));
    if (typeof snapshot !== "object" || snapshot === null || Array.isArray(snapshot) ||
        !("accountRef" in snapshot) || !("transactionRef" in snapshot) ||
        snapshot.transactionRef !== transactionRef) {
      return jsonError(502, "invalid_bridge_response", "Bridge returned an invalid response");
    }
    const eligible = await checkWritebackAccountEligible(snapshot.accountRef);
    if (eligible === null) return jsonError(503, "bill_match_configuration_unavailable", "Bill matching configuration is unavailable");
    if (!eligible) return jsonError(403, "writeback_account_ineligible", "Transaction account is not eligible for write-back");
    return null;
  } catch {
    return jsonError(502, "bridge_unavailable", "Bridge unavailable");
  }
}

async function checkWritebackReplay(
  upstreamPath: string,
  operationId: string,
  baseUrl: URL,
  token: string,
): Promise<boolean | NextResponse> {
  try {
    const response = await fetch(new URL(upstreamPath, baseUrl), {
      headers: { Authorization: `Bearer ${token}` },
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(BRIDGE_TIMEOUT_MS),
    });
    if (response.status === 404) {
      await response.body?.cancel();
      return false;
    }
    if (!response.ok) {
      await response.body?.cancel();
      return jsonError(502, "bridge_unavailable", "Bridge unavailable");
    }
    const bytes = await readBoundedResponse(response);
    if (!bytes) return jsonError(502, "invalid_bridge_response", "Bridge returned an invalid response");
    const operation: unknown = JSON.parse(new TextDecoder().decode(bytes));
    if (typeof operation !== "object" || operation === null || Array.isArray(operation) ||
        !("contractVersion" in operation) || operation.contractVersion !== "1.0" ||
        !("operationId" in operation) || operation.operationId !== operationId) {
      return jsonError(502, "invalid_bridge_response", "Bridge returned an invalid response");
    }
    return response.headers.get("x-check-replay-only-supported") === "1";
  } catch {
    return jsonError(502, "bridge_unavailable", "Bridge unavailable");
  }
}

async function proxyConnectorRequest(
  request: NextRequest,
  context: ConnectorRouteContext
) {
  const authentication = authenticateConnectorRequest(
    request.headers.get("authorization"),
    process.env.BRIDGE_API_TOKEN
  );
  if (!authentication.allowed) {
    return jsonError(
      authentication.status,
      authentication.error.code,
      authentication.error.message
    );
  }

  if (isBrowserConnectorRequest(request.headers)) {
    return jsonError(
      403,
      "browser_request_rejected",
      "Browser requests are not accepted by the connector gateway"
    );
  }

  const { path } = await context.params;
  const policy = evaluateConnectorRequest(
    request.method,
    path,
    request.nextUrl.searchParams
  );
  if (!policy.allowed) {
    return jsonError(policy.status, policy.error.code, policy.error.message);
  }

  let body: string | undefined;
  let parsedBody: unknown;
  if (policy.acceptsBody) {
    const contentType = request.headers
      .get("content-type")
      ?.split(";")[0]
      ?.trim()
      .toLowerCase();
    if (contentType !== "application/json") {
      return jsonError(
        415,
        "unsupported_media_type",
        "This operation requires application/json"
      );
    }
    let boundedBody: Awaited<ReturnType<typeof readBoundedBody>>;
    try {
      boundedBody = await readBoundedBody(
        request,
        policy.target === "bill-match" ? 32 * 1024 :
          policy.target === "check-writeback" ? MAX_CHECK_WRITEBACK_BODY_BYTES : MAX_CONNECTOR_REQUEST_BODY_BYTES
      );
    } catch {
      return jsonError(400, "invalid_request", "Request body could not be read");
    }
    if (boundedBody.error) return boundedBody.error;
    let parsed: unknown;
    try {
      parsed = JSON.parse(new TextDecoder().decode(boundedBody.bytes));
    } catch {
      if (boundedBody.bytes.byteLength > MAX_CONNECTOR_REQUEST_BODY_BYTES) {
        return jsonError(413, "payload_too_large", "Request payload is too large");
      }
      return jsonError(400, "invalid_request", "Request body is invalid JSON");
    }
    if (
      boundedBody.bytes.byteLength > MAX_CONNECTOR_REQUEST_BODY_BYTES &&
      !(policy.target === "check-writeback" ||
        (policy.target === "bill-match" && typeof parsed === "object" && parsed !== null &&
        "contractVersion" in parsed && (parsed.contractVersion === "3.0" || parsed.contractVersion === "4.0")))
    ) {
      return jsonError(413, "payload_too_large", "Request payload is too large");
    }
    parsedBody = parsed;
    const mutation =
      policy.target === "check-writeback"
        ? parseCheckWritebackMutation(parsed, policy.kind)
        : policy.target === "bill-match"
        ? { allowed: true as const, body: JSON.stringify(parsed) }
        : policy.upstreamPath === "/tags"
        ? parseTagCreateMutation(parsed)
        : policy.upstreamPath.endsWith("/tags")
          ? parseTagMutation(parsed)
          : policy.upstreamPath.endsWith("/merchant")
            ? parseMerchantMutation(parsed)
            : policy.upstreamPath.endsWith("/review")
              ? parseReviewMutation(parsed)
              : parseCategoryMutation(parsed);
    if (!mutation.allowed) {
      return jsonError(
        mutation.status,
        mutation.error.code,
        mutation.error.message
      );
    }
    body = mutation.body;
  } else if (request.body || request.headers.has("content-length")) {
    const boundedBody = await readBoundedBody(
      request,
      MAX_CONNECTOR_REQUEST_BODY_BYTES
    ).catch(() => ({
      error: jsonError(400, "invalid_request", "Request body could not be read"),
    }));
    if (boundedBody.error) return boundedBody.error;
    if (boundedBody.bytes.byteLength > 0) {
      return jsonError(
        400,
        "invalid_request",
        "This connector operation does not accept a body"
      );
    }
  }

  if (policy.target === "bill-match-capabilities") {
    return financeInsightJson({ contractVersion: "1.0", billMatchVersions: ["1.0", "2.0", "3.0", "4.0"], unmappedSearchSupported: true });
  }

  if (policy.target === "finance-insight") {
    try {
      if (path[0] === "payee-patterns") {
        return await readPayeePatternsV1(
          path[1],
          request.nextUrl.searchParams
        );
      }
      return await readDocumentExpectationSignalsV1(
        path[1],
        request.nextUrl.searchParams
      );
    } catch (error) {
      return handleFinanceInsightError(error);
    }
  }

  const bridge = resolveConnectorBridgeUrl(process.env.BRIDGE_URL);
  if (!bridge.configured) {
    return jsonError(
      503,
      "connector_gateway_misconfigured",
      "Connector gateway is not configured"
    );
  }

  if (policy.target === "bill-match") {
    try {
      return await matchBillToTransactionsV1(
        parsedBody,
        bridge.baseUrl,
        authentication.token
      );
    } catch (error) {
      return handleFinanceInsightError(error);
    }
  }

  let replayOnly = false;
  if (policy.target === "check-writeback" && policy.kind === "write") {
    if (typeof parsedBody !== "object" || parsedBody === null ||
        !("transactionRef" in parsedBody) || typeof parsedBody.transactionRef !== "string") {
      return jsonError(400, "invalid_request", "Check write-back body is invalid");
    }
    const replay = await checkWritebackReplay(policy.upstreamPath, path[2], bridge.baseUrl, authentication.token);
    if (replay instanceof NextResponse) return replay;
    replayOnly = replay;
    if (!replayOnly) {
      const error = await preflightWritebackAccount(parsedBody.transactionRef, bridge.baseUrl, authentication.token);
      if (error) return error;
    }
  }

  if (policy.upstreamPath === "/health") {
    const health = await composeConnectorHealth({
      baseUrl: bridge.baseUrl,
      token: authentication.token,
    });
    if (!health.ok) {
      return connectorHealthJson(
        {
          contractVersion: MONARCH_CONTRACT_VERSION,
          error: health.error,
        },
        health.status
      );
    }
    return connectorHealthJson(health.body, 200);
  }

  const headers = new Headers({
    Accept: "application/json",
    Authorization: `Bearer ${authentication.token}`,
  });
  if (body !== undefined) headers.set("Content-Type", "application/json");
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), BRIDGE_TIMEOUT_MS);
  const ambiguousWriteback = policy.target === "check-writeback" &&
    (policy.kind === "write" || policy.kind === "reconcile");
  const invalidBridgeResponse = () => ambiguousWriteback
    ? jsonError(502, "writeback_outcome_unknown", "Check operation status before taking further action")
    : jsonError(502, "invalid_bridge_response", "Bridge returned an invalid response");

  try {
    const upstreamPath = replayOnly ? `${policy.upstreamPath}/replay` : policy.upstreamPath;
    const response = await fetch(new URL(upstreamPath, bridge.baseUrl), {
      method: request.method,
      headers,
      body,
      cache: "no-store",
      redirect: "error",
      signal: controller.signal,
    });
    const contentType = response.headers.get("content-type")?.toLowerCase() || "";
    if (!contentType.includes("application/json")) {
      await response.body?.cancel().catch(() => undefined);
      return invalidBridgeResponse();
    }
    const responseBody = await readBoundedResponse(response);
    if (!responseBody) {
      return invalidBridgeResponse();
    }
    try {
      const parsed: unknown = JSON.parse(new TextDecoder().decode(responseBody));
      if (policy.target === "check-writeback" && policy.kind === "snapshot" && response.ok) {
        if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed) ||
            !("accountRef" in parsed) || !("transactionRef" in parsed) || parsed.transactionRef !== path[2]) {
          return jsonError(502, "invalid_bridge_response", "Bridge returned an invalid response");
        }
        const eligible = await checkWritebackAccountEligible(parsed.accountRef);
        if (eligible === null) return jsonError(503, "bill_match_configuration_unavailable", "Bill matching configuration is unavailable");
        if (!eligible) return jsonError(403, "writeback_account_ineligible", "Transaction account is not eligible for write-back");
      }
    } catch {
      return invalidBridgeResponse();
    }
    const responseHeaders = new Headers();
    for (const name of FORWARDED_RESPONSE_HEADERS) {
      const value = response.headers.get(name);
      if (value) responseHeaders.set(name, value);
    }
    responseHeaders.set("Cache-Control", "no-store");
    return new Response(responseBody, {
      status: response.status,
      headers: responseHeaders,
    });
  } catch {
    return ambiguousWriteback
      ? jsonError(502, "writeback_outcome_unknown", "Check operation status before taking further action")
      : jsonError(502, "bridge_unavailable", "Bridge unavailable");
  } finally {
    clearTimeout(timeout);
  }
}

export const dynamic = "force-dynamic";

export function GET(request: NextRequest, context: ConnectorRouteContext) {
  return proxyConnectorRequest(request, context);
}

export function POST(request: NextRequest, context: ConnectorRouteContext) {
  return proxyConnectorRequest(request, context);
}

export function PUT(request: NextRequest, context: ConnectorRouteContext) {
  return proxyConnectorRequest(request, context);
}

export function PATCH(request: NextRequest, context: ConnectorRouteContext) {
  return proxyConnectorRequest(request, context);
}

export function DELETE(request: NextRequest, context: ConnectorRouteContext) {
  return proxyConnectorRequest(request, context);
}

export function OPTIONS(request: NextRequest, context: ConnectorRouteContext) {
  return proxyConnectorRequest(request, context);
}
