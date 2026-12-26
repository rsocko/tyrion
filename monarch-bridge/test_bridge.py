"""
Smoke tests for the Monarch Bridge service in demo mode.
Tests verify endpoint shapes and response codes without needing real credentials.
"""

import asyncio
import hashlib
import os
from calendar import monthrange
from datetime import date
import inspect
from unittest.mock import AsyncMock

# Force demo mode before importing the app
os.environ["DEMO_MODE"] = "true"

import pytest
from httpx import ASGITransport, AsyncClient

from contract import (
    CONTRACT_VERSION,
    MAX_ACCOUNTS,
    MAX_BUDGET_ROWS,
    MAX_CATEGORIES,
    MAX_CATEGORY_GROUPS,
    MAX_RECURRING_OBLIGATIONS,
    MAX_RECEIPTS,
    MAX_TRANSACTION_DESCRIPTOR_BYTES,
    MAX_TRANSACTION_DESCRIPTORS,
    MAX_TRANSACTION_TAGS,
    SUPPORTED_CONTRACT_VERSIONS,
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
)
import main as main_module
from main import app
from receipt_probe import (
    AttachmentMetadata,
    DownloadedAttachment,
    ReceiptPage as AdapterReceiptPage,
    ReceiptProbeError,
    ReceiptRecord,
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def assert_contract(resp):
    assert resp.headers["x-monarch-contract-version"] == CONTRACT_VERSION
    assert resp.json()["contractVersion"] == CONTRACT_VERSION


def probe_receipt(
    *,
    receipt_id="receipt-invented",
    status="completed",
    linked_transaction_id=None,
    with_attachment=True,
    filename="private-filename.png",
):
    return ReceiptRecord(
        id=receipt_id,
        source="upload",
        status=status,
        created_at="2026-10-10T12:00:00Z",
        linked_transaction_id=linked_transaction_id,
        attachments=(
            (
                AttachmentMetadata(
                    id="attachment-invented",
                    filename=filename,
                    extension="png",
                    size_bytes=8,
                    download_available=True,
                    _asset_url="https://res.cloudinary.com/private/signed",
                ),
            )
            if with_attachment
            else ()
        ),
    )


@pytest.mark.anyio
async def test_contract_version(client):
    resp = await client.get("/contract")
    assert resp.status_code == 200
    assert_contract(resp)
    assert resp.json()["supportedVersions"] == SUPPORTED_CONTRACT_VERSIONS


@pytest.mark.anyio
async def test_health(client):
    resp = await client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["mode"] == "demo"
    assert data["authenticated"] is True
    assert data["authState"] == "connected"
    assert data["reachable"] is True
    assert_contract(resp)


@pytest.mark.anyio
async def test_root_returns_health(client):
    resp = await client.get("/")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["mode"] == "demo"
    assert data["authState"] == "connected"
    assert_contract(resp)


@pytest.mark.anyio
async def test_sync(client):
    resp = await client.post("/sync?days=30")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "complete"
    assert data["provenance"]["provider"] == "demo"
    assert data["transactionsFetched"] > 0
    assert data["accountsSynced"] == 4
    assert "syncedAt" in data
    assert data["dateRange"]["start"] is not None
    assert data["dateRange"]["end"] is not None
    assert_contract(resp)


@pytest.mark.anyio
async def test_transactions(client):
    resp = await client.get("/transactions?limit=10")
    assert resp.status_code == 200
    data = resp.json()
    assert set(data) == {
        "contractVersion", "provenance", "transactions", "total", "page",
    }
    assert set(data["provenance"]) == {"provider", "fetchedAt"}
    assert set(data["page"]) == {"limit", "nextCursor"}
    assert "transactions" in data
    assert "total" in data
    assert len(data["transactions"]) <= 10
    assert data["page"]["limit"] == 10
    # Verify transaction shape
    if data["transactions"]:
        tx = data["transactions"][0]
        assert "id" in tx
        assert "date" in tx
        assert "amount" in tx
        assert "merchant" in tx
        assert "category" in tx
        assert "account" in tx
        assert set(tx) == {
            "id", "date", "amount", "merchant", "businessContext",
            "category", "account",
            "isPending", "isRecurring", "reviewStatus", "reviewAssignee",
            "statementDescriptors", "notes", "tags", "tagReferences",
        }
        assert set(tx["merchant"]) == {"name", "logoUrl"}
        assert set(tx["account"]) == {"id", "displayName", "mask"}
        assert tx["tags"] == ["Household"]
        assert tx["tagReferences"] == [{
            "id": "tag-household",
            "name": "Household",
        }]
    assert_contract(resp)


@pytest.mark.anyio
async def test_transactions_enforce_mission_control_page_limit(client):
    accepted = await client.get("/transactions?limit=500")
    rejected = await client.get("/transactions?limit=501")

    assert accepted.status_code == 200
    assert accepted.json()["page"]["limit"] == 500
    assert_contract(accepted)
    assert rejected.status_code == 422
    assert rejected.json()["error"]["code"] == "invalid_request"
    assert_contract(rejected)


@pytest.mark.anyio
async def test_transactions_filter_by_account(client):
    resp = await client.get("/transactions?account_id=acc-checking-001&limit=5")
    assert resp.status_code == 200
    data = resp.json()
    for tx in data["transactions"]:
        assert tx["account"]["id"] == "acc-checking-001"


@pytest.mark.anyio
async def test_transactions_filter_by_category(client):
    resp = await client.get("/transactions?category_id=cat-groceries&limit=5")
    assert resp.status_code == 200
    data = resp.json()
    for tx in data["transactions"]:
        assert tx["category"]["id"] == "cat-groceries"


@pytest.mark.anyio
async def test_transactions_apply_bounded_inquiry_filters(client):
    response = await client.get(
        "/transactions",
        params=[
            ("start_date", "2026-08-01"),
            ("end_date", "2026-08-10"),
            ("merchant_query", "  whole   foods "),
            ("tag_id", "tag-household"),
            ("min_amount", "-200"),
            ("max_amount", "-1"),
            ("is_pending", "false"),
            ("is_recurring", "false"),
            ("limit", "500"),
        ],
    )

    assert response.status_code == 200
    data = response.json()
    assert data["transactions"]
    assert data["total"] == len(data["transactions"])
    for transaction in data["transactions"]:
        assert "whole foods" in transaction["merchant"]["name"].casefold()
        assert -200 <= transaction["amount"] <= -1
        assert transaction["isPending"] is False
        assert transaction["isRecurring"] is False
        assert "Household" in transaction["tags"]


@pytest.mark.anyio
async def test_transactions_support_repeated_unique_tag_filters(client):
    response = await client.get(
        "/transactions",
        params=[
            ("start_date", "2026-08-01"),
            ("end_date", "2026-08-31"),
            ("tag_id", "tag-subscription"),
            ("tag_id", "tag-subscription"),
        ],
    )

    assert response.status_code == 200
    assert response.json()["transactions"]
    assert all(
        "Subscription" in transaction["tags"]
        for transaction in response.json()["transactions"]
    )


@pytest.mark.anyio
async def test_transactions_filter_by_authoritative_review_state(client):
    response = await client.get("/transactions?needs_review=true&limit=500")

    assert response.status_code == 200
    assert response.json()["transactions"]
    assert all(
        transaction["reviewStatus"] == "needs_review"
        for transaction in response.json()["transactions"]
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("query", "status", "code"),
    [
        ("unknown=true", 400, "invalid_request"),
        ("limit=1&limit=2", 400, "invalid_request"),
        ("is_pending=1", 422, "invalid_request"),
        ("is_recurring=yes", 422, "invalid_request"),
        ("needs_review=yes", 422, "invalid_request"),
        ("merchant_query=%20%20", 422, "invalid_request"),
        ("account_id=%20%20", 422, "invalid_request"),
        ("tag_id=%20%20", 422, "invalid_request"),
        (f"tag_id={'x' * 513}", 422, "invalid_request"),
        ("min_amount=2&max_amount=1", 400, "invalid_amount_range"),
        ("min_amount=1000000000", 422, "invalid_request"),
        ("start_date=2025-01-01&end_date=2026-01-02", 400, "invalid_date_range"),
    ],
)
async def test_transactions_reject_invalid_bounded_queries(client, query, status, code):
    response = await client.get(f"/transactions?{query}")

    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert_contract(response)


@pytest.mark.anyio
async def test_transactions_accept_366_inclusive_days(client):
    response = await client.get(
        "/transactions?start_date=2025-01-01&end_date=2026-01-01&limit=1",
    )

    assert response.status_code == 200


@pytest.mark.anyio
async def test_transactions_coalesce_repeated_tag_values(client):
    response = await client.get(
        "/transactions",
        params=[("tag_id", "tag-household")] * 21,
    )

    assert response.status_code == 200


@pytest.mark.anyio
async def test_transactions_limit_unique_tag_values(client):
    response = await client.get(
        "/transactions",
        params=[("tag_id", f"tag-{index}") for index in range(21)],
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"


@pytest.mark.anyio
async def test_transactions_bound_normalized_merchant_text(client):
    accepted = await client.get(
        "/transactions",
        params={"merchant_query": f"{' ' * 121}Whole Foods"},
    )
    rejected = await client.get(
        "/transactions",
        params={"merchant_query": "x" * 121},
    )

    assert accepted.status_code == 200
    assert rejected.status_code == 422
    assert rejected.json()["error"]["code"] == "invalid_request"


@pytest.mark.anyio
async def test_transactions_bound_normalized_account_and_category_ids(client):
    account = await client.get(
        "/transactions",
        params={"account_id": f"{' ' * 513}acc-checking-001"},
    )
    category = await client.get(
        "/transactions",
        params={"category_id": f"{' ' * 513}cat-groceries"},
    )
    rejected = await client.get(
        "/transactions",
        params={"account_id": "x" * 513},
    )

    assert account.status_code == 200
    assert category.status_code == 200
    assert rejected.status_code == 422
    assert rejected.json()["error"]["code"] == "invalid_request"


@pytest.mark.anyio
async def test_transaction_detail_not_found(client):
    resp = await client.get("/transactions/nonexistent-id")
    assert resp.status_code == 404
    assert resp.json() == {
        "contractVersion": CONTRACT_VERSION,
        "error": {
            "code": "transaction_not_found",
            "message": "Transaction nonexistent-id was not found",
        },
    }


@pytest.mark.anyio
async def test_transaction_detail(client):
    resp = await client.get("/transactions/tx-1000")
    assert resp.status_code == 200
    assert resp.json()["transaction"]["id"] == "tx-1000"
    assert_contract(resp)


@pytest.mark.anyio
async def test_transaction_split_detail(client):
    response = await client.get("/transactions/tx-1000/splits")

    assert response.status_code == 200
    data = response.json()
    assert set(data) == {"contractVersion", "provenance", "transactionId", "splits"}
    assert data["transactionId"] == "tx-1000"
    assert len(data["splits"]) == 2
    assert set(data["splits"][0]) == {"id", "amount", "merchantName", "category"}
    assert round(sum(split["amount"] for split in data["splits"]), 2) == round(
        (await client.get("/transactions/tx-1000")).json()["transaction"]["amount"],
        2,
    )
    assert_contract(response)


@pytest.mark.anyio
async def test_transaction_split_detail_not_found(client):
    response = await client.get("/transactions/nonexistent-id/splits")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "transaction_not_found"
    assert_contract(response)


@pytest.mark.anyio
async def test_transaction_detail_routes_reject_unknown_queries(client):
    detail = await client.get("/transactions/tx-1000?fresh=true")
    splits = await client.get("/transactions/tx-1000/splits?include_notes=true")

    assert detail.status_code == 400
    assert splits.status_code == 400
    assert detail.json()["error"]["code"] == "invalid_request"
    assert splits.json()["error"]["code"] == "invalid_request"


@pytest.mark.anyio
async def test_transaction_cursor_and_invalid_cursor(client):
    first = await client.get("/transactions?limit=1")
    cursor = first.json()["page"]["nextCursor"]
    assert cursor
    second = await client.get(f"/transactions?limit=1&cursor={cursor}")
    assert second.status_code == 200
    assert second.json()["transactions"][0]["id"] != first.json()["transactions"][0]["id"]

    invalid = await client.get("/transactions?cursor=not-a-cursor")
    assert invalid.status_code == 400
    assert invalid.json()["error"]["code"] == "invalid_cursor"

    oversized = await client.get(f"/transactions?cursor={'A' * 129}")
    assert oversized.status_code == 400
    assert oversized.json()["error"]["code"] == "invalid_cursor"
    assert_contract(oversized)


@pytest.mark.anyio
async def test_invalid_query_error_contract(client):
    resp = await client.get("/transactions?start_date=not-a-date")
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "invalid_request"
    assert_contract(resp)


@pytest.mark.anyio
async def test_unknown_route_error_contract(client):
    resp = await client.get("/missing")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "not_found"
    assert_contract(resp)


@pytest.mark.anyio
async def test_update_category(client):
    resp = await client.patch(
        "/transactions/tx-1000/category",
        json={"categoryId": "cat-restaurants"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "updated"
    assert data["transactionId"] == "tx-1000"
    assert data["categoryId"] == "cat-restaurants"
    assert set(data) == {
        "contractVersion", "status", "transactionId", "categoryId",
    }
    assert_contract(resp)


@pytest.mark.anyio
async def test_update_category_rejects_extra_fields(client):
    resp = await client.patch(
        "/transactions/tx-1000/category",
        json={"categoryId": "cat-restaurants", "unexpected": True},
    )

    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "invalid_request"
    assert_contract(resp)


@pytest.mark.anyio
async def test_accounts(client):
    resp = await client.get("/accounts")
    assert resp.status_code == 200
    data = resp.json()
    assert "accounts" in data
    assert len(data["accounts"]) == 4
    acc = data["accounts"][0]
    assert "id" in acc
    assert "displayName" in acc
    assert "currentBalance" in acc
    assert data["provenance"]["provider"] == "demo"


@pytest.mark.anyio
async def test_categories(client):
    resp = await client.get("/categories")
    assert resp.status_code == 200
    data = resp.json()
    assert "categories" in data
    assert len(data["categories"]) > 0
    cat = data["categories"][0]
    assert set(cat) == {"id", "name", "groupId", "group", "icon", "isActive"}
    assert cat["groupId"]
    assert cat["isActive"] is True


@pytest.mark.anyio
async def test_category_groups(client):
    resp = await client.get("/category-groups")

    assert resp.status_code == 200
    assert resp.json()["categoryGroups"][0] == {
        "id": "group-food",
        "name": "Food & Drink",
        "isActive": True,
    }
    assert_contract(resp)


@pytest.mark.anyio
async def test_transaction_tags(client):
    resp = await client.get("/tags")

    assert resp.status_code == 200
    assert resp.json()["tags"][0] == {
        "id": "tag-household",
        "name": "Household",
        "isActive": True,
    }
    assert_contract(resp)


@pytest.mark.anyio
async def test_create_transaction_tag_is_verified_and_rejects_collisions(client):
    created = await client.post(
        "/tags",
        json={"name": "Kid: Synthetic", "color": "#19D2A5"},
    )
    try:
        assert created.status_code == 200
        assert created.json()["status"] == "created"
        assert created.json()["tag"]["name"] == "Kid: Synthetic"
        assert_contract(created)

        listed = await client.get("/tags")
        assert created.json()["tag"] in listed.json()["tags"]

        collision = await client.post(
            "/tags",
            json={"name": "Kid: Synthetic", "color": "#19D2A5"},
        )
        assert collision.status_code == 409
        assert collision.json()["error"]["code"] == "transaction_tag_collision"
        assert_contract(collision)
    finally:
        main_module.DemoProvider.TRANSACTION_TAGS = [
            tag
            for tag in main_module.DemoProvider.TRANSACTION_TAGS
            if tag["name"] != "Kid: Synthetic"
        ]


@pytest.mark.anyio
async def test_update_transaction_tags_preserves_complete_set_and_verifies_readback(
    client,
):
    main_module.DemoProvider.TRANSACTION_TAG_OVERRIDES.pop("tx-1000", None)
    response = await client.patch(
        "/transactions/tx-1000/tags",
        json={
            "tagIds": ["tag-household", "tag-reimbursable"],
            "expectedTagIds": ["tag-household"],
        },
    )
    try:
        assert response.status_code == 200
        assert response.json()["status"] == "updated"
        assert response.json()["tagReferences"] == [
            {"id": "tag-household", "name": "Household"},
            {"id": "tag-reimbursable", "name": "Reimbursable"},
        ]
        assert_contract(response)

        detail = await client.get("/transactions/tx-1000")
        assert detail.json()["transaction"]["tagReferences"] == response.json()[
            "tagReferences"
        ]
    finally:
        main_module.DemoProvider.TRANSACTION_TAG_OVERRIDES.pop("tx-1000", None)


@pytest.mark.anyio
async def test_update_transaction_tags_surfaces_drift_without_mutating(client):
    main_module.DemoProvider.TRANSACTION_TAG_OVERRIDES.pop("tx-1000", None)
    response = await client.patch(
        "/transactions/tx-1000/tags",
        json={
            "tagIds": ["tag-reimbursable"],
            "expectedTagIds": [],
        },
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "transaction_tag_drift"
    assert_contract(response)
    detail = await client.get("/transactions/tx-1000")
    assert detail.json()["transaction"]["tagReferences"] == [
        {"id": "tag-household", "name": "Household"}
    ]


@pytest.mark.anyio
async def test_recurring(client):
    resp = await client.get("/recurring")
    assert resp.status_code == 200
    data = resp.json()
    assert "recurring" in data
    assert len(data["recurring"]) > 0
    rec = data["recurring"][0]
    assert "merchant" in rec
    assert "amount" in rec
    assert "frequency" in rec


@pytest.mark.anyio
async def test_cashflow(client):
    resp = await client.get("/cashflow")
    assert resp.status_code == 200
    data = resp.json()
    assert "income" in data
    assert "expenses" in data
    assert "net" in data
    assert data["income"] > 0
    assert data["expenses"] < 0


@pytest.mark.anyio
async def test_budgets(client):
    resp = await client.get("/budgets")
    assert resp.status_code == 200
    data = resp.json()
    period_start = date.fromisoformat(data["periodStart"])
    period_end = date.fromisoformat(data["periodEnd"])
    assert period_start.day == 1
    assert period_end.day == monthrange(period_end.year, period_end.month)[1]
    assert (period_start.year, period_start.month) == (period_end.year, period_end.month)
    assert "budgets" in data
    assert len(data["budgets"]) > 0
    budget = data["budgets"][0]
    assert "category" in budget
    assert "budgeted" in budget
    assert "spent" in budget
    assert "remaining" in budget
    assert "percentUsed" in budget


@pytest.mark.anyio
async def test_openapi_docs(client):
    """Verify /docs is served (FastAPI auto-generates this)."""
    resp = await client.get("/docs")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]


@pytest.mark.anyio
async def test_openapi_json(client):
    """Verify OpenAPI schema is accessible."""
    resp = await client.get("/openapi.json")
    assert resp.status_code == 200
    schema = resp.json()
    assert schema["info"]["title"] == "Monarch Bridge"
    assert "/sync" in schema["paths"]
    assert "/transactions" in schema["paths"]
    assert "/contract" in schema["paths"]
    public_paths = {
        "/contract", "/health", "/auth/login", "/auth/login-with-cookies",
        "/auth/status", "/auth/logout", "/sync", "/transactions",
        "/transactions/{transaction_id}", "/transactions/{transaction_id}/splits",
        "/transactions/{transaction_id}/category",
        "/transactions/{transaction_id}/merchant",
        "/transactions/{transaction_id}/review",
        "/transactions/{transaction_id}/tags",
        "/categories", "/category-groups", "/tags", "/accounts", "/recurring",
        "/cashflow", "/budgets",
        "/receipts", "/receipts/{receipt_id}",
        "/receipts/{receipt_id}/content",
        "/receipts/{receipt_id}/attachments/{attachment_id}/content",
        "/receipts/{receipt_id}/match",
        "/check-writebacks/transactions/{transaction_ref}",
        "/check-writebacks/operations/{operation_id}",
        "/check-writebacks/operations/{operation_id}/replay",
        "/check-writebacks/operations/{operation_id}/reconcile",
    }
    assert set(schema["paths"]) == public_paths
    assert not any(
        "TransactionRule" in model_name
        for model_name in schema["components"]["schemas"]
    )
    serialized_schema = repr(schema)
    for upstream_field in (
        "merchantCriteriaUseOriginalStatement",
        "merchantCriteria",
        "originalStatementCriteria",
        "merchantNameCriteria",
        "amountCriteria",
        "categoryIds",
        "accountIds",
        "criteriaOwnerIsJoint",
        "criteriaOwnerUserIds",
        "criteriaOwnerUsers",
        "criteriaBusinessEntityIds",
        "criteriaBusinessEntityIsUnassigned",
        "criteriaBusinessEntities",
        "setMerchantAction",
        "setCategoryAction",
        "addTagsAction",
        "linkGoalAction",
        "linkSavingsGoalAction",
        "needsReviewByUserAction",
        "unassignNeedsReviewByUserAction",
        "sendNotificationAction",
        "setHideFromReportsAction",
        "setLinkToPaydownBudgetAction",
        "reviewStatusAction",
        "actionSetOwnerIsJoint",
        "actionSetOwner",
        "actionSetBusinessEntity",
        "actionSetBusinessEntityIsUnassigned",
        "recentApplicationCount",
        "lastAppliedAt",
        "splitTransactionsAction",
        "originalAssetUrl",
        "filename",
    ):
        assert upstream_field not in serialized_schema
    response_bounds = {
        "AccountsResponse": ("accounts", MAX_ACCOUNTS),
        "CategoryGroupsResponse": ("categoryGroups", MAX_CATEGORY_GROUPS),
        "CategoriesResponse": ("categories", MAX_CATEGORIES),
        "TransactionTagsResponse": ("tags", MAX_TRANSACTION_TAGS),
        ("RecurringResponse"): ("recurring", MAX_RECURRING_OBLIGATIONS),
        "BudgetsResponse": ("budgets", MAX_BUDGET_ROWS),
        "ReceiptsResponse": ("receipts", MAX_RECEIPTS),
    }
    for model_name, (field_name, maximum) in response_bounds.items():
        assert (
            schema["components"]["schemas"][model_name]["properties"][field_name][
                "maxItems"
            ]
            == maximum
        )
    transaction_schema = schema["components"]["schemas"]["Transaction"]["properties"]
    assert transaction_schema["businessContext"]["anyOf"][0]["maxLength"] == 120
    assert transaction_schema["statementDescriptors"]["maxItems"] == MAX_TRANSACTION_DESCRIPTORS
    assert "businessEntity" not in transaction_schema


def test_live_and_demo_normalizers_produce_identical_dtos():
    demo_transaction = {
        "transactions": [{
            "id": "tx-1",
            "date": "2026-08-01",
            "amount": -12.5,
            "merchant": {"name": "Store"},
            "plaidName": "  STORE #42 / NJ  ",
            "dataProviderDescription": "Card purchase",
            "businessEntity": {"id": "demo-entity", "name": "Store Holdings"},
            "category": {"id": "cat-1", "name": "Shopping"},
            "account": {"id": "acc-1", "displayName": "Checking"},
            "needsReview": False,
        }],
    }
    live_transaction = {
        "allTransactions": {
            "results": [{
                "id": "tx-1",
                "postedDate": "2026-08-01T08:00:00Z",
                "amount": "-12.50",
                "merchant": {"name": "Store"},
                "plaidName": "  STORE #42 / NJ  ",
                "dataProviderDescription": "Card purchase",
                "businessEntity": {"id": "live-entity", "name": "Store Holdings"},
                "category": {"id": "cat-1", "name": "Shopping"},
                "account": {"id": "acc-1", "displayName": "Checking"},
                "needsReview": False,
            }],
        },
    }
    assert normalize_transactions(demo_transaction) == normalize_transactions(live_transaction)

    demo_accounts = {"accounts": [{
        "id": "acc-1",
        "displayName": "Checking",
        "type": {"name": "checking"},
        "currentBalance": 10,
        "institution": {"name": "Bank"},
    }]}
    live_accounts = {"accounts": [{
        "id": "acc-1",
        "name": "Checking",
        "type": "checking",
        "balance": "10.00",
        "institution": "Bank",
    }]}
    assert normalize_accounts(demo_accounts) == normalize_accounts(live_accounts)

    assert normalize_category_groups({
        "categoryGroups": [{"id": "group-1", "name": "Food"}],
    }) == normalize_category_groups({
        "transactionCategoryGroups": [{"id": "group-1", "name": "Food"}],
    })
    assert normalize_transaction_tags({
        "householdTransactionTags": [{"id": "tag-1", "name": "Household"}],
    }) == normalize_transaction_tags({
        "transactionTags": [{"id": "tag-1", "name": "Household"}],
    })


def test_transaction_normalizer_matches_nullable_consumer_fields():
    transaction = normalize_transaction({
        "id": "tx-1",
        "date": "2026-08-01",
        "amount": -12.5,
        "merchant": {"name": "Store", "logoUrl": "http://["},
        "category": None,
        "account": {"id": "acc-1", "displayName": "Checking", "last4": 1234},
        "needsReview": False,
        "notes": None,
    })

    assert transaction.merchant.logo_url is None
    assert transaction.category is None
    assert transaction.account.mask == "1234"
    assert transaction.notes is None
    assert transaction.statement_descriptors == []


def test_transaction_normalizer_preserves_lossless_descriptors_with_provenance():
    transaction = normalize_transaction({
        "id": "tx-1",
        "date": "2026-08-01",
        "amount": -12.5,
        "merchant": {"name": "Store"},
        "plaidName": "  STORE   #42 / TRENTON, NJ\t",
        "dataProviderDescription": "POS purchase: Store -- terminal 7",
        "account": {"id": "acc-1", "displayName": "Checking"},
        "needsReview": False,
    })

    assert [item.model_dump(by_alias=True) for item in transaction.statement_descriptors] == [
        {
            "kind": "statement",
            "text": "  STORE   #42 / TRENTON, NJ\t",
            "source": {"system": "monarch", "field": "plaidName"},
        },
        {
            "kind": "provider-description",
            "text": "POS purchase: Store -- terminal 7",
            "source": {
                "system": "monarch",
                "field": "dataProviderDescription",
            },
        },
    ]


def test_transaction_normalizer_rejects_oversized_descriptor_instead_of_truncating():
    with pytest.raises(ValueError, match="exceeded"):
        normalize_transaction({
            "id": "tx-1",
            "date": "2026-08-01",
            "amount": -12.5,
            "merchant": {"name": "Store"},
            "plaidName": "x" * (MAX_TRANSACTION_DESCRIPTOR_BYTES + 1),
            "account": {"id": "acc-1", "displayName": "Checking"},
            "needsReview": False,
        })


@pytest.mark.parametrize("value", [None, "false", 0])
def test_transaction_normalizer_requires_strict_review_state(value):
    raw = {
        "id": "tx-1",
        "date": "2026-08-01",
        "amount": -12.5,
        "merchant": {"name": "Store"},
        "account": {"id": "acc-1", "displayName": "Checking"},
    }
    if value is not None:
        raw["needsReview"] = value

    with pytest.raises(ValueError, match="needsReview"):
        normalize_transaction(raw)


def test_transaction_normalizer_preserves_names_and_adds_stable_tag_references():
    transaction = normalize_transaction({
        "id": "tx-1",
        "date": "2026-08-01",
        "amount": -12.5,
        "merchant": {"name": "Store"},
        "account": {"id": "acc-1", "displayName": "Checking"},
        "needsReview": False,
        "tags": [
            {"id": "tag-1", "name": "Household"},
            {"id": "tag-2", "name": "Reimbursable"},
        ],
    })

    assert transaction.tags == ["Household", "Reimbursable"]
    assert [tag.model_dump() for tag in transaction.tag_references] == [
        {"id": "tag-1", "name": "Household"},
        {"id": "tag-2", "name": "Reimbursable"},
    ]


@pytest.mark.parametrize(
    "tags",
    [
        ["legacy-name"],
        [None],
        [{"name": "Missing ID"}],
        [{"id": "tag-1"}],
    ],
)
def test_transaction_normalizer_rejects_tags_without_stable_identity(tags):
    with pytest.raises(ValueError):
        normalize_transaction({
            "id": "tx-1",
            "date": "2026-08-01",
            "amount": -12.5,
            "merchant": {"name": "Store"},
            "account": {"id": "acc-1", "displayName": "Checking"},
            "needsReview": False,
            "tags": tags,
        })


def test_split_normalizers_produce_identical_dtos():
    demo = {
        "getTransaction": {
            "splitTransactions": [{
                "id": "split-1",
                "amount": -7.5,
                "merchant": {"name": "Invented Market"},
                "category": {"id": "cat-1", "name": "Groceries"},
            }],
        },
    }
    live = {
        "getTransaction": {
            "splitTransactions": [{
                "id": "split-1",
                "amount": "-7.50",
                "merchant": {"id": "merchant-1", "name": "Invented Market"},
                "category": {"id": "cat-1", "name": "Groceries"},
                "notes": "not exposed",
            }],
        },
    }

    assert normalize_transaction_splits(demo) == normalize_transaction_splits(live)
    split = normalize_transaction_splits(demo)[0]
    assert split.model_dump(by_alias=True) == {
        "id": "split-1",
        "amount": -7.5,
        "merchantName": "Invented Market",
        "category": {"id": "cat-1", "name": "Groceries"},
    }


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"getTransaction": {"splitTransactions": {}}},
        {"getTransaction": {"splitTransactions": [{"amount": -1}]}},
        {"getTransaction": {"splitTransactions": [{"id": "split-1", "amount": -1}]}},
        {
            "getTransaction": {
                "splitTransactions": [{
                    "id": "split-1",
                    "merchant": {"name": "Invented Market"},
                }],
            },
        },
    ],
)
def test_split_normalizer_rejects_malformed_upstream(payload):
    with pytest.raises(ValueError):
        normalize_transaction_splits(payload)


def test_pinned_client_inquiry_signatures_are_supported():
    from importlib.metadata import version

    from monarchmoney import MonarchMoney

    assert version("monarchmoneycommunity") == "1.6.0"
    transaction_parameters = inspect.signature(
        MonarchMoney.get_transactions,
    ).parameters
    assert {
        "limit",
        "offset",
        "start_date",
        "end_date",
        "category_ids",
        "account_ids",
        "tag_ids",
        "is_recurring",
        "is_pending",
    } <= set(transaction_parameters)
    assert list(
        inspect.signature(MonarchMoney.get_transaction_splits).parameters,
    ) == ["self", "transaction_id"]
    assert list(inspect.signature(MonarchMoney.get_all_holdings).parameters) == ["self"]
    assert list(inspect.signature(MonarchMoney.get_transaction_rules).parameters) == ["self"]
    assert list(inspect.signature(MonarchMoney.get_household_members).parameters) == ["self"]
    assert "owner_user_id" in inspect.signature(
        MonarchMoney.update_transaction,
    ).parameters
    assert {
        "start_date",
        "end_date",
        "use_legacy_goals",
        "use_v2_goals",
    } <= set(inspect.signature(MonarchMoney.get_budgets).parameters)


@pytest.mark.parametrize(
    "business_entity",
    [
        {"id": {"nested": "identifier"}, "name": ["not", "text"]},
        "malformed",
        None,
        {},
        {"id": "entity-1", "name": "   "},
        {"id": "entity-1", "name": 123},
        {"id": "entity-1", "name": "unsafe\u0000context"},
        {"id": "entity-1", "name": "unsafe\u0080context"},
        {"id": "entity-1", "name": "x" * 121},
    ],
)
def test_transaction_normalizer_omits_invalid_business_entity_metadata(
    business_entity,
):
    baseline = {
        "id": "tx-1",
        "date": "2026-08-01",
        "amount": -12.5,
        "merchant": {"name": "Invented Store"},
        "category": {"id": "cat-1", "name": "Shopping"},
        "account": {"id": "acc-1", "displayName": "Checking"},
        "needsReview": False,
    }
    with_upstream_additions = {
        **baseline,
        "businessEntity": business_entity,
    }

    normalized = normalize_transaction(with_upstream_additions)
    assert normalized == normalize_transaction(baseline)
    assert normalized.business_context is None
    assert "businessEntity" not in normalized.model_dump_json(by_alias=True)
    assert "entity-1" not in normalized.model_dump_json(by_alias=True)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Conflicting Entity", "Conflicting Entity"),
        ("Invented Store", "Invented Store"),
        ("  Invented   Parent  ", "Invented Parent"),
    ],
)
def test_transaction_normalizer_exposes_only_bounded_business_context_name(
    name,
    expected,
):
    transaction = normalize_transaction({
        "id": "tx-1",
        "date": "2026-08-01",
        "amount": -12.5,
        "merchant": {"name": "Invented Store"},
        "businessEntity": {
            "id": "private-entity-identifier",
            "name": name,
            "__typename": "BusinessEntity",
        },
        "category": {"id": "cat-1", "name": "Shopping"},
        "account": {"id": "acc-1", "displayName": "Checking"},
        "needsReview": False,
    })

    serialized = transaction.model_dump_json(by_alias=True)
    assert transaction.business_context == expected
    assert transaction.merchant.name == "Invented Store"
    assert '"businessContext":' in serialized
    assert "businessEntity" not in serialized
    assert "private-entity-identifier" not in serialized
    assert "__typename" not in serialized


