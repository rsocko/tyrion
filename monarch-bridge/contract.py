"""Versioned public DTOs and Monarch response normalizers."""

from datetime import date, datetime, timezone
from typing import Any, Literal, Mapping, Optional
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

CONTRACT_VERSION = "1.1"
SUPPORTED_CONTRACT_VERSIONS = ["1.0", CONTRACT_VERSION]
MAX_ACCOUNTS = 1_000
MAX_CATEGORY_GROUPS = 250
MAX_CATEGORIES = 2_000
MAX_TRANSACTION_TAGS = 1_000
MAX_RECURRING_OBLIGATIONS = 5_000
MAX_BUDGET_ROWS = 5_000
MAX_RECEIPTS = 100
MAX_RECEIPT_ATTACHMENTS = 10
MAX_TRANSACTION_DESCRIPTORS = 2
MAX_TRANSACTION_DESCRIPTOR_BYTES = 2_048


def _camel(name: str) -> str:
    head, *tail = name.split("_")
    return head + "".join(part.capitalize() for part in tail)


class ApiModel(BaseModel):
    model_config = ConfigDict(
        alias_generator=_camel,
        populate_by_name=True,
        serialize_by_alias=True,
        extra="forbid",
        allow_inf_nan=False,
    )


class CheckWritebackModel(ApiModel):
    model_config = ConfigDict(
        alias_generator=_camel, populate_by_name=False, serialize_by_alias=True,
        extra="forbid", strict=True,
    )


class CheckPayeeAction(CheckWritebackModel):
    type: Literal["payee"]
    confirmed: Literal[True]
    merchant_name: str = Field(min_length=1, max_length=120)

    @field_validator("confirmed", mode="before")
    @classmethod
    def explicit_confirmation(cls, value):
        if value is not True:
            raise ValueError("Explicit confirmation required")
        return value

    @field_validator("merchant_name")
    @classmethod
    def safe_name(cls, value: str) -> str:
        if not value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("Invalid merchant name")
        return " ".join(value.split())


class CheckAttachmentAction(CheckWritebackModel):
    type: Literal["attachment"]
    confirmed: Literal[True]
    content_type: Literal["application/pdf", "image/png", "image/jpeg"]
    content_base64: str = Field(min_length=1, max_length=2796204)

    @field_validator("confirmed", mode="before")
    @classmethod
    def explicit_confirmation(cls, value):
        if value is not True:
            raise ValueError("Explicit confirmation required")
        return value


class CheckWritebackRequest(CheckWritebackModel):
    contract_version: Literal["1.0"]
    transaction_ref: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
    snapshot_token: str = Field(pattern=r"^[a-f0-9]{64}$")
    action: CheckPayeeAction | CheckAttachmentAction = Field(discriminator="type")


class CheckReconcileRequest(CheckWritebackModel):
    contract_version: Literal["1.0"]
    confirmed: Literal[True]
    outcome: Literal["attached", "not_attached", "applied", "not_applied"]

    @field_validator("confirmed", mode="before")
    @classmethod
    def explicit_confirmation(cls, value):
        if value is not True:
            raise ValueError("Explicit confirmation required")
        return value


class CheckTransactionResponse(ApiModel):
    contract_version: Literal["1.0"] = "1.0"
    transaction_ref: str
    snapshot_token: str
    account_ref: str
    transaction_date: date
    amount_minor: int
    payee: str
    attachment_count: int
    eligible: bool


class CheckOperationResponse(ApiModel):
    contract_version: Literal["1.0"] = "1.0"
    operation_id: str
    type: Literal["payee", "attachment"]
    status: Literal["unchanged", "succeeded", "unknown"]
    reconciliation_outcome: Optional[Literal["attached", "not_attached", "applied", "not_applied"]] = None
    reconciliation_basis: Optional[Literal["operator_asserted"]] = None


class ContractResponse(ApiModel):
    contract_version: str = CONTRACT_VERSION


class Provenance(ApiModel):
    provider: Literal["demo", "live"]
    fetched_at: datetime


class DataResponse(ContractResponse):
    provenance: Provenance


