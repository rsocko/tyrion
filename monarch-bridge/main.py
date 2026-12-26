"""
Monarch Money Bridge Service
FastAPI wrapper around monarchmoneycommunity for Mission Control integration.

Run with --demo flag to use mock data (no Monarch credentials needed).
"""

import asyncio
import base64
import binascii
import hashlib
import inspect
import logging
import os
import re
import sys
import tempfile
import hmac
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import unquote

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Path as PathParam, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException

from bridge_runtime import (
    AuthState,
    BridgeSettings,
    InvalidSessionError,
    RedactingFilter,
    SessionInUseError,
    SessionManager,
    UpstreamFailure,
    _SessionLease,
    classify_failure,
)
from check_writeback import Journal
from contract import (
    CONTRACT_VERSION,
    AccountsResponse,
    AuthActionResponse,
    AuthStatusResponse,
    BudgetsResponse,
    CashflowResponse,
    CheckAttachmentAction,
    CheckOperationResponse,
    CheckReconcileRequest,
    CheckTransactionResponse,
    CheckWritebackRequest,
    CategoryGroupsResponse,
    CategoriesResponse,
    CategoryUpdateResponse,
    ContractInfoResponse,
    ErrorDetail,
    ErrorResponse,
    HealthResponse,
    MerchantUpdateResponse,
    PageInfo,
    RecurringResponse,
    ReceiptMatchRequest,
    ReceiptMatchResponse,
    ReceiptPage,
    ReceiptResponse,
    ReceiptsResponse,
    SyncResponse,
    TransactionResponse,
    TransactionReviewResponse,
    TransactionTagCreate,
    TransactionTagCreateResponse,
    TransactionTagsResponse,
    TransactionTagsUpdate,
    TransactionTagsUpdateResponse,
    TransactionSplitsResponse,
    TransactionsResponse,
    normalize_accounts,
    normalize_budgets,
    normalize_cashflow,
    normalize_category_groups,
    normalize_categories,
    normalize_recurring,
    normalize_receipt,
    normalize_transaction,
    normalize_transaction_tags,
    normalize_transaction_splits,
    normalize_transactions,
    provenance,
)
from receipt_probe import (
    MAX_DOWNLOAD_BYTES,
    MAX_UPLOAD_BYTES,
    ReceiptProbeError,
    create_receipt,
    download_attachment_payload,
    get_receipt,
    list_receipts,
    list_transaction_attachments,
    match_receipt,
    poll_receipt,
    start_receipt,
    upload_receipt_file,
    upload_transaction_attachment,
)

if os.getenv("BRIDGE_LOAD_DOTENV", "").lower() in ("1", "true", "yes"):
    load_dotenv()

SETTINGS = BridgeSettings.from_env()
session_manager = SessionManager(SETTINGS.session_file)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("monarch_bridge")
logger.addFilter(RedactingFilter())
TRANSACTION_TAG_UPDATE_LOCKS = tuple(asyncio.Lock() for _ in range(64))
RECEIPT_MUTATION_LOCKS = tuple(asyncio.Lock() for _ in range(64))
MAX_RECEIPT_MATCH_BODY_BYTES = 4096


def create_monarch_client():
    from monarchmoney import MonarchMoney

    return MonarchMoney()


def supports_keyword(callable_value, name: str) -> bool:
    try:
        parameters = inspect.signature(callable_value).parameters
    except (TypeError, ValueError):
        return False
    return name in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def upstream_error(resource: str, exc: Exception) -> HTTPException:
    failure = classify_failure(exc)
    logger.warning("Monarch %s request failed (%s)", resource, failure.value)
    if failure == UpstreamFailure.EXPIRED:
        session_manager.clear(AuthState.EXPIRED)
        return HTTPException(
            401,
            detail={
                "error": "session_expired",
                "message": "The Monarch session expired; authenticate again",
            },
        )
    if failure == UpstreamFailure.TIMEOUT:
        return HTTPException(
            504,
            detail={"error": "upstream_timeout", "message": "Monarch did not respond in time"},
        )
    if failure == UpstreamFailure.RATE_LIMITED:
        return HTTPException(
            429,
            detail={"error": "upstream_rate_limited", "message": "Monarch rate limited the request"},
        )
    return HTTPException(
        502,
        detail={
            "error": "upstream_error",
            "message": f"Monarch {resource} request failed",
        },
    )

# ---------------------------------------------------------------------------
# Demo mode detection (set via --demo flag or DEMO_MODE env var)
# ---------------------------------------------------------------------------
DEMO_MODE: bool = os.getenv("DEMO_MODE", "").lower() in ("1", "true", "yes")
MAX_TRANSACTION_DAYS = 366
MAX_TRANSACTION_SCAN_ITEMS = 5000
MAX_SPLIT_ITEMS = 100
MAX_AMOUNT = Decimal("999999999.99")
TRANSACTION_QUERY_PARAMETERS = {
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
}
TRANSACTION_SINGLETON_PARAMETERS = TRANSACTION_QUERY_PARAMETERS - {"tag_id"}
RECEIPT_QUERY_PARAMETERS = {"source", "limit", "offset"}
RECEIPT_UPLOAD_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "application/pdf": ".pdf",
}
CHECK_DEMO_PAYEES: dict[str, str] = {}
CHECK_DEMO_ATTACHMENTS: dict[str, list[str]] = {}


class CheckAccessLogFilter(logging.Filter):
    def filter(self, record):
        return "/check-writebacks/" not in unquote(record.getMessage()).lower()


class SensitiveAssetLogFilter(logging.Filter):
    def filter(self, record):
        message = unquote(record.getMessage()).lower()
        return "cloudinary.com" not in message and "/check-writebacks/" not in message


logging.getLogger("uvicorn.access").addFilter(CheckAccessLogFilter())
logging.getLogger("httpx").addFilter(SensitiveAssetLogFilter())
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("gql").setLevel(logging.WARNING)


def receipt_mutation_lock(receipt_id: str) -> asyncio.Lock:
    digest = hashlib.sha256(receipt_id.encode("utf-8")).digest()
    return RECEIPT_MUTATION_LOCKS[
        int.from_bytes(digest[:2], "big") % len(RECEIPT_MUTATION_LOCKS)
    ]