def test_transaction_normalizer_does_not_expose_upstream_identity_additions():
    baseline = {
        "id": "tx-1",
        "date": "2026-08-01",
        "amount": -12.5,
        "merchant": {"name": "Invented Store"},
        "category": {"id": "cat-1", "name": "Shopping"},
        "account": {"id": "acc-1", "displayName": "Checking"},
        "needsReview": False,
    }
    with_upstream_additions = {
        **baseline,
        "ownedByUser": {"id": "member-1", "name": "Household Member"},
        "ownershipOverriddenAt": "2026-08-01T12:00:00Z",
    }

    assert normalize_transaction(with_upstream_additions) == normalize_transaction(baseline)


def test_normalizes_real_live_recurring_shape():
    payload = {
        "recurringTransactionItems": [{
            "stream": {
                "id": "stream-1",
                "frequency": "MONTHLY",
                "amount": -15.99,
                "merchant": {"id": "merchant-1", "name": "Netflix"},
            },
            "date": "2026-09-01",
            "amount": -16.99,
            "category": {"id": "cat-1", "name": "Subscriptions"},
            "account": {"id": "acc-1", "displayName": "Checking"},
            "needsReview": False,
        }],
    }
    recurring = normalize_recurring(payload)
    assert len(recurring) == 1
    assert recurring[0].id == "stream-1"
    assert recurring[0].merchant == "Netflix"
    assert recurring[0].amount == -16.99
    assert recurring[0].next_expected_date.isoformat() == "2026-09-01"