class ContractInfoResponse(ContractResponse):
    stability: Literal["stable"] = "stable"
    supported_versions: list[str] = Field(
        default_factory=lambda: list(SUPPORTED_CONTRACT_VERSIONS)
    )


class HealthResponse(ContractResponse):
    status: Literal["ok", "degraded"]
    mode: Literal["demo", "live"]
    reachable: bool = True
    authenticated: bool
    auth_state: Literal["unauthenticated", "connected", "expired", "degraded"]


class AuthStatusResponse(ContractResponse):
    authenticated: bool
    auth_state: Literal["unauthenticated", "connected", "expired", "degraded"]
    email: Optional[str] = None
    mode: Literal["demo", "live"]


class AuthActionResponse(ContractResponse):
    status: Literal["success", "mfa_required", "logged_out"]
    message: str
    email: Optional[str] = None


class Merchant(ApiModel):
    name: str
    logo_url: Optional[str] = None


class CategoryRef(ApiModel):
    id: str
    name: str


class TransactionTagRef(ApiModel):
    id: str
    name: str


class AccountRef(ApiModel):
    id: str = Field(
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$",
    )
    display_name: str
    mask: Optional[str] = None


class ReviewAssigneeRef(ApiModel):
    id: str
    name: str


class TransactionDescriptorSource(ApiModel):
    system: Literal["monarch"]
    field: Literal["plaidName", "dataProviderDescription"]


class TransactionDescriptor(ApiModel):
    kind: Literal["statement", "provider-description"]
    text: str
    source: TransactionDescriptorSource


class Transaction(ApiModel):
    id: str
    date: date
    amount: float
    merchant: Merchant
    business_context: Optional[str] = Field(default=None, max_length=120)
    category: Optional[CategoryRef] = None
    account: AccountRef
    is_pending: bool = False
    is_recurring: bool = False
    review_status: Literal["needs_review", "reviewed"]
    review_assignee: Optional[ReviewAssigneeRef] = None
    statement_descriptors: list[TransactionDescriptor] = Field(
        default_factory=list,
        max_length=MAX_TRANSACTION_DESCRIPTORS,
    )
    notes: Optional[str] = None
    tags: list[str] = Field(default_factory=list)
    tag_references: list[TransactionTagRef] = Field(default_factory=list)


class PageInfo(ApiModel):
    limit: int
    next_cursor: Optional[str] = None


class TransactionsResponse(DataResponse):
    transactions: list[Transaction]
    total: int
    page: PageInfo


class TransactionResponse(DataResponse):
    transaction: Transaction


class TransactionSplit(ApiModel):
    id: str
    amount: float
    merchant_name: str
    category: Optional[CategoryRef] = None


class TransactionSplitsResponse(DataResponse):
    transaction_id: str
    splits: list[TransactionSplit]


class Category(ApiModel):
    id: str
    name: str
    group_id: Optional[str] = None
    group: Optional[str] = None
    icon: Optional[str] = None
    is_active: bool = True


class CategoriesResponse(DataResponse):
    categories: list[Category] = Field(max_length=MAX_CATEGORIES)


class CategoryGroup(ApiModel):
    id: str
    name: str
    is_active: bool = True


class CategoryGroupsResponse(DataResponse):
    category_groups: list[CategoryGroup] = Field(max_length=MAX_CATEGORY_GROUPS)


class TransactionTag(ApiModel):
    id: str
    name: str
    is_active: bool = True


class TransactionTagsResponse(DataResponse):
    tags: list[TransactionTag] = Field(max_length=MAX_TRANSACTION_TAGS)


class TransactionTagCreate(ApiModel):
    name: str = Field(
        min_length=1,
        max_length=80,
        pattern=r"^[^\x00-\x1f\x7f]+$",
    )
    color: str = Field(pattern=r"^#[0-9A-Fa-f]{6}$")


class TransactionTagCreateResponse(ContractResponse):
    status: Literal["created"]
    tag: TransactionTag