# ---------------------------------------------------------------------------
# Mock data provider for demo mode
# ---------------------------------------------------------------------------
class DemoProvider:
    """Returns realistic mock data for local development without Monarch credentials."""

    ACCOUNTS = [
        {"id": "acc-checking-001", "displayName": "Primary Checking", "type": {"name": "checking"},
         "currentBalance": 4823.67, "institution": {"name": "Chase"}},
        {"id": "acc-savings-001", "displayName": "Emergency Fund", "type": {"name": "savings"},
         "currentBalance": 15200.00, "institution": {"name": "Marcus"}},
        {"id": "acc-credit-001", "displayName": "Rewards Card", "type": {"name": "credit"},
         "currentBalance": -1247.33, "institution": {"name": "Amex"}},
        {"id": "acc-invest-001", "displayName": "Brokerage", "type": {"name": "investment"},
         "currentBalance": 42150.89, "institution": {"name": "Fidelity"}},
    ]

    CATEGORIES = [
        {"id": "cat-groceries", "name": "Groceries", "group": {"id": "group-food", "name": "Food & Drink"}},
        {"id": "cat-restaurants", "name": "Restaurants", "group": {"id": "group-food", "name": "Food & Drink"}},
        {"id": "cat-gas", "name": "Gas & Fuel", "group": {"id": "group-transport", "name": "Transportation"}},
        {"id": "cat-utilities", "name": "Utilities", "group": {"id": "group-bills", "name": "Bills"}},
        {"id": "cat-streaming", "name": "Streaming Services", "group": {"id": "group-entertainment", "name": "Entertainment"}},
        {"id": "cat-rent", "name": "Rent", "group": {"id": "group-housing", "name": "Housing"}},
        {"id": "cat-income", "name": "Paycheck", "group": {"id": "group-income", "name": "Income"}},
        {"id": "cat-transfer", "name": "Transfer", "group": {"id": "group-transfers", "name": "Transfers"}},
    ]
    CATEGORY_GROUPS = [
        {"id": "group-food", "name": "Food & Drink"},
        {"id": "group-transport", "name": "Transportation"},
        {"id": "group-bills", "name": "Bills"},
        {"id": "group-entertainment", "name": "Entertainment"},
        {"id": "group-housing", "name": "Housing"},
        {"id": "group-income", "name": "Income"},
        {"id": "group-transfers", "name": "Transfers"},
    ]
    TRANSACTION_TAGS = [
        {"id": "tag-household", "name": "Household"},
        {"id": "tag-reimbursable", "name": "Reimbursable"},
        {"id": "tag-subscription", "name": "Subscription"},
    ]
    TRANSACTION_TAG_OVERRIDES: dict[str, list[dict]] = {}

    @classmethod
    def _generate_transactions(cls, start_date: str, end_date: Optional[str], limit: int) -> list:
        """Generate a repeatable set of mock transactions."""
        import random
        random.seed(42)

        start = datetime.strptime(start_date, "%Y-%m-%d")
        end = datetime.strptime(end_date, "%Y-%m-%d") if end_date else datetime.now()

        merchants = [
            ("Whole Foods", "Whole Foods Market", "cat-groceries", -87.43),
            ("Costco", "Costco Wholesale", "cat-groceries", -156.22),
            ("Chipotle", "Chipotle Mexican Grill", "cat-restaurants", -14.50),
            ("Shell Gas", "Shell", "cat-gas", -52.00),
            ("Netflix", None, "cat-streaming", -15.99),
            ("Spotify", None, "cat-streaming", -10.99),
            ("Electric Company", "Invented Regional Energy", "cat-utilities", -124.50),
            ("Landlord LLC", None, "cat-rent", -2100.00),
            ("ACME Corp Payroll", "ACME Corporation", "cat-income", 4500.00),
            ("Target", "Target Corporation", "cat-groceries", -67.88),
            ("Uber Eats", "Uber Technologies", "cat-restaurants", -32.40),
            ("BP Gas Station", "BP", "cat-gas", -45.00),
        ]

        transactions = []
        current = start
        tx_id = 1000
        while current <= end and len(transactions) < limit:
            num_daily = random.randint(0, 3)
            for _ in range(num_daily):
                merchant, business_context, cat_id, base_amount = random.choice(merchants)
                amount = round(base_amount * random.uniform(0.8, 1.2), 2)
                category = next((c for c in cls.CATEGORIES if c["id"] == cat_id), cls.CATEGORIES[0])
                account = cls.ACCOUNTS[0] if amount < 0 else cls.ACCOUNTS[0]

                transactions.append({
                    "id": f"tx-{tx_id}",
                    "date": current.strftime("%Y-%m-%d"),
                    "merchant": {"name": merchant},
                    "plaidName": f"{merchant}  #{tx_id} / DEMO",
                    "dataProviderDescription": "Synthetic demo transaction",
                    "businessEntity": (
                        {"id": f"business-{tx_id}", "name": business_context}
                        if business_context
                        else None
                    ),
                    "amount": amount,
                    "category": category,
                    "account": {"id": account["id"], "displayName": account["displayName"]},
                    "isPending": False,
                    "isRecurring": cat_id == "cat-streaming",
                    "needsReview": tx_id % 7 == 0,
                    "notes": None,
                    "tags": [
                        cls.TRANSACTION_TAGS[0],
                        *(
                            [cls.TRANSACTION_TAGS[2]]
                            if cat_id == "cat-streaming"
                            else []
                        ),
                    ],
                })
                transactions[-1]["isPending"] = tx_id % 11 == 0
                tx_id += 1
            current += timedelta(days=1)

        transactions.sort(key=lambda t: t["date"], reverse=True)
        return transactions[:limit]

    @classmethod
    def get_transactions(cls, start_date: str, end_date: Optional[str], limit: int,
                         account_id: Optional[str] = None, category_id: Optional[str] = None,
                         merchant_query: Optional[str] = None,
                         tag_ids: Optional[list[str]] = None,
                         min_amount: Optional[Decimal] = None,
                         max_amount: Optional[Decimal] = None,
                         is_pending: Optional[bool] = None,
                         is_recurring: Optional[bool] = None,
                         needs_review: Optional[bool] = None) -> dict:
        results = cls._generate_transactions(start_date, end_date, limit)
        if account_id:
            results = [t for t in results if t["account"]["id"] == account_id]
        if category_id:
            results = [t for t in results if t["category"]["id"] == category_id]
        if merchant_query:
            query = " ".join(merchant_query.casefold().split())
            results = [
                t for t in results
                if query in " ".join(t["merchant"]["name"].casefold().split())
            ]
        if tag_ids:
            wanted = set(tag_ids)
            results = [
                t for t in results
                if wanted.intersection(tag["id"] for tag in t["tags"])
            ]
        if min_amount is not None:
            results = [t for t in results if Decimal(str(t["amount"])) >= min_amount]
        if max_amount is not None:
            results = [t for t in results if Decimal(str(t["amount"])) <= max_amount]
        if is_pending is not None:
            results = [t for t in results if t["isPending"] is is_pending]
        if is_recurring is not None:
            results = [t for t in results if t["isRecurring"] is is_recurring]
        if needs_review is not None:
            results = [t for t in results if t["needsReview"] is needs_review]
        return {"transactions": results, "total": len(results)}

    @classmethod
    def get_transaction_detail(cls, transaction_id: str) -> dict:
        all_tx = cls._generate_transactions("2024-01-01", None, 5000)
        for tx in all_tx:
            if tx["id"] == transaction_id:
                if transaction_id in cls.TRANSACTION_TAG_OVERRIDES:
                    tx["tags"] = [
                        dict(tag)
                        for tag in cls.TRANSACTION_TAG_OVERRIDES[transaction_id]
                    ]
                return tx
        return None

    @classmethod
    def get_transaction_splits(cls, transaction_id: str) -> Optional[dict]:
        transaction = cls.get_transaction_detail(transaction_id)
        if transaction is None:
            return None
        amount = Decimal(str(transaction["amount"]))
        first_amount = (amount * Decimal("0.60")).quantize(Decimal("0.01"))
        return {
            "getTransaction": {
                "id": transaction_id,
                "splitTransactions": [
                    {
                        "id": f"{transaction_id}-split-1",
                        "amount": float(first_amount),
                        "merchant": {"name": transaction["merchant"]["name"]},
                        "category": transaction["category"],
                    },
                    {
                        "id": f"{transaction_id}-split-2",
                        "amount": float(amount - first_amount),
                        "merchant": {"name": transaction["merchant"]["name"]},
                        "category": None,
                    },
                ],
            },
        }

    @classmethod
    def get_accounts(cls) -> dict:
        return {"accounts": cls.ACCOUNTS}

    @classmethod
    def get_categories(cls) -> dict:
        return {"categories": cls.CATEGORIES}

    @classmethod
    def get_category_groups(cls) -> dict:
        return {"categoryGroups": cls.CATEGORY_GROUPS}

    @classmethod
    def get_transaction_tags(cls) -> dict:
        return {"householdTransactionTags": cls.TRANSACTION_TAGS}

    @classmethod
    def create_transaction_tag(cls, name: str) -> dict:
        if any(tag["name"].casefold() == name.casefold() for tag in cls.TRANSACTION_TAGS):
            raise ValueError("Tag name already exists")
        tag = {"id": f"tag-demo-{len(cls.TRANSACTION_TAGS) + 1}", "name": name}
        cls.TRANSACTION_TAGS.append(tag)
        return tag

    @classmethod
    def set_transaction_tags(cls, transaction_id: str, tag_ids: list[str]) -> list[dict]:
        transaction = cls.get_transaction_detail(transaction_id)
        if transaction is None:
            raise KeyError("Transaction not found")
        tags_by_id = {tag["id"]: tag for tag in cls.TRANSACTION_TAGS}
        if any(tag_id not in tags_by_id for tag_id in tag_ids):
            raise ValueError("Tag not found")
        tags = [dict(tags_by_id[tag_id]) for tag_id in tag_ids]
        cls.TRANSACTION_TAG_OVERRIDES[transaction_id] = tags
        return tags

    @classmethod
    def get_recurring(cls) -> dict:
        return {"recurring": [
            {"id": "rec-1", "merchant": {"name": "Netflix"}, "amount": -15.99,
             "frequency": "monthly", "category": {"id": "cat-streaming", "name": "Streaming Services"}},
            {"id": "rec-2", "merchant": {"name": "Spotify"}, "amount": -10.99,
             "frequency": "monthly", "category": {"id": "cat-streaming", "name": "Streaming Services"}},
            {"id": "rec-3", "merchant": {"name": "Landlord LLC"}, "amount": -2100.00,
             "frequency": "monthly", "category": {"id": "cat-rent", "name": "Rent"}},
            {"id": "rec-4", "merchant": {"name": "Electric Company"}, "amount": -124.50,
             "frequency": "monthly", "category": {"id": "cat-utilities", "name": "Utilities"}},
            {"id": "rec-5", "merchant": {"name": "ACME Corp Payroll"}, "amount": 4500.00,
             "frequency": "biweekly", "category": {"id": "cat-income", "name": "Paycheck"}},
        ]}

    @classmethod
    def get_cashflow(cls, start_date: str, end_date: Optional[str]) -> dict:
        return {
            "startDate": start_date,
            "endDate": end_date or datetime.now().strftime("%Y-%m-%d"),
            "totalIncome": 9000.00,
            "totalExpenses": -6842.15,
            "netCashflow": 2157.85,
            "byCategory": [
                {"category": "Housing", "amount": -2100.00},
                {"category": "Food & Drink", "amount": -1245.30},
                {"category": "Transportation", "amount": -485.00},
                {"category": "Bills", "amount": -624.50},
                {"category": "Entertainment", "amount": -126.98},
            ],
        }

    @classmethod
    def get_budgets(cls) -> dict:
        return {"budgets": [
            {"category": {"id": "cat-groceries", "name": "Groceries"}, "budgeted": 600.00, "spent": 478.50},
            {"category": {"id": "cat-restaurants", "name": "Restaurants"}, "budgeted": 200.00, "spent": 187.40},
            {"category": {"id": "cat-gas", "name": "Gas & Fuel"}, "budgeted": 150.00, "spent": 97.00},
            {"category": {"id": "cat-streaming", "name": "Entertainment"}, "budgeted": 100.00, "spent": 126.98},
        ]}


# ---------------------------------------------------------------------------
async def get_client():
    """Get or initialize the Monarch Money client (live mode only)."""
    if DEMO_MODE:
        raise RuntimeError("get_client() should not be called in demo mode")

    try:
        return await session_manager.get_client(create_monarch_client)
    except SessionInUseError:
        raise HTTPException(
            409,
            detail={
                "error": "session_in_use",
                "message": "Another bridge process owns the Monarch session",
            },
        )
    except FileNotFoundError:
        raise HTTPException(
            401,
            detail={"error": "not_authenticated", "message": "Authenticate with the bridge first"},
        )
    except InvalidSessionError:
        logger.warning("Stored Monarch session could not be loaded")
        raise HTTPException(
            401,
            detail={
                "error": "session_expired",
                "message": "The Monarch session is invalid; authenticate again",
            },
        )
    except Exception:
        logger.error("Monarch client could not be initialized")
        raise HTTPException(
            503,
            detail={
                "error": "bridge_unavailable",
                "message": "The Monarch client is unavailable",
            },
        )


# ---------------------------------------------------------------------------
# App lifespan
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    mode = "DEMO" if DEMO_MODE else "LIVE"
    logger.info("Monarch Bridge starting in %s mode", mode)
    yield
    logger.info("Monarch Bridge shutting down")


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------
app = FastAPI(
    title="Monarch Bridge",
    version=CONTRACT_VERSION,
    description="Independent, unofficial interoperability bridge between Mission "
                "Control and Monarch Money. Run with --demo flag for development "
                "without credentials.",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(SETTINGS.allowed_origins),
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Bridge-Token"],
)


@app.middleware("http")
async def secure_bridge_request(request: Request, call_next):
    check_path = request.url.path.startswith("/check-writebacks/")
    if check_path and request.method != "OPTIONS" and not SETTINGS.authorizes(
        request.headers.get("authorization"),
        request.headers.get("x-bridge-token"),
        required=True,
    ):
        return error_response(401, "bridge_auth_required", "Bridge authentication is required")
    if check_path and request.method == "POST":
        if request.headers.getlist("x-check-replay-only"):
            return error_response(400, "invalid_request", "Replay-only header is no longer supported")
        limit = 2_800_000
        length = request.headers.get("content-length")
        if length:
            try:
                if int(length) < 0:
                    raise ValueError()
                if int(length) > limit:
                    return error_response(413, "payload_too_large", "Writeback payload is too large")
            except ValueError:
                return error_response(400, "invalid_request", "Content-Length is invalid")
        chunks = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                return error_response(413, "payload_too_large", "Writeback payload is too large")
            chunks.append(chunk)
        request._body = b"".join(chunks)
    body_limit = None
    body_description = None
    if request.url.path.startswith("/auth/") and request.method == "POST":
        body_limit = SETTINGS.max_auth_body_bytes
        body_description = "Authentication payload"
    elif (
        request.method == "POST"
        and request.url.path.startswith("/receipts/")
        and request.url.path.endswith("/match")
    ):
        body_limit = MAX_RECEIPT_MATCH_BODY_BYTES
        body_description = "Receipt match payload"
    if body_limit is not None:
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > body_limit:
                    return error_response(
                        413,
                        "payload_too_large",
                        f"{body_description} is too large",
                    )
            except ValueError:
                return error_response(400, "invalid_request", "Content-Length is invalid")
        body = await request.body()
        if len(body) > body_limit:
            return error_response(
                413,
                "payload_too_large",
                f"{body_description} is too large",
            )

    public_path = request.url.path in {"/", "/health", "/contract"}
    client_host = request.client.host if request.client else None
    service_auth_required = SETTINGS.request_requires_service_auth(client_host)
    if (
        request.method != "OPTIONS"
        and not public_path
        and not SETTINGS.authorizes(
            request.headers.get("authorization"),
            request.headers.get("x-bridge-token"),
            required=service_auth_required,
        )
    ):
        return error_response(401, "bridge_auth_required", "Bridge authentication is required")

    query_error = validate_inquiry_query(request)
    if query_error is not None:
        return query_error

    response = await call_next(request)
    response.headers["X-Monarch-Contract-Version"] = CONTRACT_VERSION
    if request.url.path.startswith(("/auth/", "/receipts", "/check-writebacks/")):
        response.headers["Cache-Control"] = "no-store"
    return response