def test_normalizes_real_live_budget_shape():
    payload = {
        "budgetData": {
            "monthlyAmountsByCategory": [{
                "category": {"id": "cat-1"},
                "monthlyAmounts": [{
                    "month": "2026-08-01",
                    "plannedCashFlowAmount": -700,
                    "actualAmount": -680,
                    "remainingAmount": -20,
                }],
            }],
        },
        "categoryGroups": [{
            "categories": [{"id": "cat-1", "name": "Groceries"}],
        }],
    }
    budgets = normalize_budgets(payload, date(2026, 8, 1))
    assert len(budgets) == 1
    assert budgets[0].category.name == "Groceries"
    assert budgets[0].budgeted == 700
    assert budgets[0].spent == 680
    assert budgets[0].remaining == 20
    assert budgets[0].percent_used == 97.14


@pytest.mark.parametrize(
    ("normalizer", "payload"),
    [
        (normalize_accounts, {"accounts": [{}] * (MAX_ACCOUNTS + 1)}),
        (normalize_category_groups, {"categoryGroups": [{}] * (MAX_CATEGORY_GROUPS + 1)}),
        (normalize_categories, {"categories": [{}] * (MAX_CATEGORIES + 1)}),
        (
            normalize_transaction_tags,
            {"householdTransactionTags": [{}] * (MAX_TRANSACTION_TAGS + 1)},
        ),
        (
            normalize_recurring,
            {"recurringTransactionItems": [{}] * (MAX_RECURRING_OBLIGATIONS + 1)},
        ),
        (normalize_budgets, {"budgets": [{}] * (MAX_BUDGET_ROWS + 1)}),
    ],
)
def test_dataset_normalizers_reject_oversized_collections(normalizer, payload):
    with pytest.raises(ValueError, match="exceeded"):
        normalizer(payload)