class TransactionTagsUpdate(ApiModel):
    tag_ids: list[str] = Field(min_length=0, max_length=100)
    expected_tag_ids: list[str] = Field(min_length=0, max_length=100)

    @field_validator("tag_ids", "expected_tag_ids")
    @classmethod
    def tag_ids_must_be_bounded(cls, values: list[str]) -> list[str]:
        if any(
            not value
            or value != value.strip()
            or len(value) > 512
            or any(ord(character) < 32 or ord(character) == 127 for character in value)
            for value in values
        ):
            raise ValueError("Transaction tag IDs are invalid")
        return values


class TransactionTagsUpdateResponse(ContractResponse):
    status: Literal["updated"]
    transaction_id: str
    tag_references: list[TransactionTagRef] = Field(max_length=100)


class Account(ApiModel):
    id: str = Field(
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$",
    )
    display_name: str
    type: str
    mask: Optional[str] = None
    institution: Optional[str] = None
    current_balance: float
    is_active: bool = True


class AccountsResponse(DataResponse):
    accounts: list[Account] = Field(max_length=MAX_ACCOUNTS)


class RecurringObligation(ApiModel):
    id: str
    merchant: str
    amount: float
    frequency: str
    next_expected_date: Optional[date] = None
    account: Optional[AccountRef] = None
    category: Optional[CategoryRef] = None


class RecurringResponse(DataResponse):
    recurring: list[RecurringObligation] = Field(
        max_length=MAX_RECURRING_OBLIGATIONS
    )


class Budget(ApiModel):
    category: CategoryRef
    budgeted: float
    spent: float
    remaining: float
    percent_used: Optional[float] = None


class BudgetsResponse(DataResponse):
    period_start: date
    period_end: date
    budgets: list[Budget] = Field(max_length=MAX_BUDGET_ROWS)


class CashflowCategory(ApiModel):
    category: str
    amount: float


class CashflowResponse(DataResponse):
    start_date: date
    end_date: date
    income: float
    expenses: float
    net: float
    by_category: list[CashflowCategory]


class DateRange(ApiModel):
    start: date
    end: date


class SyncResponse(DataResponse):
    status: Literal["complete"]
    transactions_fetched: int
    accounts_synced: int
    synced_at: datetime
    date_range: DateRange


class CategoryUpdateResponse(ContractResponse):
    status: Literal["updated"]
    transaction_id: str
    category_id: str


class MerchantUpdateResponse(ContractResponse):
    status: Literal["updated"]
    transaction_id: str
    merchant_name: str


class TransactionReviewResponse(ContractResponse):
    status: Literal["reviewed"]
    transaction_id: str
    review_status: Literal["reviewed"] = "reviewed"


class ReceiptAttachment(ApiModel):
    id: str = Field(min_length=1, max_length=512)
    media_type: Optional[
        Literal["image/jpeg", "image/png", "application/pdf"]
    ] = None
    size_bytes: Optional[int] = Field(default=None, ge=0)
    download_available: bool

    @field_validator("id")
    @classmethod
    def id_must_be_safe(cls, value: str) -> str:
        if value != value.strip() or any(
            ord(character) < 32 or ord(character) == 127 for character in value
        ):
            raise ValueError("Receipt attachment ID is invalid")
        return value