def error_response(status_code: int, code: str, message: str) -> JSONResponse:
    payload = ErrorResponse(error=ErrorDetail(code=code, message=message))
    return JSONResponse(
        status_code=status_code,
        content=payload.model_dump(mode="json", by_alias=True),
        headers={"X-Monarch-Contract-Version": CONTRACT_VERSION},
    )


def validate_inquiry_query(request: Request) -> Optional[JSONResponse]:
    if request.method != "GET":
        return None
    path = request.url.path
    if path == "/transactions":
        pairs = list(request.query_params.multi_items())
        unknown = sorted({name for name, _ in pairs} - TRANSACTION_QUERY_PARAMETERS)
        if unknown:
            return error_response(400, "invalid_request", f"Unknown query parameter: {unknown[0]}")
        for name in TRANSACTION_SINGLETON_PARAMETERS:
            if len(request.query_params.getlist(name)) > 1:
                return error_response(400, "invalid_request", f"{name} may be specified only once")
        tag_values = request.query_params.getlist("tag_id")
        if len({value.strip() for value in tag_values}) > 20:
            return error_response(422, "invalid_request", "tag_id accepts at most 20 unique values")
        for name in ("is_pending", "is_recurring", "needs_review"):
            value = request.query_params.get(name)
            if value is not None and value not in {"true", "false"}:
                return error_response(422, "invalid_request", f"{name} must be true or false")
    elif path == "/receipts":
        pairs = list(request.query_params.multi_items())
        unknown = sorted({name for name, _ in pairs} - RECEIPT_QUERY_PARAMETERS)
        if unknown:
            return error_response(
                400,
                "invalid_request",
                f"Unknown query parameter: {unknown[0]}",
            )
        for name in RECEIPT_QUERY_PARAMETERS:
            if len(request.query_params.getlist(name)) > 1:
                return error_response(
                    400,
                    "invalid_request",
                    f"{name} may be specified only once",
                )
    elif path.startswith("/receipts/") and request.query_params:
        name = next(iter(request.query_params))
        return error_response(
            400,
            "invalid_request",
            f"Unknown query parameter: {name}",
        )
    elif path.startswith("/transactions/") and request.query_params:
        name = next(iter(request.query_params))
        return error_response(400, "invalid_request", f"Unknown query parameter: {name}")
    return None


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    detail = exc.detail
    if isinstance(detail, dict):
        code = str(detail.get("error", "request_failed"))
        message = str(detail.get("message", code.replace("_", " ").capitalize()))
    else:
        code = "not_found" if exc.status_code == 404 else "request_failed"
        message = str(detail)
    return error_response(exc.status_code, code, message)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    if request.url.path.startswith("/check-writebacks/"):
        return error_response(422, "invalid_request", "Invalid writeback request")
    first = exc.errors()[0]
    location = ".".join(str(part) for part in first["loc"] if part != "query")
    message = f"{location}: {first['msg']}" if location else first["msg"]
    return error_response(422, "invalid_request", message)


# Global exception handler
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    if request.url.path.startswith("/check-writebacks/"):
        logger.error("Unhandled check writeback error")
    else:
        logger.error("Unhandled error on %s %s", request.method, request.url.path)
    return error_response(500, "internal_error", "The bridge could not complete the request")


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------
class CategoryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    categoryId: str = Field(min_length=1, max_length=512)

    @field_validator("categoryId")
    @classmethod
    def category_id_must_not_be_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("categoryId must not be empty")
        return value.strip()


class MerchantUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    merchantName: str = Field(min_length=1, max_length=120)

    @field_validator("merchantName")
    @classmethod
    def merchant_name_must_be_safe(cls, value: str) -> str:
        normalized = " ".join(value.split())
        if (
            not normalized
            or len(normalized) > 120
            or re.search(r"[\x00-\x1f\x7f]", normalized)
        ):
            raise ValueError("merchantName must be a safe non-empty name")
        return normalized


class TransactionReviewUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reviewed: Literal[True]


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=1024)
    mfaCode: Optional[str] = Field(default=None, min_length=4, max_length=32)

    @field_validator("email")
    @classmethod
    def email_must_be_well_formed(cls, value: str) -> str:
        value = value.strip()
        if "@" not in value or value.startswith("@") or value.endswith("@"):
            raise ValueError("email must be valid")
        return value


class CookieLoginRequest(BaseModel):
    sessionId: str = Field(min_length=1, max_length=6000)
    csrfToken: str = Field(min_length=1, max_length=6000)

    @field_validator("sessionId", "csrfToken")
    @classmethod
    def cookie_value_must_be_safe(cls, value: str) -> str:
        value = value.strip()
        if not value or any(character in value for character in (";", "\r", "\n")):
            raise ValueError("cookie value contains invalid characters")
        return value


# ---------------------------------------------------------------------------
# Auth Endpoints
# ---------------------------------------------------------------------------
@app.post("/auth/login", response_model=AuthActionResponse)
async def auth_login(request: LoginRequest):
    """Authenticate with Monarch Money using email/password + optional email OTP code.

    Flow:
    1. First call with email/password returns mfa_required when Monarch requests a code.
    2. Second call with email/password/mfaCode completes authentication.
    """
    if DEMO_MODE:
        return AuthActionResponse(
            status="success",
            message="Demo mode - no real auth needed",
            email=request.email,
        )

    try:
        client = create_monarch_client()

        if request.mfaCode:
            await client.multi_factor_authenticate(request.email, request.password, request.mfaCode)
            session_manager.establish(client, request.email)
            logger.info("MFA login successful")
            return AuthActionResponse(
                status="success",
                message="Authenticated successfully",
                email=request.email,
            )

        await client.login(
            request.email,
            request.password,
            use_saved_session=False,
            save_session=False,
        )
        session_manager.establish(client, request.email)
        logger.info("Login successful")
        return AuthActionResponse(
            status="success",
            message="Authenticated successfully",
            email=request.email,
        )

    except HTTPException:
        raise
    except SessionInUseError:
        raise HTTPException(
            409,
            detail={
                "error": "session_in_use",
                "message": "Another bridge process owns the Monarch session",
            },
        )
    except Exception as exc:
        failure = classify_failure(exc, login_flow=True)
        logger.info("Login failed (%s)", failure.value)
        if failure == UpstreamFailure.MFA_REQUIRED:
            raise HTTPException(
                403,
                detail={
                    "error": "mfa_required",
                    "message": (
                        "Monarch rejected programmatic login. It may require MFA, "
                        "browser verification, or CAPTCHA. If MFA is disabled, use "
                        "browser cookies instead."
                    ),
                },
            )
        if failure == UpstreamFailure.INVALID_CREDENTIALS:
            raise HTTPException(401, detail={"error": "invalid_credentials", "message": "Invalid email or password"})
        if failure == UpstreamFailure.INVALID_MFA:
            raise HTTPException(
                401,
                detail={"error": "invalid_mfa", "message": "The verification code is invalid or expired"},
            )
        if failure == UpstreamFailure.CAPTCHA_REQUIRED:
            raise HTTPException(403, detail={
                "error": "captcha_required",
                "message": "Monarch requires CAPTCHA. Use cookie-based login instead: log in via browser, then paste your cookies."
            })
        if failure == UpstreamFailure.TIMEOUT:
            raise HTTPException(
                504,
                detail={"error": "upstream_timeout", "message": "Monarch did not respond in time"},
            )
        if failure == UpstreamFailure.RATE_LIMITED:
            raise HTTPException(
                429,
                detail={"error": "upstream_rate_limited", "message": "Try again later"},
            )
        raise HTTPException(
            502,
            detail={"error": "login_failed", "message": "Monarch authentication failed"},
        )


@app.post("/auth/login-with-cookies", response_model=AuthActionResponse)
async def auth_login_cookies(request: CookieLoginRequest):
    """Authenticate using browser cookies (bypasses CAPTCHA).

    Steps for user:
    1. Log into app.monarchmoney.com in a browser.
    2. Copy the Cookie request header from the browser's developer tools.
    3. Submit the cookie string to this endpoint.
    """
    if DEMO_MODE:
        return AuthActionResponse(status="success", message="Demo mode - no real auth needed")

    try:
        client = create_monarch_client()
        cookie_header = (
            f"session_id={request.sessionId}; csrftoken={request.csrfToken}"
        )
        await client.login_with_cookies(cookie_header, save_session=False)
        session_manager.establish(client)
        logger.info("Cookie-based login successful")
        return AuthActionResponse(status="success", message="Authenticated via browser cookies")

    except Exception as exc:
        if isinstance(exc, SessionInUseError):
            raise HTTPException(
                409,
                detail={
                    "error": "session_in_use",
                    "message": "Another bridge process owns the Monarch session",
                },
            )
        failure = classify_failure(exc, login_flow=True)
        logger.info("Cookie login failed (%s)", failure.value)
        status = 504 if failure == UpstreamFailure.TIMEOUT else 401
        code = "upstream_timeout" if failure == UpstreamFailure.TIMEOUT else "cookie_login_failed"
        raise HTTPException(
            status,
            detail={"error": code, "message": "Cookie authentication failed"},
        )


@app.get("/auth/status", response_model=AuthStatusResponse)
async def auth_status():
    """Check whether the current session is active."""
    if DEMO_MODE:
        return AuthStatusResponse(
            authenticated=True,
            auth_state=AuthState.CONNECTED.value,
            email="demo@example.com",
            mode="demo",
        )

    state = await session_manager.verify(create_monarch_client)
    return AuthStatusResponse(
        authenticated=state == AuthState.CONNECTED,
        auth_state=state.value,
        email=session_manager.email if state == AuthState.CONNECTED else None,
        mode="live",
    )


@app.post("/auth/logout", response_model=AuthActionResponse)
async def auth_logout():
    """Clear cached session and log out."""
    try:
        session_manager.clear()
    except SessionInUseError:
        raise HTTPException(
            409,
            detail={
                "error": "session_in_use",
                "message": "Another bridge process owns the Monarch session",
            },
        )
    logger.info("Bridge-managed session cleared")
    return AuthActionResponse(status="logged_out", message="Session cleared")


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@app.get("/contract", response_model=ContractInfoResponse)
async def contract_info():
    """Return the stable API contract version implemented by this service."""
    return ContractInfoResponse()


@app.get("/health", response_model=HealthResponse)
async def health():
    """Return reachability and the last known authentication state."""
    if DEMO_MODE:
        return HealthResponse(
            status="ok",
            mode="demo",
            authenticated=True,
            auth_state=AuthState.CONNECTED.value,
        )
    state = session_manager.state
    return HealthResponse(
        status="ok" if state in (AuthState.CONNECTED, AuthState.UNAUTHENTICATED) else "degraded",
        mode="live",
        authenticated=state == AuthState.CONNECTED,
        auth_state=state.value,
    )


@app.get("/", response_model=HealthResponse, include_in_schema=False)
async def root():
    """Expose bridge health at the production ingress root."""
    return await health()