@pytest.mark.parametrize(
    ("normalizer", "payload"),
    [
        (normalize_accounts, {"accounts": "not-an-array"}),
        (normalize_category_groups, {"categoryGroups": [None]}),
        (normalize_categories, {"categories": [{"name": "Missing ID"}]}),
        (
            normalize_transaction_tags,
            {"householdTransactionTags": [{"id": "tag-1"}]},
        ),
        (normalize_recurring, {"recurringTransactionItems": [{"id": None}]}),
        (normalize_budgets, {"budgets": [{"category": {"name": "Missing ID"}}]}),
    ],
)
def test_dataset_normalizers_reject_malformed_upstream_shapes(normalizer, payload):
    with pytest.raises(ValueError):
        normalizer(payload)


@pytest.mark.parametrize(
    ("normalizer", "payload"),
    [
        (
            normalize_accounts,
            {"accounts": [{
                "id": "acc-1",
                "type": "checking",
                "currentBalance": 0,
            }]},
        ),
        (
            normalize_budgets,
            {"budgets": [{
                "category": {"id": "cat-1"},
                "budgeted": 0,
                "spent": 0,
            }]},
        ),
    ],
)
def test_dataset_normalizers_do_not_invent_required_names(normalizer, payload):
    with pytest.raises(ValueError, match="text is missing"):
        normalizer(payload)


@pytest.mark.parametrize(
    ("normalizer", "payload"),
    [
        (normalize_accounts, {"accounts": []}),
        (normalize_category_groups, {"categoryGroups": []}),
        (normalize_categories, {"categories": []}),
        (normalize_transaction_tags, {"householdTransactionTags": []}),
        (normalize_recurring, {"recurringTransactionItems": []}),
        (normalize_budgets, {"budgets": []}),
    ],
)
def test_dataset_normalizers_accept_authoritative_empty_collections(normalizer, payload):
    assert normalizer(payload) == []


@pytest.mark.parametrize("account_id", [" account-1", "account id", "x" * 129])
def test_account_normalizer_rejects_ids_outside_direct_reference_contract(account_id):
    with pytest.raises(ValueError):
        normalize_accounts({
            "accounts": [{
                "id": account_id,
                "name": "Synthetic Checking",
                "type": "checking",
                "balance": "0",
            }],
        })


def test_normalizes_real_live_cashflow_shape():
    payload = {
        "summary": {"summary": {"sumIncome": 7200, "sumExpense": 4832}},
        "byCategory": [{
            "groupBy": {
                "category": {
                    "name": "Housing",
                    "group": {"type": "EXPENSE"},
                },
            },
            "summary": {"sum": 2450},
        }],
    }
    cashflow = normalize_cashflow(
        payload,
        "2026-08-01",
        "2026-08-31",
        "live",
    )
    assert cashflow.income == 7200
    assert cashflow.expenses == -4832
    assert cashflow.net == 2368
    assert cashflow.by_category[0].category == "Housing"
    assert cashflow.by_category[0].amount == -2450


@pytest.mark.anyio
async def test_live_transactions_use_provider_pagination_and_defaults(client, monkeypatch):
    provider = AsyncMock()
    provider.get_transactions.return_value = {
        "allTransactions": {
            "totalCount": 101,
            "results": [{
                "id": "tx-101",
                "date": "2026-08-01",
                "amount": -10,
                "merchant": {"name": "Store"},
                "category": {"id": "cat-1", "name": "Shopping"},
                "account": {"id": "acc-1", "displayName": "Checking"},
                "needsReview": False,
            }],
        },
    }
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    resp = await client.get(
        "/transactions?limit=1&cursor=MTAw&tag_id=tag-1"
        "&is_pending=true&is_recurring=false",
    )

    assert resp.status_code == 200
    assert resp.json()["total"] == 101
    assert resp.json()["page"]["nextCursor"] is None
    kwargs = provider.get_transactions.await_args.kwargs
    assert kwargs["limit"] == 1
    assert kwargs["offset"] == 100
    assert kwargs["start_date"]
    assert kwargs["end_date"]
    assert kwargs["tag_ids"] == ["tag-1"]
    assert kwargs["is_pending"] is True
    assert kwargs["is_recurring"] is False