class Receipt(ApiModel):
    id: str = Field(min_length=1, max_length=512)
    source: Literal["upload", "email"]
    status: Literal["processing", "awaiting_match", "matched", "failed"]
    created_at: Optional[datetime] = None
    linked_transaction_id: Optional[str] = Field(default=None, max_length=512)
    attachments: list[ReceiptAttachment] = Field(
        default_factory=list,
        max_length=MAX_RECEIPT_ATTACHMENTS,
    )

    @field_validator("id", "linked_transaction_id")
    @classmethod
    def ids_must_be_safe(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and (
            value != value.strip()
            or not value
            or any(ord(character) < 32 or ord(character) == 127 for character in value)
        ):
            raise ValueError("Receipt identifier is invalid")
        return value


class ReceiptPage(ApiModel):
    limit: int = Field(ge=1, le=MAX_RECEIPTS)
    offset: int = Field(ge=0)
    total: int = Field(ge=0)
    has_more: bool


class ReceiptsResponse(DataResponse):
    receipts: list[Receipt] = Field(max_length=MAX_RECEIPTS)
    page: ReceiptPage


class ReceiptResponse(DataResponse):
    receipt: Receipt


class ReceiptMatchRequest(ApiModel):
    transaction_id: str = Field(min_length=1, max_length=512)
    expected_linked_transaction_id: None = Field(...)
    confirmed: Literal[True]

    @field_validator("transaction_id")
    @classmethod
    def transaction_id_must_be_safe(cls, value: str) -> str:
        if value != value.strip() or any(
            ord(character) < 32 or ord(character) == 127 for character in value
        ):
            raise ValueError("Transaction ID is invalid")
        return value


class ReceiptMatchResponse(ContractResponse):
    status: Literal["matched"]
    receipt: Receipt


class ErrorDetail(ApiModel):
    code: str
    message: str


class ErrorResponse(ContractResponse):
    error: ErrorDetail


def provenance(provider: Literal["demo", "live"]) -> Provenance:
    return Provenance(provider=provider, fetched_at=datetime.now(timezone.utc))


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _pick(value: Any, *paths: str, default: Any = None) -> Any:
    for path in paths:
        current = value
        for part in path.split("."):
            current = _mapping(current).get(part)
            if current is None:
                break
        if current is not None:
            return current
    return default


def _text(value: Any, default: str = "") -> str:
    if isinstance(value, Mapping):
        value = value.get("name") or value.get("displayName")
    return str(value) if value is not None else default


def _required_text(value: Any) -> str:
    text = _text(value).strip()
    if not text:
        raise ValueError("Required upstream text is missing")
    return text


def _money(value: Any) -> float:
    return round(float(value or 0), 2)


def _required_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"Required upstream {name} boolean is missing or invalid")
    return value


def _identifier(value: Any) -> str:
    identifier = str(value).strip() if value is not None else ""
    if not identifier:
        raise ValueError("Required upstream identifier is missing")
    return identifier


def _account_identifier(value: Any) -> str:
    identifier = str(value) if value is not None else ""
    if (
        not identifier
        or len(identifier) > 128
        or not identifier[0].isalnum()
        or any(
            not (character.isascii() and (character.isalnum() or character in "._:-"))
            for character in identifier
        )
    ):
        raise ValueError("Required upstream account identifier is invalid")
    return identifier


def _optional_text(value: Any) -> Optional[str]:
    if value is None or isinstance(value, (Mapping, list, tuple, set)):
        return None
    return str(value)


def _optional_business_context(value: Any) -> Optional[str]:
    if not isinstance(value, Mapping):
        return None
    name = value.get("name")
    if not isinstance(name, str):
        return None
    if any(
        ord(character) < 32 or 127 <= ord(character) <= 159
        for character in name
    ):
        return None
    normalized = " ".join(name.split())
    if not normalized or len(normalized) > 120:
        return None
    return normalized


def _optional_transaction_descriptor(
    value: Any,
    *,
    kind: Literal["statement", "provider-description"],
    field: Literal["plaidName", "dataProviderDescription"],
) -> Optional[TransactionDescriptor]:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError(f"Upstream transaction descriptor {field} must be text")
    if len(value.encode("utf-8")) > MAX_TRANSACTION_DESCRIPTOR_BYTES:
        raise ValueError(
            f"Upstream transaction descriptor {field} exceeded "
            f"{MAX_TRANSACTION_DESCRIPTOR_BYTES} bytes"
        )
    if any(
        ord(character) < 32 and character not in "\t\r\n"
        or 127 <= ord(character) <= 159
        for character in value
    ):
        raise ValueError(f"Upstream transaction descriptor {field} is invalid")
    return TransactionDescriptor(
        kind=kind,
        text=value,
        source=TransactionDescriptorSource(system="monarch", field=field),
    )


def _optional_http_url(value: Any) -> Optional[str]:
    if value is None:
        return None
    candidate = str(value).strip()
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None
    return candidate if parsed.scheme in ("http", "https") and parsed.netloc else None