def receipt_http_error(exc: ReceiptProbeError) -> HTTPException:
    if exc.code == "upstream_request_failed" and isinstance(exc.__cause__, Exception):
        return upstream_error("receipt", exc.__cause__)
    status, code, message = {
        "receipt_not_found": (
            404,
            "receipt_not_found",
            "The Monarch receipt was not found",
        ),
        "invalid_identifier": (
            422,
            "invalid_request",
            "The receipt identifier is invalid",
        ),
        "receipt_poll_timeout": (
            504,
            "receipt_processing_timeout",
            "Monarch receipt processing did not complete in time",
        ),
        "attachment_too_large": (
            413,
            "attachment_too_large",
            "The receipt attachment exceeds the download limit",
        ),
        "attachment_type_rejected": (
            415,
            "unsupported_media_type",
            "The receipt attachment type is not supported",
        ),
        "attachment_auth_rejected": (
            502,
            "attachment_unavailable",
            "The receipt attachment is unavailable",
        ),
    }.get(
        exc.code,
        (502, "receipt_upstream_error", "The Monarch receipt request failed"),
    )
    return HTTPException(
        status,
        detail={"error": code, "message": message},
    )


def demo_receipt(
    receipt_id: str = "receipt-demo",
    *,
    linked_transaction_id: Optional[str] = None,
    status: str = "completed",
    with_attachment: bool = True,
):
    return normalize_receipt(
        {
            "id": receipt_id,
            "source": "upload",
            "status": status,
            "createdAt": "2026-10-10T12:00:00Z",
            "linkedTransactionId": linked_transaction_id,
            "attachments": (
                [
                    {
                        "id": "attachment-demo",
                        "extension": "png",
                        "sizeBytes": 68,
                        "downloadAvailable": True,
                    }
                ]
                if with_attachment
                else []
            ),
        }
    )


async def ensure_empty_request_body(request: Request) -> None:
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > 0:
                raise HTTPException(
                    400,
                    detail={
                        "error": "invalid_request",
                        "message": "This receipt operation does not accept a body",
                    },
                )
        except ValueError:
            raise HTTPException(
                400,
                detail={
                    "error": "invalid_request",
                    "message": "Content-Length is invalid",
                },
            )
    async for chunk in request.stream():
        if chunk:
            raise HTTPException(
                400,
                detail={
                    "error": "invalid_request",
                    "message": "This receipt operation does not accept a body",
                },
            )


async def write_bounded_receipt_upload(request: Request, path: Path) -> str:
    if request.headers.get("content-encoding", "identity").lower() != "identity":
        raise HTTPException(
            415,
            detail={
                "error": "unsupported_content_encoding",
                "message": "Receipt uploads must not use content encoding",
            },
        )
    media_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
    if media_type not in RECEIPT_UPLOAD_TYPES:
        raise HTTPException(
            415,
            detail={
                "error": "unsupported_media_type",
                "message": "Receipt uploads require PNG, JPEG, or PDF content",
            },
        )
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            parsed_length = int(content_length)
        except ValueError:
            raise HTTPException(
                400,
                detail={
                    "error": "invalid_request",
                    "message": "Content-Length is invalid",
                },
            )
        if parsed_length <= 0:
            raise HTTPException(
                422,
                detail={"error": "invalid_request", "message": "Receipt upload is empty"},
            )
        if parsed_length > MAX_UPLOAD_BYTES:
            raise HTTPException(
                413,
                detail={
                    "error": "payload_too_large",
                    "message": "Receipt upload exceeds the size limit",
                },
            )
    size = 0
    digest = hashlib.sha256()
    try:
        with path.open("wb") as output:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        413,
                        detail={
                            "error": "payload_too_large",
                            "message": "Receipt upload exceeds the size limit",
                        },
                    )
                output.write(chunk)
                digest.update(chunk)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            400,
            detail={
                "error": "invalid_request",
                "message": "Receipt upload could not be read",
            },
        )
    if size == 0:
        raise HTTPException(
            422,
            detail={"error": "invalid_request", "message": "Receipt upload is empty"},
        )
    return digest.hexdigest()


@app.get("/receipts", response_model=ReceiptsResponse)
async def get_receipts(
    source: Literal["upload", "email"] = Query("upload"),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    if DEMO_MODE:
        receipts = [demo_receipt()] if offset == 0 else []
        return ReceiptsResponse(
            provenance=provenance("demo"),
            receipts=receipts,
            page=ReceiptPage(
                limit=limit,
                offset=offset,
                total=1,
                has_more=False,
            ),
        )
    client = await get_client()
    try:
        result = await list_receipts(
            client,
            source=source,
            limit=limit,
            offset=offset,
        )
        return ReceiptsResponse(
            provenance=provenance("live"),
            receipts=[
                normalize_receipt(receipt.to_result())
                for receipt in result.receipts
            ],
            page=ReceiptPage(
                limit=limit,
                offset=offset,
                total=result.total_count,
                has_more=offset + len(result.receipts) < result.total_count,
            ),
        )
    except ReceiptProbeError as exc:
        raise receipt_http_error(exc)
    except (TypeError, ValueError) as exc:
        raise upstream_error("receipt list", exc)


@app.get("/receipts/{receipt_id}", response_model=ReceiptResponse)
async def get_receipt_detail(
    receipt_id: str = PathParam(
        ...,
        min_length=1,
        max_length=512,
        pattern=r"^[^\x00-\x1f\x7f]+$",
    ),
):
    if DEMO_MODE:
        if receipt_id not in {"receipt-demo", "receipt-demo-new"}:
            raise HTTPException(
                404,
                detail={
                    "error": "receipt_not_found",
                    "message": "The Monarch receipt was not found",
                },
            )
        return ReceiptResponse(
            provenance=provenance("demo"),
            receipt=demo_receipt(receipt_id),
        )
    client = await get_client()
    try:
        receipt = await get_receipt(client, receipt_id)
        if receipt is None:
            raise HTTPException(
                404,
                detail={
                    "error": "receipt_not_found",
                    "message": "The Monarch receipt was not found",
                },
            )
        return ReceiptResponse(
            provenance=provenance("live"),
            receipt=normalize_receipt(receipt.to_result()),
        )
    except HTTPException:
        raise
    except ReceiptProbeError as exc:
        raise receipt_http_error(exc)
    except (TypeError, ValueError) as exc:
        raise upstream_error("receipt detail", exc)


@app.post("/receipts", response_model=ReceiptResponse, status_code=201)
async def create_uploaded_receipt(request: Request):
    await ensure_empty_request_body(request)
    if DEMO_MODE:
        return ReceiptResponse(
            provenance=provenance("demo"),
            receipt=demo_receipt(
                "receipt-demo-new",
                status="pending",
                with_attachment=False,
            ),
        )
    client = await get_client()
    try:
        receipt = await create_receipt(client)
        return ReceiptResponse(
            provenance=provenance("live"),
            receipt=normalize_receipt(receipt.to_result()),
        )
    except ReceiptProbeError as exc:
        raise receipt_http_error(exc)
    except (TypeError, ValueError) as exc:
        raise upstream_error("receipt creation", exc)


@app.put("/receipts/{receipt_id}/content", response_model=ReceiptResponse)
async def upload_uploaded_receipt(
    request: Request,
    receipt_id: str = PathParam(
        ...,
        min_length=1,
        max_length=512,
        pattern=r"^[^\x00-\x1f\x7f]+$",
    ),
):
    media_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
    suffix = RECEIPT_UPLOAD_TYPES.get(media_type, ".bin")
    if DEMO_MODE and receipt_id != "receipt-demo-new":
        raise HTTPException(
            404,
            detail={
                "error": "receipt_not_found",
                "message": "The Monarch receipt was not found",
            },
        )
    with tempfile.TemporaryDirectory(prefix="tyrion-receipt-upload-") as directory:
        temporary_path = Path(directory) / "receipt-upload.tmp"
        content_digest = await write_bounded_receipt_upload(request, temporary_path)
        path = temporary_path.with_name(f"receipt-{content_digest}{suffix}")
        temporary_path.replace(path)
        if DEMO_MODE:
            return ReceiptResponse(
                provenance=provenance("demo"),
                receipt=demo_receipt(receipt_id),
            )
        client = await get_client()
        try:
            async with receipt_mutation_lock(receipt_id):
                existing = await get_receipt(client, receipt_id)
                if existing is None:
                    raise HTTPException(
                        404,
                        detail={
                            "error": "receipt_not_found",
                            "message": "The Monarch receipt was not found",
                        },
                    )
                if (
                    existing.source != "upload"
                    or existing.linked_transaction_id is not None
                ):
                    raise HTTPException(
                        409,
                        detail={
                            "error": "receipt_state_conflict",
                            "message": "The Monarch receipt cannot accept an upload",
                        },
                    )
                if len(existing.attachments) > 1:
                    raise HTTPException(
                        409,
                        detail={
                            "error": "receipt_state_conflict",
                            "message": "The Monarch receipt upload state is ambiguous",
                        },
                    )
                attachment_matches = False
                if existing.attachments:
                    uploaded = existing.attachments[0]
                    expected_extensions = (
                        {"jpg", "jpeg"}
                        if media_type == "image/jpeg"
                        else {suffix.lstrip(".")}
                    )
                    attachment_matches = not (
                        uploaded.filename != path.name
                        or (
                            uploaded.extension is not None
                            and uploaded.extension.lower().lstrip(".")
                            not in expected_extensions
                        )
                        or (
                            uploaded.size_bytes is not None
                            and uploaded.size_bytes != path.stat().st_size
                        )
                    )
                    if not attachment_matches:
                        raise HTTPException(
                            409,
                            detail={
                                "error": "receipt_upload_conflict",
                                "message": "The Monarch receipt contains different content",
                            },
                        )
                if existing.status in {"pending_matches", "completed", "failed"}:
                    if not attachment_matches:
                        raise HTTPException(
                            409,
                            detail={
                                "error": "receipt_state_conflict",
                                "message": "The Monarch receipt upload state is ambiguous",
                            },
                        )
                    return ReceiptResponse(
                        provenance=provenance("live"),
                        receipt=normalize_receipt(existing.to_result()),
                    )
                if existing.status == "pending":
                    if not existing.attachments:
                        await upload_receipt_file(client, receipt_id, path)
                    await start_receipt(client, receipt_id)
                elif existing.status == "in_progress" and not attachment_matches:
                    raise HTTPException(
                        409,
                        detail={
                            "error": "receipt_state_conflict",
                            "message": "The Monarch receipt upload state is ambiguous",
                        },
                    )
                receipt = await poll_receipt(client, receipt_id)
                return ReceiptResponse(
                    provenance=provenance("live"),
                    receipt=normalize_receipt(receipt.to_result()),
                )
        except HTTPException:
            raise
        except ReceiptProbeError as exc:
            raise receipt_http_error(exc)
        except (TypeError, ValueError) as exc:
            raise upstream_error("receipt upload", exc)


@app.get("/receipts/{receipt_id}/attachments/{attachment_id}/content")
async def get_receipt_attachment_content(
    receipt_id: str = PathParam(
        ...,
        min_length=1,
        max_length=512,
        pattern=r"^[^\x00-\x1f\x7f]+$",
    ),
    attachment_id: str = PathParam(
        ...,
        min_length=1,
        max_length=512,
        pattern=r"^[^\x00-\x1f\x7f]+$",
    ),
):
    if DEMO_MODE:
        if receipt_id not in {"receipt-demo", "receipt-demo-new"}:
            raise HTTPException(
                404,
                detail={
                    "error": "receipt_not_found",
                    "message": "The Monarch receipt was not found",
                },
            )
        if attachment_id != "attachment-demo":
            raise HTTPException(
                404,
                detail={
                    "error": "attachment_not_found",
                    "message": "The Monarch receipt attachment was not found",
                },
            )
        content = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
            "AAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        return Response(
            content=content,
            media_type="image/png",
            headers={"Cache-Control": "no-store"},
        )
    client = await get_client()
    try:
        receipt = await get_receipt(client, receipt_id)
        if receipt is None:
            raise HTTPException(
                404,
                detail={
                    "error": "receipt_not_found",
                    "message": "The Monarch receipt was not found",
                },
            )
        attachment = next(
            (
                item
                for item in receipt.attachments
                if item.id == attachment_id
            ),
            None,
        )
        if attachment is None:
            raise HTTPException(
                404,
                detail={
                    "error": "attachment_not_found",
                    "message": "The Monarch receipt attachment was not found",
                },
            )
        if not attachment.download_available:
            raise HTTPException(
                502,
                detail={
                    "error": "attachment_unavailable",
                    "message": "The receipt attachment is unavailable",
                },
            )
        downloaded = await download_attachment_payload(
            attachment,
            max_bytes=MAX_DOWNLOAD_BYTES,
        )
        return Response(
            content=downloaded.content,
            media_type=downloaded.media_type,
            headers={"Cache-Control": "no-store"},
        )
    except HTTPException:
        raise
    except ReceiptProbeError as exc:
        raise receipt_http_error(exc)