@pytest.mark.anyio
async def test_live_transaction_list_and_detail_preserve_statement_descriptor_parity(
    client,
    monkeypatch,
):
    descriptor = "  STORE #42 / TRENTON, NJ  "
    transaction = {
        "id": "tx-1",
        "date": "2026-08-01",
        "amount": -10,
        "merchant": {"name": "Store"},
        "plaidName": descriptor,
        "category": {"id": "cat-1", "name": "Shopping"},
        "account": {"id": "acc-1", "displayName": "Checking"},
        "needsReview": False,
    }
    provider = AsyncMock()
    provider.get_transactions.return_value = {
        "allTransactions": {"totalCount": 1, "results": [transaction]},
    }
    provider.get_transaction_details.return_value = {"getTransaction": transaction}
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    listed = await client.get("/transactions?limit=1")
    detailed = await client.get("/transactions/tx-1")

    expected = [{
        "kind": "statement",
        "text": descriptor,
        "source": {"system": "monarch", "field": "plaidName"},
    }]
    assert listed.status_code == 200
    assert detailed.status_code == 200
    assert listed.json()["transactions"][0]["statementDescriptors"] == expected
    assert detailed.json()["transaction"]["statementDescriptors"] == expected


@pytest.mark.anyio
async def test_live_transactions_filter_merchant_and_amount_before_pagination(
    client,
    monkeypatch,
):
    provider = AsyncMock()
    provider.get_transactions.return_value = {
        "allTransactions": {
            "totalCount": 2,
            "results": [
                {
                    "id": "tx-1",
                    "date": "2026-08-01",
                    "amount": -10,
                    "merchant": {"name": "Invented Market"},
                    "account": {"id": "acc-1", "displayName": "Checking"},
                    "needsReview": False,
                },
                {
                    "id": "tx-2",
                    "date": "2026-08-01",
                    "amount": -30,
                    "merchant": {"name": "Other Shop"},
                    "account": {"id": "acc-1", "displayName": "Checking"},
                    "needsReview": False,
                },
            ],
        },
    }
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    response = await client.get(
        "/transactions?merchant_query=invented&min_amount=-20&limit=1",
    )

    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert [item["id"] for item in response.json()["transactions"]] == ["tx-1"]
    kwargs = provider.get_transactions.await_args.kwargs
    assert kwargs["limit"] == 500
    assert "search" not in kwargs


@pytest.mark.anyio
async def test_live_normalized_filter_rejects_unbounded_provider_result(
    client,
    monkeypatch,
):
    provider = AsyncMock()
    provider.get_transactions.return_value = {
        "allTransactions": {
            "totalCount": main_module.MAX_TRANSACTION_SCAN_ITEMS + 1,
            "results": [],
        },
    }
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    response = await client.get("/transactions?merchant_query=invented")

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "transaction_query_too_broad"
    assert_contract(response)


@pytest.mark.anyio
async def test_live_review_filter_uses_pinned_provider_primitive(client, monkeypatch):
    provider = AsyncMock()
    provider.get_transactions.return_value = {
        "allTransactions": {"results": [], "totalCount": 0},
    }
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    get_client = AsyncMock(return_value=provider)
    monkeypatch.setattr(main_module, "get_client", get_client)

    response = await client.get("/transactions?needs_review=true")

    assert response.status_code == 200
    assert provider.get_transactions.await_args.kwargs["needs_review"] is True
    assert_contract(response)


@pytest.mark.anyio
async def test_review_filter_fails_closed_for_older_client_signature(
    client,
    monkeypatch,
):
    class LegacyProvider:
        async def get_transactions(
            self,
            limit,
            offset,
            start_date,
            end_date,
            account_ids,
            category_ids,
            tag_ids,
            is_pending,
            is_recurring,
        ):
            return {"allTransactions": {"results": [], "totalCount": 0}}

    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(
        main_module,
        "get_client",
        AsyncMock(return_value=LegacyProvider()),
    )

    unfiltered = await client.get("/transactions")
    filtered = await client.get("/transactions?needs_review=true")

    assert unfiltered.status_code == 200
    assert filtered.status_code == 503
    assert filtered.json()["error"]["code"] == "review_capability_unavailable"
    assert_contract(filtered)


@pytest.mark.anyio
async def test_live_transactions_map_malformed_upstream_page_to_stable_error(
    client,
    monkeypatch,
):
    provider = AsyncMock()
    provider.get_transactions.return_value = {
        "allTransactions": {
            "totalCount": 1,
            "results": [{
                "date": "2026-08-01",
                "amount": -10,
                "merchant": {"name": "Store"},
                "account": {"id": "acc-1", "displayName": "Checking"},
            }],
        },
    }
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    resp = await client.get("/transactions?limit=1")

    assert resp.status_code == 502
    assert resp.json() == {
        "contractVersion": CONTRACT_VERSION,
        "error": {
            "code": "upstream_error",
            "message": "Monarch transaction request failed",
        },
    }
    assert_contract(resp)


@pytest.mark.anyio
async def test_live_transactions_reject_page_that_contradicts_total(
    client,
    monkeypatch,
):
    provider = AsyncMock()
    provider.get_transactions.return_value = {
        "allTransactions": {
            "totalCount": 0,
            "results": [{
                "id": "tx-1",
                "date": "2026-08-01",
                "amount": -10,
                "merchant": {"name": "Invented Market"},
                "account": {"id": "acc-1", "displayName": "Checking"},
            }],
        },
    }
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    response = await client.get("/transactions?limit=1")

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_error"


@pytest.mark.anyio
@pytest.mark.parametrize("total", [None, "1", True])
async def test_live_transactions_require_integer_total_count(
    client,
    monkeypatch,
    total,
):
    provider = AsyncMock()
    container = {"results": []}
    if total is not None:
        container["totalCount"] = total
    provider.get_transactions.return_value = {"allTransactions": container}
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    response = await client.get("/transactions?limit=1")

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_error"


@pytest.mark.anyio
async def test_live_sync_pages_until_total_count(client, monkeypatch):
    provider = AsyncMock()
    provider.get_transactions.side_effect = [
        {
            "allTransactions": {
                "totalCount": 3,
                "results": [{"id": "tx-1"}, {"id": "tx-2"}],
            },
        },
        {
            "allTransactions": {
                "totalCount": 3,
                "results": [{"id": "tx-3"}],
            },
        },
    ]
    provider.get_accounts.return_value = {"accounts": [{"id": "acc-1"}]}
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    resp = await client.post("/sync?days=30")

    assert resp.status_code == 200
    assert resp.json()["transactionsFetched"] == 3
    assert provider.get_transactions.await_count == 2
    assert provider.get_transactions.await_args_list[0].kwargs["offset"] == 0
    assert provider.get_transactions.await_args_list[1].kwargs["offset"] == 2


@pytest.mark.anyio
async def test_live_sync_preserves_authentication_error(client, monkeypatch):
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(
        main_module,
        "get_client",
        AsyncMock(side_effect=main_module.HTTPException(
            401,
            detail={
                "error": "not_authenticated",
                "message": "Please authenticate via /auth/login",
            },
        )),
    )

    resp = await client.post("/sync")

    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "not_authenticated"


@pytest.mark.anyio
async def test_live_transaction_detail_enriches_category_name(client, monkeypatch):
    provider = AsyncMock()
    provider.get_transaction_details.return_value = {
        "getTransaction": {
            "id": "tx-1",
            "date": "2026-08-01",
            "amount": -10,
            "merchant": {"name": "Store"},
            "category": {"id": "cat-1"},
            "account": {"id": "acc-1", "displayName": "Checking"},
            "needsReview": False,
        },
    }
    provider.get_transaction_categories.return_value = {
        "categories": [{"id": "cat-1", "name": "Shopping"}],
    }
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    resp = await client.get("/transactions/tx-1")

    assert resp.status_code == 200
    assert resp.json()["transaction"]["category"] == {
        "id": "cat-1",
        "name": "Shopping",
    }


@pytest.mark.anyio
async def test_live_transaction_detail_normalizes_review_assignee(client, monkeypatch):
    provider = AsyncMock()
    provider.get_transaction_details.return_value = {
        "getTransaction": {
            "id": "tx-1",
            "date": "2026-08-01",
            "amount": -10,
            "merchant": {"name": "Store"},
            "category": {"id": "cat-1", "name": "Shopping"},
            "account": {"id": "acc-1", "displayName": "Checking"},
            "needsReview": True,
            "needsReviewByUser": {"id": "member-1"},
        },
        "myHousehold": {
            "users": [
                {"id": "member-1", "name": "Household Member"},
            ],
        },
    }
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    response = await client.get("/transactions/tx-1")

    assert response.status_code == 200
    assert response.json()["transaction"]["reviewStatus"] == "needs_review"
    assert response.json()["transaction"]["reviewAssignee"] == {
        "id": "member-1",
        "name": "Household Member",
    }


@pytest.mark.anyio
async def test_live_transaction_splits_are_normalized(client, monkeypatch):
    provider = AsyncMock()
    provider.get_transaction_splits.return_value = {
        "getTransaction": {
            "id": "tx-1",
            "splitTransactions": [{
                "id": "split-1",
                "amount": "-4.25",
                "merchant": {"name": "Invented Market"},
                "category": None,
                "notes": "not exposed",
            }],
        },
    }
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    response = await client.get("/transactions/tx-1/splits")

    assert response.status_code == 200
    assert response.json()["splits"] == [{
        "id": "split-1",
        "amount": -4.25,
        "merchantName": "Invented Market",
        "category": None,
    }]
    provider.get_transaction_splits.assert_awaited_once_with("tx-1")


@pytest.mark.anyio
async def test_live_transaction_splits_allow_empty_detail(client, monkeypatch):
    provider = AsyncMock()
    provider.get_transaction_splits.return_value = {
        "getTransaction": {"id": "tx-1", "splitTransactions": []},
    }
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    response = await client.get("/transactions/tx-1/splits")

    assert response.status_code == 200
    assert response.json()["splits"] == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("payload", "status", "code"),
    [
        ({"getTransaction": None}, 404, "transaction_not_found"),
        ({"getTransaction": {"splitTransactions": {}}}, 502, "upstream_error"),
        (
            {
                "getTransaction": {
                    "splitTransactions": [
                        {
                            "id": f"split-{index}",
                            "amount": -1,
                            "merchant": {"name": "Invented Market"},
                        }
                        for index in range(main_module.MAX_SPLIT_ITEMS + 1)
                    ],
                },
            },
            502,
            "upstream_error",
        ),
    ],
)
async def test_live_transaction_splits_have_exact_failure_behavior(
    client,
    monkeypatch,
    payload,
    status,
    code,
):
    provider = AsyncMock()
    provider.get_transaction_splits.return_value = payload
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    response = await client.get("/transactions/tx-1/splits")

    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert_contract(response)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("failure", "status", "code"),
    [
        (TimeoutError("private timeout detail"), 504, "upstream_timeout"),
        (Exception("429 private rate detail"), 429, "upstream_rate_limited"),
        (Exception("401 private expiry detail"), 401, "session_expired"),
        (Exception("private upstream detail"), 502, "upstream_error"),
    ],
)
async def test_live_transaction_splits_preserve_sanitized_upstream_errors(
    client,
    monkeypatch,
    failure,
    status,
    code,
):
    provider = AsyncMock()
    provider.get_transaction_splits.side_effect = failure
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    response = await client.get("/transactions/tx-1/splits")

    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert "private" not in response.text
    assert_contract(response)