def _date(value: Any) -> date:
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _items(payload: Any, *paths: str) -> list[Mapping[str, Any]]:
    if isinstance(payload, list):
        return [_mapping(item) for item in payload]
    values = _pick(payload, *paths, default=[])
    return [_mapping(item) for item in values] if isinstance(values, list) else []


def _bounded_items(
    payload: Any,
    dataset: str,
    maximum: int,
    *paths: str,
) -> list[Mapping[str, Any]]:
    if isinstance(payload, list):
        values = payload
    elif isinstance(payload, Mapping):
        missing = object()
        values: Any = missing
        for path in paths:
            current: Any = payload
            for part in path.split("."):
                if not isinstance(current, Mapping) or part not in current:
                    current = missing
                    break
                current = current[part]
            if current is not missing:
                values = current
                break
        if values is missing:
            raise ValueError(f"Upstream {dataset} collection is missing")
    else:
        raise ValueError(f"Upstream {dataset} response must be an object or array")
    if not isinstance(values, list):
        raise ValueError(f"Upstream {dataset} collection must be an array")
    if len(values) > maximum:
        raise ValueError(f"Upstream {dataset} collection exceeded {maximum} items")
    if any(not isinstance(item, Mapping) for item in values):
        raise ValueError(f"Upstream {dataset} collection contains an invalid item")
    return list(values)


def normalize_category_ref(raw: Any) -> Optional[CategoryRef]:
    value = _mapping(raw)
    identifier = _pick(value, "id")
    if not identifier:
        return None
    return CategoryRef(id=_identifier(identifier), name=_text(_pick(value, "name"), "Uncategorized"))


def normalize_transaction_tag_ref(raw: Any) -> TransactionTagRef:
    if not isinstance(raw, Mapping):
        raise ValueError("Upstream transaction tag must be an object")
    return TransactionTagRef(
        id=_identifier(_pick(raw, "id")),
        name=_required_text(_pick(raw, "name")),
    )


def normalize_account_ref(raw: Any) -> AccountRef:
    value = _mapping(raw)
    return AccountRef(
        id=_account_identifier(_pick(value, "id")),
        display_name=_text(_pick(value, "displayName", "display_name", "name"), "Unknown account"),
        mask=_optional_text(_pick(value, "mask", "last4")),
    )


def normalize_transaction(raw: Any) -> Transaction:
    value = _mapping(raw)
    merchant = _mapping(_pick(value, "merchant", default={}))
    tags = _pick(value, "tags", default=[])
    if not isinstance(tags, list):
        raise ValueError("Upstream transaction tags must be an array")
    tag_references = [normalize_transaction_tag_ref(tag) for tag in tags]
    review_assignee = _mapping(
        _pick(value, "reviewAssignee", "needsReviewByUser", default={})
    )
    review_assignee_id = _pick(review_assignee, "id")
    review_assignee_name = _pick(review_assignee, "name")
    statement_descriptors = [
        descriptor
        for descriptor in (
            _optional_transaction_descriptor(
                _pick(value, "plaidName"),
                kind="statement",
                field="plaidName",
            ),
            _optional_transaction_descriptor(
                _pick(value, "dataProviderDescription"),
                kind="provider-description",
                field="dataProviderDescription",
            ),
        )
        if descriptor is not None
    ]
    return Transaction(
        id=_identifier(_pick(value, "id")),
        date=_date(_pick(value, "date", "postedDate", "createdAt")),
        amount=_money(_pick(value, "amount")),
        merchant=Merchant(
            name=_text(_pick(merchant, "name", default=_pick(value, "merchantName")), "Unknown merchant"),
            logo_url=_optional_http_url(_pick(merchant, "logoUrl", "logo_url")),
        ),
        business_context=_optional_business_context(value.get("businessEntity")),
        category=normalize_category_ref(_pick(value, "category", default={})),
        account=normalize_account_ref(_pick(value, "account", default={})),
        is_pending=bool(_pick(value, "isPending", "pending", default=False)),
        is_recurring=bool(_pick(value, "isRecurring", "recurring", default=False)),
        review_status=(
            "needs_review"
            if _required_bool(
                _pick(value, "needsReview", "needs_review"),
                "needsReview",
            )
            else "reviewed"
        ),
        review_assignee=(
            ReviewAssigneeRef(
                id=_identifier(review_assignee_id),
                name=_required_text(review_assignee_name),
            )
            if review_assignee_id is not None and review_assignee_name is not None
            else None
        ),
        statement_descriptors=statement_descriptors,
        notes=_optional_text(_pick(value, "notes")),
        tags=[tag.name for tag in tag_references],
        tag_references=tag_references,
    )