@app.post(
    "/receipts/{receipt_id}/match",
    response_model=ReceiptMatchResponse,
)
async def match_uploaded_receipt(
    update: ReceiptMatchRequest,
    receipt_id: str = PathParam(
        ...,
        min_length=1,
        max_length=512,
        pattern=r"^[^\x00-\x1f\x7f]+$",
    ),
):
    if DEMO_MODE:
        if receipt_id not in {"receipt-demo", "receipt-demo-new"}:
            raise HTTPException(
                404,
                detail={
                    "error": "receipt_not_found",
                    "message": "The Monarch receipt was not found",
                },
            )
        return ReceiptMatchResponse(
            status="matched",
            receipt=demo_receipt(
                receipt_id,
                linked_transaction_id=update.transaction_id,
            ),
        )
    client = await get_client()
    mutation_lock = receipt_mutation_lock(receipt_id)
    await mutation_lock.acquire()
    try:
        receipt = await get_receipt(client, receipt_id)
        if receipt is None:
            raise HTTPException(
                404,
                detail={
                    "error": "receipt_not_found",
                    "message": "The Monarch receipt was not found",
                },
            )
        if receipt.linked_transaction_id == update.transaction_id:
            return ReceiptMatchResponse(
                status="matched",
                receipt=normalize_receipt(receipt.to_result()),
            )
        if receipt.linked_transaction_id is not None:
            raise HTTPException(
                409,
                detail={
                    "error": "receipt_match_conflict",
                    "message": "The Monarch receipt is already matched",
                },
            )
        if receipt.status in {"in_progress", "pending"}:
            raise HTTPException(
                409,
                detail={
                    "error": "receipt_processing",
                    "message": "The Monarch receipt is still processing",
                },
            )
        if receipt.status == "failed":
            raise HTTPException(
                409,
                detail={
                    "error": "receipt_failed",
                    "message": "The Monarch receipt failed processing",
                },
            )
        transaction_result = await client.get_transaction_details(
            update.transaction_id,
            redirect_posted=False,
        )
        raw_transaction = (
            transaction_result.get("getTransaction")
            if isinstance(transaction_result, dict)
            else None
        )
        if raw_transaction is None:
            raise HTTPException(
                404,
                detail={
                    "error": "transaction_not_found",
                    "message": "The Monarch transaction was not found",
                },
            )
        if not isinstance(raw_transaction, dict):
            raise ValueError("Upstream transaction response was malformed")
        if raw_transaction.get("id") != update.transaction_id:
            raise ValueError("Upstream transaction identity was malformed")
        pending = raw_transaction.get("pending")
        if not isinstance(pending, bool):
            raise ValueError("Upstream transaction pending state was malformed")
        if pending:
            raise HTTPException(
                409,
                detail={
                    "error": "pending_transaction_not_supported",
                    "message": "Receipts can be matched only to posted transactions",
                },
            )
        await match_receipt(client, receipt, update.transaction_id)
        matched = await get_receipt(client, receipt_id)
        if matched is None or matched.linked_transaction_id != update.transaction_id:
            raise ReceiptProbeError("receipt_match_verification_failed")
        return ReceiptMatchResponse(
            status="matched",
            receipt=normalize_receipt(matched.to_result()),
        )
    except HTTPException:
        raise
    except ReceiptProbeError as exc:
        raise receipt_http_error(exc)
    except Exception as exc:
        raise upstream_error("receipt match", exc)
    finally:
        mutation_lock.release()


@app.post("/sync", response_model=SyncResponse)
async def sync_transactions(
    days: int = Query(90, ge=1, le=365, description="Number of days to sync"),
):
    """Trigger a full transaction sync for Mission Control.

    This is the primary endpoint Mission Control calls to pull fresh data.
    Returns a summary of what was synced.
    """
    start_date = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    end_date = datetime.now().strftime("%Y-%m-%d")
    logger.info("Sync triggered")

    if DEMO_MODE:
        data = DemoProvider.get_transactions(start_date, end_date, 5000)
        accounts = DemoProvider.get_accounts()
        return SyncResponse(
            status="complete",
            provenance=provenance("demo"),
            transactions_fetched=data["total"],
            accounts_synced=len(accounts["accounts"]),
            synced_at=datetime.now(timezone.utc),
            date_range={"start": start_date, "end": end_date},
        )

    client = await get_client()
    try:
        transactions_fetched = 0
        offset = 0
        while True:
            transactions = await client.get_transactions(
                limit=5000,
                offset=offset,
                start_date=start_date,
                end_date=end_date,
            )
            all_transactions = transactions.get("allTransactions", {})
            results = all_transactions.get("results", [])
            transactions_fetched += len(results)
            total = int(all_transactions.get("totalCount", transactions_fetched))
            if not results or transactions_fetched >= total:
                break
            offset += len(results)

        accounts = await client.get_accounts()
        account_list = accounts.get("accounts", []) if isinstance(accounts, dict) else []

        logger.info("Sync complete")
        return SyncResponse(
            status="complete",
            provenance=provenance("live"),
            transactions_fetched=transactions_fetched,
            accounts_synced=len(account_list),
            synced_at=datetime.now(timezone.utc),
            date_range={"start": start_date, "end": end_date},
        )
    except Exception as e:
        raise upstream_error("sync", e)


def encode_cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(str(offset).encode()).decode().rstrip("=")


def decode_cursor(cursor: Optional[str]) -> int:
    if cursor is None:
        return 0
    if len(cursor) > 128:
        raise HTTPException(400, detail={"error": "invalid_cursor", "message": "Cursor is invalid"})
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        offset = int(base64.b64decode(padded, altchars=b"-_", validate=True).decode())
    except (ValueError, UnicodeDecodeError, binascii.Error):
        raise HTTPException(400, detail={"error": "invalid_cursor", "message": "Cursor is invalid"})
    if offset < 0 or offset > 2_147_483_647:
        raise HTTPException(400, detail={"error": "invalid_cursor", "message": "Cursor is invalid"})
    return offset


def normalize_filter_id(value: Optional[str], name: str) -> Optional[str]:
    if value is None:
        return None
    normalized = value.strip()
    if not normalized:
        raise HTTPException(
            422,
            detail={"error": "invalid_request", "message": f"{name} must not be empty"},
        )
    if len(normalized) > 512:
        raise HTTPException(
            422,
            detail={
                "error": "invalid_request",
                "message": f"{name} must contain at most 512 characters",
            },
        )
    return normalized