@pytest.mark.anyio
async def test_live_category_update_requires_confirmed_mutation(client, monkeypatch):
    provider = AsyncMock()
    provider.update_transaction.return_value = {
        "updateTransaction": {
            "transaction": None,
            "errors": [{"code": "INVALID_CATEGORY", "message": "Invalid category"}],
        },
    }
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    resp = await client.patch(
        "/transactions/tx-1/category",
        json={"categoryId": "cat-missing"},
    )

    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "upstream_error"


@pytest.mark.anyio
async def test_live_transaction_tag_update_compares_and_verifies(client, monkeypatch):
    provider = AsyncMock()
    provider.get_transaction_details.side_effect = [
        {
            "getTransaction": {
                "id": "tx-1",
                "date": "2026-08-08",
                "amount": -10,
                "merchant": {"name": "Synthetic"},
                "account": {"id": "account-1", "displayName": "Demo"},
                "needsReview": False,
                "tags": [{"id": "tag-household", "name": "Household"}],
            }
        },
        {
            "getTransaction": {
                "id": "tx-1",
                "date": "2026-08-08",
                "amount": -10,
                "merchant": {"name": "Synthetic"},
                "account": {"id": "account-1", "displayName": "Demo"},
                "needsReview": False,
                "tags": [
                    {"id": "tag-household", "name": "Household"},
                    {"id": "tag-kid", "name": "Kid: Synthetic"},
                ],
            }
        },
    ]
    provider.set_transaction_tags.return_value = {
        "setTransactionTags": {
            "errors": [],
            "transaction": {
                "tags": [{"id": "tag-household"}, {"id": "tag-kid"}],
            },
        },
    }
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    response = await client.patch(
        "/transactions/tx-1/tags",
        json={
            "tagIds": ["tag-household", "tag-kid"],
            "expectedTagIds": ["tag-household"],
        },
    )

    assert response.status_code == 200
    assert [tag["id"] for tag in response.json()["tagReferences"]] == [
        "tag-household",
        "tag-kid",
    ]
    provider.set_transaction_tags.assert_awaited_once_with(
        "tx-1",
        ["tag-household", "tag-kid"],
    )


@pytest.mark.anyio
async def test_live_transaction_tag_update_refuses_drift_before_mutation(
    client,
    monkeypatch,
):
    provider = AsyncMock()
    provider.get_transaction_details.return_value = {
        "getTransaction": {
            "id": "tx-1",
            "date": "2026-08-08",
            "amount": -10,
            "merchant": {"name": "Synthetic"},
            "account": {"id": "account-1", "displayName": "Demo"},
            "needsReview": False,
            "tags": [{"id": "tag-external", "name": "External"}],
        }
    }
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    response = await client.patch(
        "/transactions/tx-1/tags",
        json={
            "tagIds": ["tag-kid"],
            "expectedTagIds": ["tag-household"],
        },
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "transaction_tag_drift"
    provider.set_transaction_tags.assert_not_awaited()


@pytest.mark.anyio
async def test_live_transaction_tag_creation_requires_catalog_readback(
    client,
    monkeypatch,
):
    provider = AsyncMock()
    provider.create_transaction_tag.return_value = {
        "createTransactionTag": {
            "errors": [],
            "tag": {
                "id": "tag-kid",
                "name": "Kid: Synthetic",
            },
        }
    }
    provider.get_transaction_tags.return_value = {
        "householdTransactionTags": [
            {"id": "tag-kid", "name": "Kid: Synthetic"},
        ]
    }
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    response = await client.post(
        "/tags",
        json={"name": "Kid: Synthetic", "color": "#19D2A5"},
    )

    assert response.status_code == 200
    assert response.json()["tag"] == {
        "id": "tag-kid",
        "name": "Kid: Synthetic",
        "isActive": True,
    }
    provider.create_transaction_tag.assert_awaited_once_with(
        "Kid: Synthetic",
        "#19D2A5",
    )


@pytest.mark.anyio
async def test_category_update_rejects_empty_id(client):
    resp = await client.patch(
        "/transactions/tx-1/category",
        json={"categoryId": "  "},
    )

    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "invalid_request"


@pytest.mark.anyio
async def test_demo_merchant_update_is_normalized_and_verified(client):
    response = await client.patch(
        "/transactions/tx-1/merchant",
        json={"merchantName": "  Invented   Market  "},
    )

    assert response.status_code == 200
    assert response.json() == {
        "contractVersion": CONTRACT_VERSION,
        "status": "updated",
        "transactionId": "tx-1",
        "merchantName": "Invented Market",
    }
    assert_contract(response)


@pytest.mark.anyio
async def test_live_merchant_update_requires_verified_response(client, monkeypatch):
    provider = AsyncMock()
    provider.update_transaction.return_value = {
        "updateTransaction": {
            "transaction": {"merchant": {"name": "Different Merchant"}},
            "errors": [],
        },
    }
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    response = await client.patch(
        "/transactions/tx-1/merchant",
        json={"merchantName": "Invented Market"},
    )

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_error"
    provider.update_transaction.assert_awaited_once_with(
        "tx-1",
        merchant_name="Invented Market",
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "payload",
    [
        {"merchantName": "  "},
        {"merchantName": "x" * 121},
        {"merchantName": "Unsafe\u0000Name"},
        {"merchantName": "Invented", "extra": True},
    ],
)
async def test_merchant_update_rejects_invalid_names(client, payload):
    response = await client.patch("/transactions/tx-1/merchant", json=payload)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"
    assert_contract(response)


@pytest.mark.anyio
async def test_demo_transaction_review_uses_authoritative_contract(client):
    response = await client.patch(
        "/transactions/tx-1/review",
        json={"reviewed": True},
    )

    assert response.status_code == 200
    assert response.json() == {
        "contractVersion": CONTRACT_VERSION,
        "status": "reviewed",
        "transactionId": "tx-1",
        "reviewStatus": "reviewed",
    }
    assert_contract(response)


@pytest.mark.anyio
async def test_live_transaction_review_requires_verified_response(client, monkeypatch):
    provider = AsyncMock()
    provider.update_transaction.return_value = {
        "updateTransaction": {
            "transaction": {"needsReview": True},
            "errors": [],
        },
    }
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    response = await client.patch(
        "/transactions/tx-1/review",
        json={"reviewed": True},
    )

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_error"
    provider.update_transaction.assert_awaited_once_with("tx-1", reviewed=True)


@pytest.mark.anyio
async def test_live_transaction_review_fails_closed_without_client_capability(
    client,
    monkeypatch,
):
    class LegacyProvider:
        async def update_transaction(self, transaction_id, category_id=None):
            return {}

    provider = LegacyProvider()
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    response = await client.patch(
        "/transactions/tx-1/review",
        json={"reviewed": True},
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "review_capability_unavailable"
    assert_contract(response)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "payload",
    [{"reviewed": False}, {}, {"reviewed": True, "extra": True}],
)
async def test_transaction_review_rejects_unverified_expansion(client, payload):
    response = await client.patch("/transactions/tx-1/review", json=payload)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"
    assert_contract(response)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("path", "method_name", "payload", "response_key"),
    [
        (
            "/category-groups",
            "get_transaction_category_groups",
            {"categoryGroups": [{"id": "group-1", "name": "Food"}]},
            "categoryGroups",
        ),
        (
            "/tags",
            "get_transaction_tags",
            {"householdTransactionTags": [{"id": "tag-1", "name": "Household"}]},
            "tags",
        ),
    ],
)
async def test_live_reference_routes_use_pinned_provider_methods(
    client,
    monkeypatch,
    path,
    method_name,
    payload,
    response_key,
):
    provider = AsyncMock()
    getattr(provider, method_name).return_value = payload
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    resp = await client.get(path)

    assert resp.status_code == 200
    assert resp.json()[response_key][0]["id"]
    getattr(provider, method_name).assert_awaited_once_with()
    assert resp.json()["provenance"]["provider"] == "live"
    assert_contract(resp)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("path", "method_name", "resource"),
    [
        ("/accounts", "get_accounts", "account"),
        ("/categories", "get_transaction_categories", "category"),
        (
            "/category-groups",
            "get_transaction_category_groups",
            "category group",
        ),
        ("/tags", "get_transaction_tags", "transaction tag"),
        ("/recurring", "get_recurring_transactions", "recurring transaction"),
        ("/budgets", "get_budgets", "budget"),
    ],
)
async def test_live_datasets_map_malformed_upstream_to_sanitized_error(
    client,
    monkeypatch,
    path,
    method_name,
    resource,
):
    provider = AsyncMock()
    getattr(provider, method_name).return_value = {
        "unexpected": "private-upstream-value",
    }
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    resp = await client.get(path)

    assert resp.status_code == 502
    assert resp.json() == {
        "contractVersion": CONTRACT_VERSION,
        "error": {
            "code": "upstream_error",
            "message": f"Monarch {resource} request failed",
        },
    }
    assert "private-upstream-value" not in resp.text
    assert_contract(resp)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("path", "method_name", "resource"),
    [
        ("/category-groups", "get_category_groups", "category group"),
        ("/tags", "get_transaction_tags", "transaction tag"),
        ("/budgets", "get_budgets", "budget"),
    ],
)
async def test_demo_datasets_map_malformed_data_to_same_sanitized_error(
    client,
    monkeypatch,
    path,
    method_name,
    resource,
):
    monkeypatch.setattr(
        main_module.DemoProvider,
        method_name,
        lambda: {"unexpected": "private-demo-value"},
    )

    resp = await client.get(path)

    assert resp.status_code == 502
    assert resp.json()["error"] == {
        "code": "upstream_error",
        "message": f"Monarch {resource} request failed",
    }
    assert "private-demo-value" not in resp.text
    assert_contract(resp)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("path", "method_name", "payload"),
    [
        (
            "/category-groups",
            "get_category_groups",
            {"categoryGroups": [
                {"id": f"group-{index}", "name": f"Group {index}"}
                for index in range(MAX_CATEGORY_GROUPS + 1)
            ]},
        ),
        (
            "/tags",
            "get_transaction_tags",
            {"householdTransactionTags": [
                {"id": f"tag-{index}", "name": f"Tag {index}"}
                for index in range(MAX_TRANSACTION_TAGS + 1)
            ]},
        ),
    ],
)
async def test_demo_reference_routes_reject_oversized_collections(
    client,
    monkeypatch,
    path,
    method_name,
    payload,
):
    monkeypatch.setattr(main_module.DemoProvider, method_name, lambda: payload)

    resp = await client.get(path)

    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "upstream_error"
    assert_contract(resp)