def normalize_receipt_attachment(raw: Any) -> ReceiptAttachment:
    value = _mapping(raw)
    extension = _optional_text(_pick(value, "extension"))
    media_type = {
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "png": "image/png",
        "pdf": "application/pdf",
    }.get(extension.lower().lstrip(".")) if extension else None
    return ReceiptAttachment(
        id=_identifier(_pick(value, "id")),
        media_type=media_type,
        size_bytes=_pick(value, "sizeBytes", "size_bytes"),
        download_available=_required_bool(
            _pick(value, "downloadAvailable", "download_available"),
            "download availability",
        ),
    )


def normalize_receipt(raw: Any) -> Receipt:
    value = _mapping(raw)
    upstream_status = _required_text(_pick(value, "status"))
    linked_transaction_id = _optional_text(
        _pick(value, "linkedTransactionId", "linked_transaction_id")
    )
    if upstream_status in {"in_progress", "pending"}:
        status = "processing"
    elif upstream_status in {"pending_matches", "completed"}:
        status = "matched" if linked_transaction_id else "awaiting_match"
    elif upstream_status == "failed":
        status = "failed"
    else:
        raise ValueError("Upstream receipt status is invalid")
    source = _required_text(_pick(value, "source"))
    if source not in {"upload", "email"}:
        raise ValueError("Upstream receipt source is invalid")
    created = _pick(value, "createdAt", "created_at")
    if created is None:
        created_at = None
    elif isinstance(created, datetime):
        created_at = created
    elif isinstance(created, str):
        created_at = datetime.fromisoformat(created.replace("Z", "+00:00"))
    else:
        raise ValueError("Upstream receipt creation time is invalid")
    if created_at is not None and created_at.tzinfo is None:
        raise ValueError("Upstream receipt creation time must include a timezone")
    attachments = _pick(value, "attachments", default=[])
    if not isinstance(attachments, list):
        raise ValueError("Upstream receipt attachments must be an array")
    return Receipt(
        id=_identifier(_pick(value, "id")),
        source=source,
        status=status,
        created_at=created_at,
        linked_transaction_id=linked_transaction_id,
        attachments=[normalize_receipt_attachment(item) for item in attachments],
    )


def normalize_transactions(payload: Any) -> list[Transaction]:
    return [
        normalize_transaction(item)
        for item in _items(payload, "transactions", "allTransactions.results", "results")
    ]


def normalize_transaction_splits(payload: Any) -> list[TransactionSplit]:
    transaction = _pick(payload, "getTransaction", default=payload)
    if not isinstance(transaction, Mapping):
        raise ValueError("Upstream split detail was malformed")
    splits = transaction.get("splitTransactions")
    if splits is None:
        splits = transaction.get("splits")
    if not isinstance(splits, list):
        raise ValueError("Upstream split detail was malformed")
    normalized = []
    for item in splits:
        amount = _pick(item, "amount")
        merchant_name = _pick(item, "merchant.name", "merchantName")
        if amount is None or not _text(merchant_name).strip():
            raise ValueError("Upstream split detail was malformed")
        normalized.append(
            TransactionSplit(
                id=_identifier(_pick(item, "id")),
                amount=_money(amount),
                merchant_name=_text(merchant_name),
                category=normalize_category_ref(_pick(item, "category", default={})),
            )
        )
    return normalized