def normalize_merchant_query(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    normalized = " ".join(value.split())
    if not normalized:
        raise HTTPException(
            422,
            detail={"error": "invalid_request", "message": "merchant_query must not be empty"},
        )
    if len(normalized) > 120:
        raise HTTPException(
            422,
            detail={
                "error": "invalid_request",
                "message": "merchant_query must contain at most 120 normalized characters",
            },
        )
    return normalized


def normalize_upstream_transaction_page(raw, requested_limit: int, provider_offset: int):
    if not isinstance(raw, dict):
        raise ValueError("Upstream transaction page was malformed")
    container = raw.get("allTransactions")
    if not isinstance(container, dict) or not isinstance(container.get("results"), list):
        raise ValueError("Upstream transaction page was malformed")
    page = normalize_transactions(raw)
    if len(page) > requested_limit:
        raise ValueError("Upstream transaction page exceeded the requested limit")
    total = container.get("totalCount")
    if isinstance(total, bool) or not isinstance(total, int):
        raise ValueError("Upstream transaction total was malformed")
    if total < 0:
        raise ValueError("Upstream transaction total was invalid")
    if page and provider_offset + len(page) > total:
        raise ValueError("Upstream transaction page contradicted its total")
    return page, total


def filter_normalized_transactions(transactions, merchant_query, min_amount, max_amount):
    if merchant_query:
        query = " ".join(merchant_query.casefold().split())
        transactions = [
            transaction
            for transaction in transactions
            if query in " ".join(transaction.merchant.name.casefold().split())
        ]
    if min_amount is not None:
        transactions = [
            transaction
            for transaction in transactions
            if Decimal(str(transaction.amount)) >= min_amount
        ]
    if max_amount is not None:
        transactions = [
            transaction
            for transaction in transactions
            if Decimal(str(transaction.amount)) <= max_amount
        ]
    return transactions


@app.get("/transactions", response_model=TransactionsResponse)
async def get_transactions(
    start_date: Optional[date] = Query(None, description="Inclusive start date"),
    end_date: Optional[date] = Query(None, description="Inclusive end date"),
    account_id: Optional[str] = Query(None),
    category_id: Optional[str] = Query(None),
    merchant_query: Optional[str] = Query(None),
    tag_id: Optional[list[str]] = Query(None),
    min_amount: Optional[Decimal] = Query(None, ge=-MAX_AMOUNT, le=MAX_AMOUNT),
    max_amount: Optional[Decimal] = Query(None, ge=-MAX_AMOUNT, le=MAX_AMOUNT),
    is_pending: Optional[bool] = Query(None),
    is_recurring: Optional[bool] = Query(None),
    needs_review: Optional[bool] = Query(None),
    limit: int = Query(500, ge=1, le=500),
    cursor: Optional[str] = Query(None, description="Opaque cursor returned by the previous page"),
):
    """Fetch transactions with optional filters."""
    if not start_date:
        days = int(os.getenv("DEFAULT_TRANSACTION_DAYS", "90"))
        start_date = (datetime.now() - timedelta(days=days)).date()
    if not end_date:
        end_date = datetime.now().date()
    if end_date and end_date < start_date:
        raise HTTPException(
            400,
            detail={"error": "invalid_date_range", "message": "end_date must be on or after start_date"},
        )
    if (end_date - start_date).days + 1 > MAX_TRANSACTION_DAYS:
        raise HTTPException(
            400,
            detail={
                "error": "invalid_date_range",
                "message": "Transaction queries may cover at most 366 inclusive days",
            },
        )
    if min_amount is not None and max_amount is not None and min_amount > max_amount:
        raise HTTPException(
            400,
            detail={"error": "invalid_amount_range", "message": "min_amount must not exceed max_amount"},
        )
    account_id = normalize_filter_id(account_id, "account_id")
    category_id = normalize_filter_id(category_id, "category_id")
    merchant_query = normalize_merchant_query(merchant_query)
    normalized_tag_ids = []
    for value in tag_id or []:
        normalized = normalize_filter_id(value, "tag_id")
        if normalized not in normalized_tag_ids:
            normalized_tag_ids.append(normalized)
    start_text = start_date.isoformat()
    end_text = end_date.isoformat()
    offset = decode_cursor(cursor)

    if DEMO_MODE:
        raw = DemoProvider.get_transactions(
            start_text,
            end_text,
            MAX_TRANSACTION_SCAN_ITEMS,
            account_id,
            category_id,
            merchant_query,
            normalized_tag_ids,
            min_amount,
            max_amount,
            is_pending,
            is_recurring,
            needs_review,
        )
        provider = "demo"
        results = normalize_transactions(raw)
        total = len(results)
        page = results[offset:offset + limit]
    else:
        client = await get_client()
        try:
            provider_kwargs = {
                "start_date": start_text,
                "end_date": end_text,
                "account_ids": [account_id] if account_id else [],
                "category_ids": [category_id] if category_id else [],
                "tag_ids": normalized_tag_ids,
                "is_pending": is_pending,
                "is_recurring": is_recurring,
            }
            if needs_review is not None:
                if not supports_keyword(client.get_transactions, "needs_review"):
                    raise HTTPException(
                        503,
                        detail={
                            "error": "review_capability_unavailable",
                            "message": "Monarch transaction review is unavailable",
                        },
                    )
                provider_kwargs["needs_review"] = needs_review
            requires_normalized_filtering = (
                merchant_query is not None
                or min_amount is not None
                or max_amount is not None
            )
            if requires_normalized_filtering:
                results = []
                scan_offset = 0
                expected_provider_total = None
                while True:
                    raw = await client.get_transactions(
                        limit=500,
                        offset=scan_offset,
                        **provider_kwargs,
                    )
                    provider_page, provider_total = normalize_upstream_transaction_page(
                        raw,
                        500,
                        scan_offset,
                    )
                    if (
                        expected_provider_total is not None
                        and provider_total != expected_provider_total
                    ):
                        raise ValueError("Upstream transaction total changed during pagination")
                    expected_provider_total = provider_total
                    if provider_total > MAX_TRANSACTION_SCAN_ITEMS:
                        raise HTTPException(
                            400,
                            detail={
                                "error": "transaction_query_too_broad",
                                "message": "Narrow the transaction query before applying merchant or amount filters",
                            },
                        )
                    results.extend(provider_page)
                    if len(results) >= provider_total:
                        break
                    if not provider_page:
                        raise ValueError("Upstream transaction pagination ended unexpectedly")
                    scan_offset += len(provider_page)
                results = filter_normalized_transactions(
                    results,
                    merchant_query,
                    min_amount,
                    max_amount,
                )
                total = len(results)
                page = results[offset:offset + limit]
            else:
                raw = await client.get_transactions(
                    limit=limit,
                    offset=offset,
                    **provider_kwargs,
                )
                page, total = normalize_upstream_transaction_page(raw, limit, offset)
                if not page and offset < total:
                    raise ValueError("Upstream transaction pagination ended unexpectedly")
        except HTTPException:
            raise
        except Exception as e:
            raise upstream_error("transaction", e)
        provider = "live"
    next_offset = offset + len(page)
    return TransactionsResponse(
        provenance=provenance(provider),
        transactions=page,
        total=total,
        page=PageInfo(
            limit=limit,
            next_cursor=encode_cursor(next_offset) if next_offset < total else None,
        ),
    )


@app.get(
    "/transactions/{transaction_id}/splits",
    response_model=TransactionSplitsResponse,
)
async def get_transaction_splits(
    transaction_id: str = PathParam(..., min_length=1, max_length=512),
):
    """Get bounded normalized split detail for one transaction."""
    if DEMO_MODE:
        raw = DemoProvider.get_transaction_splits(transaction_id)
        if raw is None:
            raise HTTPException(
                404,
                detail={
                    "error": "transaction_not_found",
                    "message": f"Transaction {transaction_id} was not found",
                },
            )
        return TransactionSplitsResponse(
            provenance=provenance("demo"),
            transaction_id=transaction_id,
            splits=normalize_transaction_splits(raw),
        )

    client = await get_client()
    try:
        raw = await client.get_transaction_splits(transaction_id)
        transaction = raw.get("getTransaction") if isinstance(raw, dict) else None
        if transaction is None:
            raise HTTPException(
                404,
                detail={
                    "error": "transaction_not_found",
                    "message": f"Transaction {transaction_id} was not found",
                },
            )
        splits = normalize_transaction_splits(raw)
        if len(splits) > MAX_SPLIT_ITEMS:
            raise ValueError("Upstream split detail exceeded the item limit")
        return TransactionSplitsResponse(
            provenance=provenance("live"),
            transaction_id=transaction_id,
            splits=splits,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise upstream_error("transaction splits", e)


@app.get("/transactions/{transaction_id}", response_model=TransactionResponse)
async def get_transaction(
    transaction_id: str = PathParam(..., min_length=1, max_length=512),
):
    """Get a single transaction's details."""
    if DEMO_MODE:
        tx = DemoProvider.get_transaction_detail(transaction_id)
        if tx is None:
            raise HTTPException(
                404,
                detail={
                    "error": "transaction_not_found",
                    "message": f"Transaction {transaction_id} was not found",
                },
            )
        return TransactionResponse(
            provenance=provenance("demo"),
            transaction=normalize_transaction(tx),
        )

    client = await get_client()
    try:
        result = await client.get_transaction_details(transaction_id)
        raw = result.get("getTransaction") if isinstance(result, dict) else None
        if raw is None:
            raise HTTPException(
                404,
                detail={
                    "error": "transaction_not_found",
                    "message": f"Transaction {transaction_id} was not found",
                },
            )
        raw = dict(raw)
        assignee = raw.get("needsReviewByUser")
        if isinstance(assignee, dict) and assignee.get("id"):
            household = result.get("myHousehold") if isinstance(result, dict) else None
            users = household.get("users") if isinstance(household, dict) else None
            if not isinstance(users, list):
                raise ValueError("Upstream review assignee directory was malformed")
            matched_user = next(
                (
                    user
                    for user in users
                    if isinstance(user, dict) and user.get("id") == assignee["id"]
                ),
                None,
            )
            if not isinstance(matched_user, dict) or not matched_user.get("name"):
                raise ValueError("Upstream review assignee was not resolvable")
            raw["reviewAssignee"] = {
                "id": matched_user["id"],
                "name": matched_user["name"],
            }
        category = raw.get("category")
        if isinstance(category, dict) and category.get("id") and not category.get("name"):
            categories = normalize_categories(await client.get_transaction_categories())
            category_name = next(
                (item.name for item in categories if item.id == category["id"]),
                "Uncategorized",
            )
            raw["category"] = {**category, "name": category_name}
        return TransactionResponse(
            provenance=provenance("live"),
            transaction=normalize_transaction(raw),
        )
    except HTTPException:
        raise
    except Exception as e:
        raise upstream_error("transaction detail", e)


def check_error(status: int, code: str, message: str):
    return HTTPException(status, detail={"error": code, "message": message})


def check_journal() -> Journal:
    try:
        return Journal(session_manager.path)
    except Exception:
        raise check_error(503, "journal_unavailable", "Writeback journal is unavailable") from None


def check_operation_response(operation_id: str, row) -> CheckOperationResponse:
    return CheckOperationResponse(
        operation_id=operation_id, type=row[1], status=row[2],
        reconciliation_outcome=row[3],
        reconciliation_basis="operator_asserted" if row[3] else None,
    )


def check_existing_operation(journal: Journal, operation_id: str, fingerprint: str):
    row = journal.get(journal.digest("operation", operation_id))
    if not row:
        return None
    if not hmac.compare_digest(row[0], fingerprint):
        raise check_error(409, "operation_conflict", "Operation identifier has a different request")
    return check_operation_response(operation_id, row)


async def check_snapshot(transaction_ref: str, journal: Journal, client=None):
    try:
        if DEMO_MODE:
            raw = DemoProvider.get_transaction_detail(transaction_ref)
            attachment_ids = list(CHECK_DEMO_ATTACHMENTS.get(transaction_ref, []))
            if raw is not None and transaction_ref in CHECK_DEMO_PAYEES:
                raw["merchant"] = {"name": CHECK_DEMO_PAYEES[transaction_ref]}
        else:
            result = await client.get_transaction_details(transaction_ref, redirect_posted=False)
            raw = result.get("getTransaction") if isinstance(result, dict) else None
            attachment_ids = None
        if raw is None:
            raise check_error(404, "transaction_not_found", "Transaction was not found")
        if not isinstance(raw, dict) or raw.get("id") != transaction_ref:
            raise ValueError()
        pending = raw.get("pending", raw.get("isPending"))
        if not isinstance(pending, bool):
            raise ValueError()
        if pending:
            raise check_error(409, "transaction_ineligible", "Transaction is not posted")
        account = raw.get("account")
        merchant = raw.get("merchant")
        account_ref = account.get("id") if isinstance(account, dict) else None
        payee = merchant.get("name") if isinstance(merchant, dict) else None
        transaction_date = date.fromisoformat(raw["date"])
        raw_amount = raw["amount"]
        if isinstance(raw_amount, bool) or not isinstance(raw_amount, (int, float, Decimal)):
            raise ValueError()
        amount = Decimal(str(raw_amount))
        if (
            not isinstance(account_ref, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", account_ref)
            or not isinstance(payee, str) or not payee.strip() or len(payee) > 120
            or any(ord(c) < 32 or ord(c) == 127 for c in payee)
            or not amount.is_finite() or abs(amount) > MAX_AMOUNT
            or amount * 100 != (amount * 100).to_integral_value()
        ):
            raise ValueError()
        if attachment_ids is None:
            attachment_snapshot = await list_transaction_attachments(client, transaction_ref)
            attachment_ids = [item.id for item in attachment_snapshot.attachments]
        if len(attachment_ids) > 25 or len(set(attachment_ids)) != len(attachment_ids):
            raise ValueError()
        data = {
            "transactionRef": transaction_ref, "accountRef": account_ref,
            "transactionDate": transaction_date.isoformat(), "amountMinor": int(amount * 100),
            "payee": payee, "attachmentIds": sorted(attachment_ids), "pending": pending,
        }
        response = CheckTransactionResponse(
            transaction_ref=transaction_ref, snapshot_token=journal.digest("snapshot", data),
            account_ref=account_ref, transaction_date=transaction_date,
            amount_minor=int(amount * 100), payee=payee,
            attachment_count=len(attachment_ids), eligible=amount < 0,
        )
        return response, data
    except HTTPException:
        raise
    except Exception:
        raise check_error(502, "snapshot_unavailable", "Transaction snapshot is unavailable") from None


@app.get("/check-writebacks/transactions/{transaction_ref}", response_model=CheckTransactionResponse)
async def get_check_transaction(
    transaction_ref: str = PathParam(..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$"),
):
    journal = check_journal()
    client = None if DEMO_MODE else await get_client()
    response, _ = await check_snapshot(transaction_ref, journal, client)
    return response


@app.get("/check-writebacks/operations/{operation_id}", response_model=CheckOperationResponse)
async def get_check_operation(
    response: Response,
    operation_id: str = PathParam(..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$"),
):
    journal = check_journal()
    try:
        row = journal.get(journal.digest("operation", operation_id))
    except Exception:
        raise check_error(503, "journal_unavailable", "Writeback journal is unavailable") from None
    if not row:
        raise check_error(404, "operation_not_found", "Operation was not found")
    response.headers["X-Check-Replay-Only-Supported"] = "1"
    return check_operation_response(operation_id, row)


@app.post("/check-writebacks/operations/{operation_id}", response_model=CheckOperationResponse)
async def create_check_operation(
    update: CheckWritebackRequest,
    operation_id: str = PathParam(..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$"),
):
    journal = check_journal()
    operation_key = journal.digest("operation", operation_id)
    fingerprint = journal.digest("request", update.model_dump(mode="json", by_alias=True))
    lease = _SessionLease(session_manager.path.parent / "check-writeback.lease")
    try:
        lease.acquire()
    except Exception:
        raise check_error(409, "writeback_busy", "Another writeback is in progress") from None
    try:
        existing = check_existing_operation(journal, operation_id, fingerprint)
        if existing is not None:
            return existing
        content = None
        if isinstance(update.action, CheckAttachmentAction):
            try:
                content = base64.b64decode(update.action.content_base64, validate=True)
                signatures = {
                    "application/pdf": b"%PDF-",
                    "image/png": b"\x89PNG\r\n\x1a\n",
                    "image/jpeg": b"\xff\xd8\xff",
                }
                if (not content or len(content) > MAX_UPLOAD_BYTES
                    or base64.b64encode(content).decode("ascii") != update.action.content_base64
                    or not content.startswith(signatures[update.action.content_type])):
                    raise ValueError()
            except (ValueError, binascii.Error):
                raise check_error(422, "invalid_attachment", "Attachment content is invalid") from None
        client = None if DEMO_MODE else await get_client()
        snapshot, before = await check_snapshot(update.transaction_ref, journal, client)
        if not snapshot.eligible:
            raise check_error(409, "transaction_ineligible", "Transaction is not an outgoing payment")
        if not hmac.compare_digest(snapshot.snapshot_token, update.snapshot_token):
            raise check_error(409, "snapshot_mismatch", "Transaction changed; refresh the snapshot")
        kind = update.action.type
        transaction_key = journal.digest("transaction", update.transaction_ref)
        claim = journal.claim(operation_key, transaction_key, fingerprint, kind)
        if claim == "attachment_unresolved":
            raise check_error(409, claim, "A prior attachment outcome must be reconciled")
        if claim == "payee_unresolved":
            raise check_error(409, claim, "A prior payee outcome requires manual investigation")
        status = "unknown"
        try:
            if kind == "payee" and snapshot.payee == update.action.merchant_name:
                status = "unchanged"
            elif kind == "payee":
                if DEMO_MODE:
                    CHECK_DEMO_PAYEES[update.transaction_ref] = update.action.merchant_name
                else:
                    result = await client.update_transaction(
                        update.transaction_ref, merchant_name=update.action.merchant_name
                    )
                    mutation = result.get("updateTransaction") if isinstance(result, dict) else None
                    changed = mutation.get("transaction") if isinstance(mutation, dict) else None
                    merchant = changed.get("merchant") if isinstance(changed, dict) else None
                    if (not isinstance(mutation, dict) or mutation.get("errors")
                        or not isinstance(changed, dict) or changed.get("id") != update.transaction_ref
                        or not isinstance(merchant, dict) or merchant.get("name") != update.action.merchant_name):
                        raise ValueError()
                after, after_data = await check_snapshot(update.transaction_ref, journal, client)
                if (after.payee == update.action.merchant_name
                    and all(before[key] == after_data[key] for key in ("accountRef", "transactionDate", "amountMinor", "pending", "attachmentIds"))):
                    status = "succeeded"
            else:
                extension = RECEIPT_UPLOAD_TYPES[update.action.content_type]
                if DEMO_MODE:
                    attachment_id = journal.digest("demo-attachment", operation_id)
                    CHECK_DEMO_ATTACHMENTS.setdefault(update.transaction_ref, []).append(attachment_id)
                else:
                    attachment = await upload_transaction_attachment(
                        client, update.transaction_ref, filename=f"check{extension}",
                        content_type=update.action.content_type, content=content,
                    )
                    attachment_id = attachment.id
                _, after_data = await check_snapshot(update.transaction_ref, journal, client)
                if (attachment_id not in before["attachmentIds"]
                    and attachment_id in after_data["attachmentIds"]
                    and all(before[key] == after_data[key] for key in ("accountRef", "transactionDate", "amountMinor", "pending", "payee"))
                    and set(after_data["attachmentIds"]) == set(before["attachmentIds"]) | {attachment_id}):
                    status = "succeeded"
        except Exception:
            status = "unknown"
        journal.finish(operation_key, status)
        return check_operation_response(operation_id, journal.get(operation_key))
    except HTTPException:
        raise
    except Exception:
        raise check_error(503, "journal_unavailable", "Writeback journal is unavailable") from None
    finally:
        lease.release()


@app.post("/check-writebacks/operations/{operation_id}/replay", response_model=CheckOperationResponse)
async def replay_check_operation(
    update: CheckWritebackRequest,
    operation_id: str = PathParam(..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$"),
):
    journal = check_journal()
    fingerprint = journal.digest("request", update.model_dump(mode="json", by_alias=True))
    lease = _SessionLease(session_manager.path.parent / "check-writeback.lease")
    try:
        lease.acquire()
    except Exception:
        raise check_error(409, "writeback_busy", "Another writeback is in progress") from None
    try:
        existing = check_existing_operation(journal, operation_id, fingerprint)
        if existing is None:
            raise check_error(404, "operation_not_found", "Operation was not found")
        return existing
    except HTTPException:
        raise
    except Exception:
        raise check_error(503, "journal_unavailable", "Writeback journal is unavailable") from None
    finally:
        lease.release()


@app.post("/check-writebacks/operations/{operation_id}/reconcile", response_model=CheckOperationResponse)
async def reconcile_check_operation(
    update: CheckReconcileRequest,
    operation_id: str = PathParam(..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$"),
):
    journal = check_journal()
    operation_key = journal.digest("operation", operation_id)
    lease = _SessionLease(session_manager.path.parent / "check-writeback.lease")
    try:
        lease.acquire()
    except Exception:
        raise check_error(409, "writeback_busy", "Another writeback is in progress") from None
    try:
        row = journal.get(operation_key)
        if not row:
            raise check_error(404, "operation_not_found", "Operation was not found")
        allowed_outcomes = {
            "attachment": {"attached", "not_attached"},
            "payee": {"applied", "not_applied"},
        }
        if update.outcome not in allowed_outcomes.get(row[1], set()):
            raise check_error(409, "reconciliation_conflict", "Operation cannot be reconciled with this outcome")
        if row[3] == update.outcome:
            return check_operation_response(operation_id, row)
        if not journal.reconcile(operation_key, update.outcome):
            raise check_error(409, "reconciliation_conflict", "Operation cannot be reconciled with this outcome")
        return check_operation_response(operation_id, journal.get(operation_key))
    except HTTPException:
        raise
    except Exception:
        raise check_error(503, "journal_unavailable", "Writeback journal is unavailable") from None
    finally:
        lease.release()


@app.patch("/transactions/{transaction_id}/category", response_model=CategoryUpdateResponse)
async def update_transaction_category(
    update: CategoryUpdate,
    transaction_id: str = PathParam(..., min_length=1, max_length=512),
):
    """Update a transaction's category in Monarch."""
    if DEMO_MODE:
        return CategoryUpdateResponse(
            status="updated",
            transaction_id=transaction_id,
            category_id=update.categoryId,
        )

    client = await get_client()
    try:
        result = await client.update_transaction(
            transaction_id,
            category_id=update.categoryId,
        )
        mutation = result.get("updateTransaction", {}) if isinstance(result, dict) else {}
        errors = mutation.get("errors") or []
        transaction = mutation.get("transaction") or {}
        category = transaction.get("category") or {}
        if errors or category.get("id") != update.categoryId:
            raise RuntimeError("Monarch rejected the category update")
        return CategoryUpdateResponse(
            status="updated",
            transaction_id=transaction_id,
            category_id=update.categoryId,
        )
    except Exception as e:
        raise upstream_error("category update", e)


@app.patch(
    "/transactions/{transaction_id}/merchant",
    response_model=MerchantUpdateResponse,
)
async def update_transaction_merchant(
    update: MerchantUpdate,
    transaction_id: str = PathParam(..., min_length=1, max_length=512),
):
    """Update and verify one transaction's normalized merchant/payee name."""
    if DEMO_MODE:
        return MerchantUpdateResponse(
            status="updated",
            transaction_id=transaction_id,
            merchant_name=update.merchantName,
        )

    client = await get_client()
    try:
        result = await client.update_transaction(
            transaction_id,
            merchant_name=update.merchantName,
        )
        mutation = result.get("updateTransaction", {}) if isinstance(result, dict) else {}
        errors = mutation.get("errors") or []
        transaction = mutation.get("transaction") or {}
        merchant = transaction.get("merchant") or {}
        if errors or merchant.get("name") != update.merchantName:
            raise RuntimeError("Monarch rejected the merchant update")
        return MerchantUpdateResponse(
            status="updated",
            transaction_id=transaction_id,
            merchant_name=update.merchantName,
        )
    except Exception as e:
        raise upstream_error("merchant update", e)


@app.patch(
    "/transactions/{transaction_id}/review",
    response_model=TransactionReviewResponse,
)
async def mark_transaction_reviewed(
    update: TransactionReviewUpdate,
    transaction_id: str = PathParam(..., min_length=1, max_length=512),
):
    """Mark one transaction reviewed in Monarch and verify the authoritative result."""
    if DEMO_MODE:
        return TransactionReviewResponse(
            status="reviewed",
            transaction_id=transaction_id,
        )

    client = await get_client()
    try:
        update_transaction = getattr(client, "update_transaction", None)
        if not callable(update_transaction) or not supports_keyword(
            update_transaction,
            "reviewed",
        ):
            raise HTTPException(
                503,
                detail={
                    "error": "review_capability_unavailable",
                    "message": "Monarch transaction review is unavailable",
                },
            )
        result = await update_transaction(
            transaction_id,
            reviewed=update.reviewed,
        )
        mutation = result.get("updateTransaction", {}) if isinstance(result, dict) else {}
        errors = mutation.get("errors") or []
        transaction = mutation.get("transaction") or {}
        if errors or transaction.get("needsReview") is not False:
            raise RuntimeError("Monarch did not verify the reviewed state")
        return TransactionReviewResponse(
            status="reviewed",
            transaction_id=transaction_id,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise upstream_error("transaction review update", e)


@app.get("/categories", response_model=CategoriesResponse)
async def get_categories():
    """List all transaction categories."""
    if DEMO_MODE:
        try:
            categories = normalize_categories(DemoProvider.get_categories())
        except Exception as e:
            raise upstream_error("category", e)
        return CategoriesResponse(
            provenance=provenance("demo"),
            categories=categories,
        )

    client = await get_client()
    try:
        categories = await client.get_transaction_categories()
        return CategoriesResponse(
            provenance=provenance("live"),
            categories=normalize_categories(categories),
        )
    except Exception as e:
        raise upstream_error("category", e)


@app.get("/category-groups", response_model=CategoryGroupsResponse)
async def get_category_groups():
    """List the bounded transaction category-group reference set."""
    if DEMO_MODE:
        try:
            groups = normalize_category_groups(DemoProvider.get_category_groups())
        except Exception as e:
            raise upstream_error("category group", e)
        return CategoryGroupsResponse(
            provenance=provenance("demo"),
            category_groups=groups,
        )

    client = await get_client()
    try:
        groups = await client.get_transaction_category_groups()
        return CategoryGroupsResponse(
            provenance=provenance("live"),
            category_groups=normalize_category_groups(groups),
        )
    except Exception as e:
        raise upstream_error("category group", e)


@app.get("/tags", response_model=TransactionTagsResponse)
async def get_transaction_tags():
    """List the bounded transaction-tag reference set."""
    if DEMO_MODE:
        try:
            tags = normalize_transaction_tags(DemoProvider.get_transaction_tags())
        except Exception as e:
            raise upstream_error("transaction tag", e)
        return TransactionTagsResponse(
            provenance=provenance("demo"),
            tags=tags,
        )

    client = await get_client()
    try:
        tags = await client.get_transaction_tags()
        return TransactionTagsResponse(
            provenance=provenance("live"),
            tags=normalize_transaction_tags(tags),
        )
    except Exception as e:
        raise upstream_error("transaction tag", e)


@app.post("/tags", response_model=TransactionTagCreateResponse)
async def create_transaction_tag(create: TransactionTagCreate):
    """Create and verify one bounded transaction tag."""
    normalized_name = " ".join(create.name.split())
    if normalized_name != create.name:
        raise HTTPException(
            422,
            detail={
                "error": "invalid_request",
                "message": "Transaction tag name must use normalized whitespace",
            },
        )
    if DEMO_MODE:
        try:
            tag = DemoProvider.create_transaction_tag(normalized_name)
            normalized = normalize_transaction_tags({"tags": [tag]})[0]
            return TransactionTagCreateResponse(status="created", tag=normalized)
        except ValueError:
            raise HTTPException(
                409,
                detail={
                    "error": "transaction_tag_collision",
                    "message": "A transaction tag with this name already exists",
                },
            )

    client = await get_client()
    try:
        create_tag = getattr(client, "create_transaction_tag", None)
        if not callable(create_tag):
            raise HTTPException(
                503,
                detail={
                    "error": "tag_create_capability_unavailable",
                    "message": "Monarch transaction tag creation is unavailable",
                },
            )
        result = await create_tag(normalized_name, create.color)
        mutation = result.get("createTransactionTag", {}) if isinstance(result, dict) else {}
        errors = mutation.get("errors") or []
        created = mutation.get("tag") or {}
        tag_id = created.get("id")
        if errors or not tag_id or created.get("name") != normalized_name:
            raise RuntimeError("Monarch rejected the transaction tag creation")
        tags = normalize_transaction_tags(await client.get_transaction_tags())
        verified = next(
            (tag for tag in tags if tag.id == tag_id and tag.name == normalized_name),
            None,
        )
        if verified is None:
            raise RuntimeError("Monarch did not verify the created transaction tag")
        return TransactionTagCreateResponse(status="created", tag=verified)
    except HTTPException:
        raise
    except Exception as e:
        raise upstream_error("transaction tag creation", e)


@app.patch(
    "/transactions/{transaction_id}/tags",
    response_model=TransactionTagsUpdateResponse,
)
async def update_transaction_tags(
    update: TransactionTagsUpdate,
    transaction_id: str = PathParam(..., min_length=1, max_length=512),
):
    """Replace transaction tags only when the caller's complete read state is current."""
    lock = TRANSACTION_TAG_UPDATE_LOCKS[
        hash(transaction_id) % len(TRANSACTION_TAG_UPDATE_LOCKS)
    ]
    async with lock:
        return await _update_transaction_tags_locked(update, transaction_id)


async def _update_transaction_tags_locked(
    update: TransactionTagsUpdate,
    transaction_id: str,
):
    if (
        len(set(update.tag_ids)) != len(update.tag_ids)
        or len(set(update.expected_tag_ids)) != len(update.expected_tag_ids)
    ):
        raise HTTPException(
            422,
            detail={
                "error": "invalid_request",
                "message": "Transaction tag IDs must be unique",
            },
        )

    if DEMO_MODE:
        transaction = DemoProvider.get_transaction_detail(transaction_id)
        if transaction is None:
            raise HTTPException(
                404,
                detail={
                    "error": "transaction_not_found",
                    "message": "Transaction was not found",
                },
            )
        current_ids = sorted(tag["id"] for tag in transaction["tags"])
        if current_ids != sorted(update.expected_tag_ids):
            raise HTTPException(
                409,
                detail={
                    "error": "transaction_tag_drift",
                    "message": "Transaction tags changed; reconcile before retrying",
                },
            )
        try:
            DemoProvider.set_transaction_tags(transaction_id, update.tag_ids)
            verified = normalize_transaction(
                DemoProvider.get_transaction_detail(transaction_id)
            ).tag_references
        except Exception as e:
            raise upstream_error("transaction tag update", e)
        if sorted(tag.id for tag in verified) != sorted(update.tag_ids):
            raise HTTPException(
                502,
                detail={
                    "error": "transaction_tag_verification_failed",
                    "message": "Monarch did not verify the transaction tag update",
                },
            )
        return TransactionTagsUpdateResponse(
            status="updated",
            transaction_id=transaction_id,
            tag_references=verified,
        )

    client = await get_client()
    try:
        set_tags = getattr(client, "set_transaction_tags", None)
        if not callable(set_tags):
            raise HTTPException(
                503,
                detail={
                    "error": "tag_update_capability_unavailable",
                    "message": "Monarch transaction tag updates are unavailable",
                },
            )
        before_result = await client.get_transaction_details(transaction_id)
        before_raw = (
            before_result.get("getTransaction")
            if isinstance(before_result, dict)
            else None
        )
        if before_raw is None:
            raise HTTPException(
                404,
                detail={
                    "error": "transaction_not_found",
                    "message": "Transaction was not found",
                },
            )
        before = normalize_transaction(before_raw)
        if sorted(tag.id for tag in before.tag_references) != sorted(update.expected_tag_ids):
            raise HTTPException(
                409,
                detail={
                    "error": "transaction_tag_drift",
                    "message": "Transaction tags changed; reconcile before retrying",
                },
            )
        result = await set_tags(transaction_id, update.tag_ids)
        mutation = result.get("setTransactionTags", {}) if isinstance(result, dict) else {}
        errors = mutation.get("errors") or []
        transaction = mutation.get("transaction") or {}
        mutation_ids = sorted(
            tag.get("id") for tag in transaction.get("tags", []) if isinstance(tag, dict)
        )
        if errors or mutation_ids != sorted(update.tag_ids):
            raise RuntimeError("Monarch rejected the transaction tag update")
        verified_result = await client.get_transaction_details(transaction_id)
        verified_raw = (
            verified_result.get("getTransaction")
            if isinstance(verified_result, dict)
            else None
        )
        if verified_raw is None:
            raise RuntimeError("Monarch did not return the updated transaction")
        verified = normalize_transaction(verified_raw).tag_references
        if sorted(tag.id for tag in verified) != sorted(update.tag_ids):
            raise HTTPException(
                502,
                detail={
                    "error": "transaction_tag_verification_failed",
                    "message": "Monarch did not verify the transaction tag update",
                },
            )
        return TransactionTagsUpdateResponse(
            status="updated",
            transaction_id=transaction_id,
            tag_references=verified,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise upstream_error("transaction tag update", e)


@app.get("/accounts", response_model=AccountsResponse)
async def get_accounts():
    """List all connected accounts."""
    if DEMO_MODE:
        try:
            accounts = normalize_accounts(DemoProvider.get_accounts())
        except Exception as e:
            raise upstream_error("account", e)
        return AccountsResponse(
            provenance=provenance("demo"),
            accounts=accounts,
        )

    client = await get_client()
    try:
        accounts = await client.get_accounts()
        return AccountsResponse(
            provenance=provenance("live"),
            accounts=normalize_accounts(accounts),
        )
    except Exception as e:
        raise upstream_error("account", e)


@app.get("/recurring", response_model=RecurringResponse)
async def get_recurring():
    """List recurring/subscription transactions."""
    if DEMO_MODE:
        try:
            recurring = normalize_recurring(DemoProvider.get_recurring())
        except Exception as e:
            raise upstream_error("recurring transaction", e)
        return RecurringResponse(
            provenance=provenance("demo"),
            recurring=recurring,
        )

    client = await get_client()
    try:
        recurring = await client.get_recurring_transactions()
        return RecurringResponse(
            provenance=provenance("live"),
            recurring=normalize_recurring(recurring),
        )
    except Exception as e:
        raise upstream_error("recurring transaction", e)


@app.get("/cashflow", response_model=CashflowResponse)
async def get_cashflow(
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
):
    """Get cash flow summary (income vs expenses)."""
    if not start_date:
        start_date = datetime.now().replace(day=1).date()
    if not end_date:
        end_date = datetime.now().date()
    if end_date < start_date:
        raise HTTPException(
            400,
            detail={"error": "invalid_date_range", "message": "end_date must be on or after start_date"},
        )
    start_text = start_date.isoformat()
    end_text = end_date.isoformat()

    if DEMO_MODE:
        return normalize_cashflow(
            DemoProvider.get_cashflow(start_text, end_text),
            start_text,
            end_text,
            "demo",
        )

    client = await get_client()
    try:
        cashflow = await client.get_cashflow(start_date=start_text, end_date=end_text)
        return normalize_cashflow(cashflow, start_text, end_text, "live")
    except Exception as e:
        raise upstream_error("cash flow", e)


@app.get("/budgets", response_model=BudgetsResponse)
async def get_budgets():
    """Get budget status per category."""
    today = datetime.now().date()
    period_start = today.replace(day=1)
    next_month = (
        period_start.replace(year=period_start.year + 1, month=1)
        if period_start.month == 12
        else period_start.replace(month=period_start.month + 1)
    )
    period_end = next_month - timedelta(days=1)

    if DEMO_MODE:
        try:
            budgets = normalize_budgets(DemoProvider.get_budgets(), period_start)
        except Exception as e:
            raise upstream_error("budget", e)
        return BudgetsResponse(
            provenance=provenance("demo"),
            period_start=period_start,
            period_end=period_end,
            budgets=budgets,
        )

    client = await get_client()
    try:
        budgets = await client.get_budgets(
            start_date=period_start.isoformat(),
            end_date=period_end.isoformat(),
        )
        return BudgetsResponse(
            provenance=provenance("live"),
            period_start=period_start,
            period_end=period_end,
            budgets=normalize_budgets(budgets, period_start),
        )
    except Exception as e:
        raise upstream_error("budget", e)


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import argparse
    import uvicorn

    parser = argparse.ArgumentParser(description="Monarch Money Bridge Service")
    parser.add_argument("--setup", action="store_true", help="Interactive first-time login")
    parser.add_argument("--demo", action="store_true", help="Run with mock data (no credentials needed)")
    parser.add_argument("--port", type=int, default=None, help="Override port")
    args = parser.parse_args()

    if args.demo:
        DEMO_MODE = True
        os.environ["DEMO_MODE"] = "true"

    if args.setup:
        async def setup():
            client = create_monarch_client()
            await client.interactive_login()
            session_manager.establish(client)
            print("Bridge authentication configured")

        asyncio.run(setup())
    else:
        host = SETTINGS.host
        port = args.port or SETTINGS.port
        logger.info("Starting Monarch Bridge on %s:%d (demo=%s)", host, port, DEMO_MODE)
        uvicorn.run(app, host=host, port=port, access_log=False)