@pytest.mark.anyio
async def test_live_budget_uses_explicit_full_month_period(client, monkeypatch):
    provider = AsyncMock()
    today = date.today()
    period_start = today.replace(day=1)
    period_end = today.replace(day=monthrange(today.year, today.month)[1])
    provider.get_budgets.return_value = {
        "budgetData": {
            "monthlyAmountsByCategory": [{
                "category": {"id": "cat-1"},
                "monthlyAmounts": [{
                    "month": period_start.isoformat(),
                    "plannedCashFlowAmount": -700,
                    "actualAmount": -680,
                }],
            }],
        },
        "categoryGroups": [{
            "categories": [{"id": "cat-1", "name": "Groceries"}],
        }],
    }
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))

    resp = await client.get("/budgets")

    assert resp.status_code == 200
    assert resp.json()["periodStart"] == period_start.isoformat()
    assert resp.json()["periodEnd"] == period_end.isoformat()
    provider.get_budgets.assert_awaited_once_with(
        start_date=period_start.isoformat(),
        end_date=period_end.isoformat(),
    )


def test_receipt_normalizer_hides_private_attachment_fields():
    normalized = normalize_receipt(probe_receipt().to_result())

    assert normalized.model_dump(by_alias=True) == {
        "id": "receipt-invented",
        "source": "upload",
        "status": "awaiting_match",
        "createdAt": normalized.created_at,
        "linkedTransactionId": None,
        "attachments": [
            {
                "id": "attachment-invented",
                "mediaType": "image/png",
                "sizeBytes": 8,
                "downloadAvailable": True,
            }
        ],
    }
    serialized = normalized.model_dump_json(by_alias=True)
    assert "private-filename" not in serialized
    assert "cloudinary" not in serialized
    assert "originalAssetUrl" not in serialized


@pytest.mark.parametrize(
    ("upstream_status", "linked_transaction_id", "expected_status"),
    (
        ("in_progress", None, "processing"),
        ("pending", None, "processing"),
        ("pending_matches", None, "awaiting_match"),
        ("pending_matches", "transaction-invented", "matched"),
        ("completed", None, "awaiting_match"),
        ("completed", "transaction-invented", "matched"),
        ("failed", None, "failed"),
    ),
)
def test_receipt_normalizer_maps_private_states(
    upstream_status,
    linked_transaction_id,
    expected_status,
):
    normalized = normalize_receipt(
        probe_receipt(
            status=upstream_status,
            linked_transaction_id=linked_transaction_id,
        ).to_result()
    )

    assert normalized.status == expected_status


@pytest.mark.anyio
async def test_demo_receipt_contract_and_upload_flow(client):
    listed = await client.get("/receipts")
    created = await client.post("/receipts")
    uploaded = await client.put(
        "/receipts/receipt-demo-new/content",
        content=b"\x89PNG\r\n\x1a\n",
        headers={"Content-Type": "image/png"},
    )
    downloaded = await client.get(
        "/receipts/receipt-demo/attachments/attachment-demo/content"
    )

    assert listed.status_code == 200
    assert listed.headers["cache-control"] == "no-store"
    assert listed.json()["receipts"][0]["status"] == "awaiting_match"
    assert set(listed.json()["receipts"][0]["attachments"][0]) == {
        "id",
        "mediaType",
        "sizeBytes",
        "downloadAvailable",
    }
    assert created.status_code == 201
    assert created.json()["receipt"]["status"] == "processing"
    assert uploaded.status_code == 200
    assert uploaded.json()["receipt"]["status"] == "awaiting_match"
    assert downloaded.status_code == 200
    assert downloaded.headers["content-type"] == "image/png"
    assert downloaded.headers["cache-control"] == "no-store"
    assert "content-disposition" not in downloaded.headers
    for response in (listed, created, uploaded):
        assert_contract(response)


@pytest.mark.anyio
async def test_receipt_routes_reject_unknown_query_body_and_unsupported_upload(client):
    unknown = await client.get("/receipts?extra=true")
    duplicate = await client.get("/receipts?limit=1&limit=2")
    create_body = await client.post("/receipts", content=b"unexpected")
    unsupported = await client.put(
        "/receipts/receipt-demo-new/content",
        content=b"text",
        headers={"Content-Type": "text/plain"},
    )
    oversized = await client.put(
        "/receipts/receipt-demo-new/content",
        content=b"x" * (main_module.MAX_UPLOAD_BYTES + 1),
        headers={"Content-Type": "image/png"},
    )

    assert unknown.status_code == 400
    assert duplicate.status_code == 400
    assert create_body.status_code == 400
    assert unsupported.status_code == 415
    assert oversized.status_code == 413
    assert all(
        response.json()["error"]["code"]
        in {
            "invalid_request",
            "unsupported_media_type",
            "payload_too_large",
        }
        for response in (
            unknown,
            duplicate,
            create_body,
            unsupported,
            oversized,
        )
    )


@pytest.mark.anyio
async def test_receipt_match_requires_explicit_confirmation_and_expected_revision(client):
    missing_confirmation = await client.post(
        "/receipts/receipt-demo/match",
        json={
            "transactionId": "transaction-invented",
            "expectedLinkedTransactionId": None,
        },
    )
    missing_revision = await client.post(
        "/receipts/receipt-demo/match",
        json={"transactionId": "transaction-invented", "confirmed": True},
    )
    matched = await client.post(
        "/receipts/receipt-demo/match",
        json={
            "transactionId": "transaction-invented",
            "expectedLinkedTransactionId": None,
            "confirmed": True,
        },
    )

    assert missing_confirmation.status_code == 422
    assert missing_revision.status_code == 422
    assert matched.status_code == 200
    assert matched.json()["status"] == "matched"
    assert (
        matched.json()["receipt"]["linkedTransactionId"]
        == "transaction-invented"
    )
    assert_contract(matched)


@pytest.mark.anyio
async def test_receipt_match_rejects_declared_and_chunked_oversized_bodies(client):
    declared = await client.post(
        "/receipts/receipt-demo/match",
        content=b"{}",
        headers={
            "Content-Type": "application/json",
            "Content-Length": str(main_module.MAX_RECEIPT_MATCH_BODY_BYTES + 1),
        },
    )

    async def oversized_chunks():
        yield b'{"transactionId":"'
        yield b"x" * main_module.MAX_RECEIPT_MATCH_BODY_BYTES
        yield b'","expectedLinkedTransactionId":null,"confirmed":true}'

    chunked = await client.post(
        "/receipts/receipt-demo/match",
        content=oversized_chunks(),
        headers={"Content-Type": "application/json"},
    )

    assert declared.status_code == 413
    assert chunked.status_code == 413
    assert declared.json()["error"]["code"] == "payload_too_large"
    assert chunked.json()["error"]["code"] == "payload_too_large"


@pytest.mark.anyio
async def test_live_receipt_list_normalizes_without_private_fields(client, monkeypatch):
    page = AdapterReceiptPage(
        receipts=(probe_receipt(),),
        total_count=1,
        limit=25,
        offset=0,
    )
    provider = object()
    listing = AsyncMock(return_value=page)
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))
    monkeypatch.setattr(main_module, "list_receipts", listing)

    response = await client.get("/receipts?source=upload&limit=25&offset=0")

    assert response.status_code == 200
    assert response.json()["page"] == {
        "limit": 25,
        "offset": 0,
        "total": 1,
        "hasMore": False,
    }
    assert "private-filename" not in response.text
    assert "cloudinary" not in response.text
    listing.assert_awaited_once_with(
        provider,
        source="upload",
        limit=25,
        offset=0,
    )


@pytest.mark.anyio
async def test_live_receipt_creation_returns_persistable_opaque_identity(
    client,
    monkeypatch,
):
    pending = probe_receipt(status="pending", with_attachment=False)
    creator = AsyncMock(return_value=pending)
    provider = object()
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))
    monkeypatch.setattr(main_module, "create_receipt", creator)

    response = await client.post("/receipts")

    assert response.status_code == 201
    assert response.json()["receipt"]["id"] == "receipt-invented"
    assert response.json()["receipt"]["status"] == "processing"
    creator.assert_awaited_once_with(provider)


@pytest.mark.anyio
async def test_live_receipt_upload_uses_temporary_bounded_file(client, monkeypatch):
    pending = probe_receipt(status="pending", with_attachment=False)
    completed = probe_receipt()
    captured = {}

    async def capture_upload(provider, receipt_id, path):
        captured["provider"] = provider
        captured["receipt_id"] = receipt_id
        captured["path"] = path
        captured["content"] = path.read_bytes()

    provider = object()
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))
    monkeypatch.setattr(
        main_module,
        "get_receipt",
        AsyncMock(return_value=pending),
    )
    monkeypatch.setattr(main_module, "upload_receipt_file", capture_upload)
    started = AsyncMock(return_value=pending)
    monkeypatch.setattr(main_module, "start_receipt", started)
    polled = AsyncMock(return_value=completed)
    monkeypatch.setattr(main_module, "poll_receipt", polled)

    response = await client.put(
        "/receipts/receipt-invented/content",
        content=b"%PDF-1.4 invented",
        headers={"Content-Type": "application/pdf"},
    )

    assert response.status_code == 200
    assert response.json()["receipt"]["status"] == "awaiting_match"
    assert captured["provider"] is provider
    assert captured["receipt_id"] == "receipt-invented"
    assert captured["content"] == b"%PDF-1.4 invented"
    assert captured["path"].suffix == ".pdf"
    assert not captured["path"].exists()
    started.assert_awaited_once_with(provider, "receipt-invented")
    polled.assert_awaited_once_with(provider, "receipt-invented")