def normalize_categories(payload: Any) -> list[Category]:
    normalized = []
    for item in _bounded_items(
        payload,
        "categories",
        MAX_CATEGORIES,
        "categories",
        "transactionCategories",
        "results",
    ):
        group = _pick(item, "group")
        group_id = _optional_text(_pick(item, "groupId"))
        group_name = _text(group, "") or None
        if isinstance(group, Mapping):
            group_id = _identifier(_pick(group, "id"))
        normalized.append(
            Category(
                id=_identifier(_pick(item, "id")),
                name=_required_text(_pick(item, "name")),
                group_id=group_id,
                group=group_name,
                icon=_optional_text(_pick(item, "icon")),
                is_active=not bool(_pick(item, "isDisabled", default=False)),
            )
        )
    return normalized


def normalize_category_groups(payload: Any) -> list[CategoryGroup]:
    return [
        CategoryGroup(
            id=_identifier(_pick(item, "id")),
            name=_required_text(_pick(item, "name")),
            is_active=not bool(_pick(item, "isDisabled", default=False)),
        )
        for item in _bounded_items(
            payload,
            "category groups",
            MAX_CATEGORY_GROUPS,
            "categoryGroups",
            "transactionCategoryGroups",
            "results",
        )
    ]


def normalize_transaction_tags(payload: Any) -> list[TransactionTag]:
    return [
        TransactionTag(
            id=_identifier(_pick(item, "id")),
            name=_required_text(_pick(item, "name")),
            is_active=not bool(_pick(item, "isDisabled", default=False)),
        )
        for item in _bounded_items(
            payload,
            "transaction tags",
            MAX_TRANSACTION_TAGS,
            "householdTransactionTags",
            "transactionTags",
            "tags",
            "results",
        )
    ]


def normalize_accounts(payload: Any) -> list[Account]:
    return [
        Account(
            id=_account_identifier(_pick(item, "id")),
            display_name=_required_text(_pick(item, "displayName", "name")),
            type=_text(_pick(item, "type.name", "type"), "unknown"),
            mask=_pick(item, "mask", "last4"),
            institution=_text(_pick(item, "institution.name", "institution"), "") or None,
            current_balance=_money(_pick(item, "currentBalance", "balance")),
            is_active=(
                bool(_pick(item, "isActive", "active"))
                if _pick(item, "isActive", "active") is not None
                else not bool(_pick(item, "deactivatedAt"))
            ),
        )
        for item in _bounded_items(
            payload,
            "accounts",
            MAX_ACCOUNTS,
            "accounts",
            "results",
        )
    ]


def normalize_recurring(payload: Any) -> list[RecurringObligation]:
    items = _bounded_items(
        payload,
        "recurring obligations",
        MAX_RECURRING_OBLIGATIONS,
        "recurring",
        "recurringTransactions",
        "recurringTransactionItems",
        "results",
    )
    return [
        RecurringObligation(
            id=_identifier(_pick(item, "id", "stream.id")),
            merchant=_text(
                _pick(item, "merchant.name", "merchant", "stream.merchant.name"),
                "Unknown merchant",
            ),
            amount=_money(_pick(item, "amount", "lastAmount", "stream.amount")),
            frequency=_text(
                _pick(item, "frequency", "cadence", "stream.frequency"),
                "unknown",
            ),
            next_expected_date=(
                _date(_pick(item, "nextExpectedDate", "nextDate", "date"))
                if _pick(item, "nextExpectedDate", "nextDate", "date")
                else None
            ),
            account=(
                normalize_account_ref(_pick(item, "account"))
                if _pick(item, "account")
                else None
            ),
            category=normalize_category_ref(_pick(item, "category", default={})),
        )
        for item in items
    ]


