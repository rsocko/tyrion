import { NextRequest, NextResponse } from "next/server";
import {
  authenticateConnectorRequest,
  evaluateConnectorRequest,
  isBrowserConnectorRequest,
  MAX_CONNECTOR_REQUEST_BODY_BYTES,
  MAX_CONNECTOR_RESPONSE_BYTES,
  parseCategoryMutation,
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
        policy.target === "bill-match" ? 32 * 1024 : MAX_CONNECTOR_REQUEST_BODY_BYTES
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
      !(policy.target === "bill-match" && typeof parsed === "object" && parsed !== null &&
        "contractVersion" in parsed && parsed.contractVersion === "3.0")
    ) {
      return jsonError(413, "payload_too_large", "Request payload is too large");
    }
    parsedBody = parsed;
    const mutation =
      policy.target === "bill-match"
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
    return financeInsightJson({ contractVersion: "1.0", billMatchVersions: ["1.0", "2.0", "3.0"], unmappedSearchSupported: true });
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

  try {
    const response = await fetch(new URL(policy.upstreamPath, bridge.baseUrl), {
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
      return jsonError(
        502,
        "invalid_bridge_response",
        "Bridge returned an invalid response"
      );
    }
    const responseBody = await readBoundedResponse(response);
    if (!responseBody) {
      return jsonError(
        502,
        "invalid_bridge_response",
        "Bridge returned an invalid response"
      );
    }
    try {
      JSON.parse(new TextDecoder().decode(responseBody));
    } catch {
      return jsonError(
        502,
        "invalid_bridge_response",
        "Bridge returned an invalid response"
      );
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
    return jsonError(502, "bridge_unavailable", "Bridge unavailable");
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