@pytest.mark.anyio
async def test_live_receipt_upload_retry_returns_terminal_state_without_reupload(
    client,
    monkeypatch,
):
    content = b"\x89PNG\r\n\x1a\n"
    completed = probe_receipt(
        filename=f"receipt-{hashlib.sha256(content).hexdigest()}.png"
    )
    uploader = AsyncMock()
    starter = AsyncMock()
    poller = AsyncMock()
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        main_module,
        "get_receipt",
        AsyncMock(return_value=completed),
    )
    monkeypatch.setattr(main_module, "upload_receipt_file", uploader)
    monkeypatch.setattr(main_module, "start_receipt", starter)
    monkeypatch.setattr(main_module, "poll_receipt", poller)

    response = await client.put(
        "/receipts/receipt-invented/content",
        content=content,
        headers={"Content-Type": "image/png"},
    )

    assert response.status_code == 200
    assert response.json()["receipt"]["status"] == "awaiting_match"
    uploader.assert_not_awaited()
    starter.assert_not_awaited()
    poller.assert_not_awaited()


@pytest.mark.anyio
async def test_live_receipt_upload_retry_rejects_same_size_different_content(
    client,
    monkeypatch,
):
    first_content = b"\x89PNG\r\n\x1a\nfirst"
    second_content = b"\x89PNG\r\n\x1a\nother"
    completed = probe_receipt(
        filename=f"receipt-{hashlib.sha256(first_content).hexdigest()}.png"
    )
    uploader = AsyncMock()
    starter = AsyncMock()
    poller = AsyncMock()
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        main_module,
        "get_receipt",
        AsyncMock(return_value=completed),
    )
    monkeypatch.setattr(main_module, "upload_receipt_file", uploader)
    monkeypatch.setattr(main_module, "start_receipt", starter)
    monkeypatch.setattr(main_module, "poll_receipt", poller)

    response = await client.put(
        "/receipts/receipt-invented/content",
        content=second_content,
        headers={"Content-Type": "image/png"},
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "receipt_upload_conflict"
    uploader.assert_not_awaited()
    starter.assert_not_awaited()
    poller.assert_not_awaited()


@pytest.mark.anyio
async def test_concurrent_receipt_uploads_create_one_upstream_attachment(
    client,
    monkeypatch,
):
    content = b"\x89PNG\r\n\x1a\n"
    digest = hashlib.sha256(content).hexdigest()
    pending = probe_receipt(status="pending", with_attachment=False)
    completed = probe_receipt(filename=f"receipt-{digest}.png")
    uploader = AsyncMock()
    starter = AsyncMock()
    poller = AsyncMock(return_value=completed)
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        main_module,
        "get_receipt",
        AsyncMock(side_effect=(pending, completed)),
    )
    monkeypatch.setattr(main_module, "upload_receipt_file", uploader)
    monkeypatch.setattr(main_module, "start_receipt", starter)
    monkeypatch.setattr(main_module, "poll_receipt", poller)

    first, second = await asyncio.gather(
        client.put(
            "/receipts/receipt-invented/content",
            content=content,
            headers={"Content-Type": "image/png"},
        ),
        client.put(
            "/receipts/receipt-invented/content",
            content=content,
            headers={"Content-Type": "image/png"},
        ),
    )

    assert first.status_code == 200
    assert second.status_code == 200
    uploader.assert_awaited_once()
    assert uploader.await_args.args[2].name == f"receipt-{digest}.png"
    starter.assert_awaited_once()
    poller.assert_awaited_once()


@pytest.mark.anyio
async def test_live_receipt_download_verifies_attachment_ownership(client, monkeypatch):
    provider = object()
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))
    monkeypatch.setattr(
        main_module,
        "get_receipt",
        AsyncMock(return_value=probe_receipt()),
    )
    downloader = AsyncMock(
        return_value=DownloadedAttachment(
            content=b"invented-png",
            media_type="image/png",
        )
    )
    monkeypatch.setattr(main_module, "download_attachment_payload", downloader)

    missing = await client.get(
        "/receipts/receipt-invented/attachments/other/content"
    )
    downloaded = await client.get(
        "/receipts/receipt-invented/attachments/attachment-invented/content"
    )

    assert missing.status_code == 404
    assert downloaded.status_code == 200
    assert downloaded.content == b"invented-png"
    assert downloaded.headers["content-type"] == "image/png"
    downloader.assert_awaited_once()


@pytest.mark.anyio
async def test_live_receipt_match_requires_posted_transaction_and_readback(
    client,
    monkeypatch,
):
    provider = AsyncMock()
    provider.get_transaction_details.return_value = {
        "getTransaction": {
            "id": "transaction-invented",
            "date": "2026-10-10",
            "amount": -1,
            "merchant": {"name": "Invented Store"},
            "account": {"id": "account-invented", "displayName": "Checking"},
            "needsReview": False,
            "pending": False,
        }
    }
    unmatched = probe_receipt()
    matched = probe_receipt(linked_transaction_id="transaction-invented")
    get_mock = AsyncMock(side_effect=(unmatched, matched))
    matcher = AsyncMock()
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))
    monkeypatch.setattr(main_module, "get_receipt", get_mock)
    monkeypatch.setattr(main_module, "match_receipt", matcher)

    response = await client.post(
        "/receipts/receipt-invented/match",
        json={
            "transactionId": "transaction-invented",
            "expectedLinkedTransactionId": None,
            "confirmed": True,
        },
    )

    assert response.status_code == 200
    assert response.json()["status"] == "matched"
    matcher.assert_awaited_once_with(
        provider,
        unmatched,
        "transaction-invented",
    )
    provider.get_transaction_details.assert_awaited_once_with(
        "transaction-invented",
        redirect_posted=False,
    )
    assert get_mock.await_count == 2


@pytest.mark.anyio
async def test_concurrent_receipt_matches_serialize_expected_unmatched_revision(
    client,
    monkeypatch,
):
    provider = AsyncMock()
    async def transaction_details(transaction_id, redirect_posted=True):
        assert redirect_posted is False
        return {"getTransaction": {"id": transaction_id, "pending": False}}

    provider.get_transaction_details.side_effect = transaction_details
    current = probe_receipt()

    async def get_current(_client, _receipt_id):
        return current

    async def set_match(_client, _receipt, transaction_id):
        nonlocal current
        await asyncio.sleep(0)
        current = probe_receipt(linked_transaction_id=transaction_id)

    matcher = AsyncMock(side_effect=set_match)
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))
    monkeypatch.setattr(main_module, "get_receipt", get_current)
    monkeypatch.setattr(main_module, "match_receipt", matcher)

    responses = await asyncio.gather(
        client.post(
            "/receipts/receipt-invented/match",
            json={
                "transactionId": "transaction-first",
                "expectedLinkedTransactionId": None,
                "confirmed": True,
            },
        ),
        client.post(
            "/receipts/receipt-invented/match",
            json={
                "transactionId": "transaction-second",
                "expectedLinkedTransactionId": None,
                "confirmed": True,
            },
        ),
    )

    assert sorted(response.status_code for response in responses) == [200, 409]
    conflict = next(response for response in responses if response.status_code == 409)
    assert conflict.json()["error"]["code"] == "receipt_match_conflict"
    matcher.assert_awaited_once()


@pytest.mark.anyio
async def test_live_receipt_match_sanitizes_transaction_lookup_failure(
    client,
    monkeypatch,
):
    provider = AsyncMock()
    provider.get_transaction_details.side_effect = RuntimeError(
        "private upstream detail"
    )
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))
    monkeypatch.setattr(
        main_module,
        "get_receipt",
        AsyncMock(return_value=probe_receipt()),
    )

    response = await client.post(
        "/receipts/receipt-invented/match",
        json={
            "transactionId": "transaction-invented",
            "expectedLinkedTransactionId": None,
            "confirmed": True,
        },
    )

    assert response.status_code == 502
    assert response.json()["error"] == {
        "code": "upstream_error",
        "message": "Monarch receipt match request failed",
    }
    assert "private upstream detail" not in response.text


@pytest.mark.anyio
async def test_live_receipt_match_rejects_pending_transaction(client, monkeypatch):
    provider = AsyncMock()
    provider.get_transaction_details.return_value = {
        "getTransaction": {
            "id": "transaction-invented",
            "date": "2026-10-10",
            "amount": -1,
            "merchant": {"name": "Invented Store"},
            "account": {"id": "account-invented", "displayName": "Checking"},
            "needsReview": False,
            "pending": True,
        }
    }
    matcher = AsyncMock()
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=provider))
    monkeypatch.setattr(
        main_module,
        "get_receipt",
        AsyncMock(return_value=probe_receipt()),
    )
    monkeypatch.setattr(main_module, "match_receipt", matcher)

    response = await client.post(
        "/receipts/receipt-invented/match",
        json={
            "transactionId": "transaction-invented",
            "expectedLinkedTransactionId": None,
            "confirmed": True,
        },
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "pending_transaction_not_supported"
    matcher.assert_not_awaited()


@pytest.mark.anyio
async def test_live_receipt_poll_timeout_is_sanitized(client, monkeypatch):
    pending = probe_receipt(status="pending", with_attachment=False)
    monkeypatch.setattr(main_module, "DEMO_MODE", False)
    monkeypatch.setattr(main_module, "get_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        main_module,
        "get_receipt",
        AsyncMock(return_value=pending),
    )
    monkeypatch.setattr(main_module, "upload_receipt_file", AsyncMock())
    monkeypatch.setattr(main_module, "start_receipt", AsyncMock(return_value=pending))
    monkeypatch.setattr(
        main_module,
        "poll_receipt",
        AsyncMock(side_effect=ReceiptProbeError("receipt_poll_timeout")),
    )

    response = await client.put(
        "/receipts/receipt-invented/content",
        content=b"\x89PNG\r\n\x1a\n",
        headers={"Content-Type": "image/png"},
    )

    assert response.status_code == 504
    assert response.json()["error"] == {
        "code": "receipt_processing_timeout",
        "message": "Monarch receipt processing did not complete in time",
    }
    assert response.status_code != 500