def normalize_budgets(payload: Any, period_start: Optional[date] = None) -> list[Budget]:
    budget_rows = []
    if isinstance(payload, Mapping) and "budgetData" in payload:
        budget_rows = _bounded_items(
            payload,
            "budget rows",
            MAX_BUDGET_ROWS,
            "budgetData.monthlyAmountsByCategory",
        )
        items: list[Mapping[str, Any]] = []
    else:
        items = _bounded_items(
            payload,
            "budget rows",
            MAX_BUDGET_ROWS,
            "budgets",
            "results",
        )
    category_names = {}
    category_count = 0
    category_groups = (
        _bounded_items(
            payload,
            "budget category groups",
            MAX_CATEGORY_GROUPS,
            "categoryGroups",
        )
        if budget_rows
        else []
    )
    for group in category_groups:
        categories = _bounded_items(
            group,
            "budget categories",
            MAX_CATEGORIES,
            "categories",
        )
        category_count += len(categories)
        if category_count > MAX_CATEGORIES:
            raise ValueError(
                f"Upstream budget categories exceeded {MAX_CATEGORIES} items"
            )
        for category in categories:
            category_names[_identifier(_pick(category, "id"))] = _required_text(
                _pick(category, "name")
            )
    if budget_rows:
        for row in budget_rows:
            category_id = _identifier(_pick(row, "category.id"))
            monthly_amounts = _bounded_items(
                row,
                "budget monthly amounts",
                1,
                "monthlyAmounts",
            )
            for monthly in monthly_amounts:
                month = _date(_pick(monthly, "month"))
                if period_start is not None and month != period_start:
                    raise ValueError("Upstream budget month did not match the requested period")
                items.append({
                    "category": {
                        "id": category_id,
                        "name": category_names.get(category_id),
                    },
                    "budgeted": _pick(
                        monthly,
                        "plannedCashFlowAmount",
                        "plannedSetAsideAmount",
                        default=0,
                    ),
                    "spent": _pick(monthly, "actualAmount", default=0),
                })
        if len(items) > MAX_BUDGET_ROWS:
            raise ValueError(f"Upstream budget rows exceeded {MAX_BUDGET_ROWS} items")
    normalized = []
    for item in items:
        category_raw = _pick(item, "category", default={})
        if not isinstance(category_raw, Mapping):
            category_raw = {"id": _pick(item, "categoryId"), "name": category_raw}
        category = CategoryRef(
            id=_identifier(_pick(category_raw, "id", default=_pick(item, "categoryId"))),
            name=_required_text(
                _pick(category_raw, "name", default=_pick(item, "categoryName"))
            ),
        )
        budgeted = abs(_money(_pick(item, "budgeted", "budgetAmount", "planned")))
        spent = abs(_money(_pick(item, "spent", "actual")))
        remaining = _money(budgeted - spent)
        percent = _pick(item, "percentUsed")
        normalized.append(Budget(
            category=category,
            budgeted=budgeted,
            spent=spent,
            remaining=remaining,
            percent_used=abs(round(float(percent), 2)) if percent is not None else (
                round(abs(spent) / abs(budgeted) * 100, 2) if budgeted else None
            ),
        ))
    return normalized


def normalize_cashflow(
    payload: Any,
    start: str,
    end: str,
    provider: Literal["demo", "live"],
) -> CashflowResponse:
    income = abs(_money(_pick(payload, "income", "totalIncome", "summary.summary.sumIncome")))
    raw_expenses = _money(
        _pick(payload, "expenses", "totalExpenses", "summary.summary.sumExpense")
    )
    expenses = -abs(raw_expenses)
    net = _money(_pick(payload, "net", "netCashflow", default=income + expenses))
    categories = []
    for item in _items(payload, "byCategory", "by_category", "categories"):
        amount = _money(_pick(item, "amount", "summary.sum"))
        category_type = _text(_pick(item, "groupBy.category.group.type"), "").lower()
        if category_type == "expense":
            amount = -abs(amount)
        elif category_type == "income":
            amount = abs(amount)
        categories.append(CashflowCategory(
            category=_text(
                _pick(item, "category.name", "category", "groupBy.category.name"),
                "Uncategorized",
            ),
            amount=amount,
        ))
    return CashflowResponse(
        provenance=provenance(provider),
        start_date=_date(_pick(payload, "startDate", default=start)),
        end_date=_date(_pick(payload, "endDate", default=end)),
        income=income,
        expenses=expenses,
        net=net,
        by_category=categories,
    )
