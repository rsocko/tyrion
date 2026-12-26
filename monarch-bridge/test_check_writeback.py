import base64
import asyncio
import dataclasses
import sqlite3
import threading
import logging
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncByteStream, AsyncClient

import main
from check_writeback import Journal
from contract import CheckWritebackRequest
from receipt_probe import AttachmentMetadata, TransactionAttachmentSnapshot


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def setup(monkeypatch):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE operations (operation_key TEXT PRIMARY KEY, transaction_key TEXT NOT NULL, "
               "fingerprint TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL, reconciliation TEXT)")
    db.commit()
    journal = object.__new__(Journal)
    journal.secret = b"synthetic journal key"

    @contextmanager
    def connect():
        with db:
            yield db

    journal.connect = connect
    monkeypatch.setattr(main, "check_journal", lambda: journal)
    lock = threading.Lock()

    class MemoryLease:
        def __init__(self, path):
            pass

        def acquire(self):
            if not lock.acquire(blocking=False):
                raise RuntimeError("busy")

        def release(self):
            lock.release()

    monkeypatch.setattr(main, "_SessionLease", MemoryLease)
    monkeypatch.setattr(main, "SETTINGS", dataclasses.replace(main.SETTINGS, api_token="invented-test-token"))
    monkeypatch.setattr(main, "DEMO_MODE", True)
    monkeypatch.setattr(main, "CHECK_DEMO_PAYEES", {})
    monkeypatch.setattr(main, "CHECK_DEMO_ATTACHMENTS", {})
    transaction = {
        "id": "tx-synthetic", "date": "2026-01-02", "amount": -12.34,
        "pending": False, "merchant": {"name": "Old"},
        "account": {"id": "account-synthetic"},
    }
    monkeypatch.setattr(main.DemoProvider, "get_transaction_detail",
                        lambda ref: dict(transaction) if ref == transaction["id"] else None)
    try:
        async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test",
                               headers={"Authorization": "Bearer invented-test-token"}) as client:
            yield client, transaction, db
    finally:
        db.close()


async def snapshot(client):
    response = await client.get("/check-writebacks/transactions/tx-synthetic")
    assert response.status_code == 200
    return response.json()


def request(snap, action):
    return {"contractVersion": "1.0", "transactionRef": "tx-synthetic",
            "snapshotToken": snap["snapshotToken"], "action": action}


def attachment():
    return {"type": "attachment", "confirmed": True, "contentType": "application/pdf",
            "contentBase64": base64.b64encode(b"%PDF-1.7\nsynthetic pdf").decode()}


@pytest.mark.anyio
async def test_auth_validation_and_noop(setup):
    client, _, _ = setup
    assert (await client.get("/check-writebacks/transactions/tx-synthetic", headers={"Authorization": ""})).status_code == 401
    snap = await snapshot(client)
    assert snap["amountMinor"] == -1234
    assert snap["eligible"] and snap["attachmentCount"] == 0
    url = "/check-writebacks/operations/op-1"
    data = request(snap, {"type": "payee", "confirmed": 1, "merchantName": "Old"})
    assert (await client.post(url, json=data)).status_code == 422
    data["action"]["confirmed"] = True
    response = await client.post(url, json=data)
    assert response.status_code == 200
    assert response.json()["status"] == "unchanged"
    assert (await client.post(url, json=data)).json() == response.json()
    data["action"]["merchantName"] = "New"
    assert (await client.post(url, json=data)).json()["error"]["code"] == "operation_conflict"


@pytest.mark.anyio
async def test_replay_only_missing_never_reads_or_claims(setup, monkeypatch):
    client, _, db = setup
    snapshot_read = AsyncMock(side_effect=AssertionError("unexpected snapshot"))
    client_read = AsyncMock(side_effect=AssertionError("unexpected client"))
    monkeypatch.setattr(main, "check_snapshot", snapshot_read)
    monkeypatch.setattr(main, "get_client", client_read)
    monkeypatch.setattr(main, "DEMO_MODE", False)
    journal = main.check_journal()
    claim = MagicMock(wraps=journal.claim)
    monkeypatch.setattr(journal, "claim", claim)
    data = {"contractVersion": "1.0", "transactionRef": "tx-synthetic",
            "snapshotToken": "0" * 64, "action": attachment()}
    response = await client.post("/check-writebacks/operations/missing/replay", json=data)
    assert response.status_code == 404 and response.json()["error"]["code"] == "operation_not_found"
    assert db.execute("SELECT COUNT(*) FROM operations").fetchone()[0] == 0
    snapshot_read.assert_not_awaited()
    client_read.assert_not_awaited()
    claim.assert_not_called()
    status = await client.get("/check-writebacks/operations/missing")
    assert status.status_code == 404 and "X-Check-Replay-Only-Supported" not in status.headers


@pytest.mark.anyio
async def test_replay_route_requires_service_auth(setup):
    client, _, db = setup
    data = {"contractVersion": "1.0", "transactionRef": "tx-synthetic",
            "snapshotToken": "0" * 64, "action": attachment()}
    response = await client.post("/check-writebacks/operations/missing/replay", json=data,
                                 headers={"Authorization": ""})
    assert response.status_code == 401 and response.json()["error"]["code"] == "bridge_auth_required"
    assert db.execute("SELECT COUNT(*) FROM operations").fetchone()[0] == 0


@pytest.mark.anyio
async def test_legacy_replica_cannot_route_replay_to_mutation():
    legacy = FastAPI()
    writes = []

    @legacy.post("/check-writebacks/operations/{operation_id}")
    async def legacy_create(operation_id: str):
        writes.append(operation_id)
        return {"status": "succeeded"}

    async with AsyncClient(transport=ASGITransport(app=legacy), base_url="http://test") as client:
        response = await client.post("/check-writebacks/operations/example/replay", json={})
    assert response.status_code == 404
    assert writes == []


@pytest.mark.anyio
async def test_replay_only_stored_status_and_conflict_skip_preflight(setup, monkeypatch):
    client, _, db = setup
    snap = await snapshot(client)
    data = request(snap, {"type": "payee", "confirmed": True, "merchantName": "New"})
    url = "/check-writebacks/operations/replay"
    original = await client.post(url, json=data)
    assert original.status_code == 200 and original.json()["status"] == "succeeded"
    status = await client.get(url)
    assert status.status_code == 200
    assert status.headers["X-Check-Replay-Only-Supported"] == "1"
    monkeypatch.setattr(main, "DEMO_MODE", False)
    snapshot_read = AsyncMock(side_effect=AssertionError("unexpected snapshot"))
    client_read = AsyncMock(side_effect=AssertionError("unexpected client"))
    monkeypatch.setattr(main, "check_snapshot", snapshot_read)
    monkeypatch.setattr(main, "get_client", client_read)
    replay = await client.post(url + "/replay", json=data)
    assert replay.status_code == 200 and replay.json() == original.json()
    changed = request(snap, {"type": "payee", "confirmed": True, "merchantName": "Different"})
    conflict = await client.post(url + "/replay", json=changed)
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "operation_conflict"
    assert db.execute("SELECT COUNT(*) FROM operations").fetchone()[0] == 1
    snapshot_read.assert_not_awaited()
    client_read.assert_not_awaited()


@pytest.mark.anyio
async def test_replay_only_journal_loss_after_status_does_not_mutate(setup, monkeypatch):
    client, _, db = setup
    snap = await snapshot(client)
    data = request(snap, {"type": "payee", "confirmed": True, "merchantName": "New"})
    url = "/check-writebacks/operations/lost"
    assert (await client.post(url, json=data)).status_code == 200
    status = await client.get(url)
    assert status.headers["X-Check-Replay-Only-Supported"] == "1"
    db.execute("DELETE FROM operations")
    db.commit()
    snapshot_read = AsyncMock(side_effect=AssertionError("unexpected snapshot"))
    monkeypatch.setattr(main, "check_snapshot", snapshot_read)
    result = await client.post(url + "/replay", json=data)
    assert result.status_code == 404 and result.json()["error"]["code"] == "operation_not_found"
    assert db.execute("SELECT COUNT(*) FROM operations").fetchone()[0] == 0
    snapshot_read.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("value", ["true", "false", "TRUE", "1", "", "true, true"])
async def test_retired_replay_header_is_rejected(setup, value):
    client, _, db = setup
    data = {"contractVersion": "1.0", "transactionRef": "tx-synthetic",
            "snapshotToken": "0" * 64, "action": attachment()}
    response = await client.post("/check-writebacks/operations/missing", json=data,
                                 headers={"X-Check-Replay-Only": value})
    assert response.status_code == 400 and response.json()["error"]["code"] == "invalid_request"
    assert db.execute("SELECT COUNT(*) FROM operations").fetchone()[0] == 0


@pytest.mark.anyio
async def test_retired_replay_header_rejects_duplicates(setup):
    client, _, db = setup
    data = {"contractVersion": "1.0", "transactionRef": "tx-synthetic",
            "snapshotToken": "0" * 64, "action": attachment()}
    response = await client.post(
        "/check-writebacks/operations/missing", json=data,
        headers=[("X-Check-Replay-Only", "true"), ("X-Check-Replay-Only", "true")],
    )
    assert response.status_code == 400 and response.json()["error"]["code"] == "invalid_request"
    assert db.execute("SELECT COUNT(*) FROM operations").fetchone()[0] == 0


@pytest.mark.anyio
async def test_snapshot_guard_and_demo_updates(setup):
    client, tx, _ = setup
    snap = await snapshot(client)
    tx["amount"] = -99
    data = request(snap, {"type": "payee", "confirmed": True, "merchantName": "New"})
    result = await client.post("/check-writebacks/operations/op-2", json=data)
    assert result.status_code == 409 and result.json()["error"]["code"] == "snapshot_mismatch"
    snap = await snapshot(client)
    data["snapshotToken"] = snap["snapshotToken"]
    assert (await client.post("/check-writebacks/operations/op-2", json=data)).json()["status"] == "succeeded"
    assert (await snapshot(client))["payee"] == "New"
    snap = await snapshot(client)
    result = await client.post("/check-writebacks/operations/op-3", json=request(snap, attachment()))
    assert result.json()["status"] == "succeeded"
    assert (await snapshot(client))["attachmentCount"] == 1
    tx["pending"] = True
    assert (await client.get("/check-writebacks/transactions/tx-synthetic")).status_code == 409
    tx["pending"] = False
    tx["amount"] = 1
    snap = await snapshot(client)
    assert not snap["eligible"]
    assert (await client.post("/check-writebacks/operations/op-4", json=request(snap, attachment()))).status_code == 409


@pytest.mark.anyio
async def test_uncertain_attachment_is_durable_and_requires_reconciliation(setup, monkeypatch):
    client, tx, db = setup
    monkeypatch.setattr(main, "DEMO_MODE", False)
    provider = AsyncMock()
    provider.get_transaction_details.return_value = {"getTransaction": tx}
    monkeypatch.setattr(main, "get_client", AsyncMock(return_value=provider))
    monkeypatch.setattr(main, "list_transaction_attachments", AsyncMock(
        return_value=TransactionAttachmentSnapshot("tx-synthetic", ())))
    upload = AsyncMock(side_effect=RuntimeError("private error"))
    monkeypatch.setattr(main, "upload_transaction_attachment", upload)
    snap = await snapshot(client)
    payload = request(snap, attachment())
    url = "/check-writebacks/operations/uncertain"
    result = await client.post(url, json=payload)
    assert result.json()["status"] == "unknown"
    assert (await client.post(url, json=payload)).json() == result.json()
    assert upload.await_count == 1
    blocked = await client.post("/check-writebacks/operations/next", json=payload)
    assert blocked.status_code == 409 and blocked.json()["error"]["code"] == "attachment_unresolved"
    assert (await client.get(url)).json() == result.json()
    for wrong_outcome in ("applied", "not_applied"):
        mismatch = {"contractVersion": "1.0", "confirmed": True, "outcome": wrong_outcome}
        rejected = await client.post(url + "/reconcile", json=mismatch)
        assert rejected.status_code == 409 and rejected.json()["error"]["code"] == "reconciliation_conflict"
    assert (await client.get(url)).json()["reconciliationOutcome"] is None
    invalid = {"contractVersion": "1.0", "confirmed": 1, "outcome": "not_attached"}
    assert (await client.post(url + "/reconcile", json=invalid)).status_code == 422
    invalid["confirmed"] = True
    result = await client.post(url + "/reconcile", json=invalid)
    assert result.json()["reconciliationOutcome"] == "not_attached"
    assert result.json()["reconciliationBasis"] == "operator_asserted"
    assert (await client.post("/check-writebacks/operations/next", json=payload)).json()["status"] == "unknown"
    assert upload.await_count == 2
    contents = repr(db.execute("SELECT * FROM operations").fetchall())
    assert "tx-synthetic" not in contents and "synthetic pdf" not in contents
    assert "private error" not in contents and "account-synthetic" not in contents


@pytest.mark.anyio
async def test_attachment_verification_and_reconcile_conflicts(setup, monkeypatch):
    client, tx, _ = setup
    monkeypatch.setattr(main, "DEMO_MODE", False)
    provider = AsyncMock()
    provider.get_transaction_details.return_value = {"getTransaction": tx}
    monkeypatch.setattr(main, "get_client", AsyncMock(return_value=provider))
    metadata = AttachmentMetadata("attachment-synthetic", None, None, None, False)
    calls = AsyncMock(side_effect=[
        TransactionAttachmentSnapshot("tx-synthetic", ()),
        TransactionAttachmentSnapshot("tx-synthetic", ()),
        TransactionAttachmentSnapshot("tx-synthetic", (metadata,)),
    ])
    monkeypatch.setattr(main, "list_transaction_attachments", calls)
    upload = AsyncMock(return_value=metadata)
    monkeypatch.setattr(main, "upload_transaction_attachment", upload)
    snap = await snapshot(client)
    result = await client.post("/check-writebacks/operations/verified", json=request(snap, attachment()))
    assert result.json()["status"] == "succeeded"
    assert upload.await_args.kwargs["filename"] == "check.pdf"
    reconcile = {"contractVersion": "1.0", "confirmed": True, "outcome": "attached"}
    assert (await client.post("/check-writebacks/operations/verified/reconcile", json=reconcile)).status_code == 409


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["account", "date", "payee", "attachments"])
async def test_each_identity_change_rejects_write(setup, change):
    client, tx, _ = setup
    snap = await snapshot(client)
    if change == "account":
        tx["account"] = {"id": "different-account"}
    elif change == "date":
        tx["date"] = "2026-01-03"
    elif change == "payee":
        tx["merchant"] = {"name": "Different"}
    else:
        main.CHECK_DEMO_ATTACHMENTS["tx-synthetic"] = ["different-attachment"]
    action = {"type": "payee", "confirmed": True, "merchantName": "New"}
    response = await client.post("/check-writebacks/operations/guarded", json=request(snap, action))
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "snapshot_mismatch"
    assert (await client.get("/check-writebacks/operations/guarded")).status_code == 404


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["attachment", "payee"])
async def test_inflight_claim_replay_and_reconcile_are_serialized(setup, monkeypatch, kind):
    client, tx, _ = setup
    monkeypatch.setattr(main, "DEMO_MODE", False)
    provider = AsyncMock()
    provider.get_transaction_details.return_value = {"getTransaction": tx}
    monkeypatch.setattr(main, "get_client", AsyncMock(return_value=provider))
    monkeypatch.setattr(main, "list_transaction_attachments", AsyncMock(
        return_value=TransactionAttachmentSnapshot("tx-synthetic", ())))
    entered, finish = asyncio.Event(), asyncio.Event()

    async def upload(*args, **kwargs):
        entered.set()
        await finish.wait()
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(main, "upload_transaction_attachment", upload)
    provider.update_transaction.side_effect = upload
    snap = await snapshot(client)
    action = attachment() if kind == "attachment" else {
        "type": "payee", "confirmed": True, "merchantName": "New",
    }
    data = request(snap, action)
    url = "/check-writebacks/operations/inflight"
    task = asyncio.create_task(client.post(url, json=data))
    await asyncio.wait_for(entered.wait(), 2)
    status = await client.get(url)
    assert status.json()["status"] == "unknown"
    assert status.headers["X-Check-Replay-Only-Supported"] == "1"
    assert (await client.post(url, json=data)).json()["error"]["code"] == "writeback_busy"
    replay = await client.post(url + "/replay", json=data)
    assert replay.status_code == 409 and replay.json()["error"]["code"] == "writeback_busy"
    reconcile = {"contractVersion": "1.0", "confirmed": True,
                 "outcome": "not_attached" if kind == "attachment" else "not_applied"}
    assert (await client.post(url + "/reconcile", json=reconcile)).json()["error"]["code"] == "writeback_busy"
    finish.set()
    assert (await task).json()["status"] == "unknown"
    assert (await client.post(url + "/reconcile", json=reconcile)).json()["reconciliationBasis"] == "operator_asserted"


@pytest.mark.anyio
async def test_invalid_attachment_and_limits(setup):
    client, _, _ = setup
    snap = await snapshot(client)
    action = attachment()
    action["contentBase64"] = "not-base64!"
    response = await client.post("/check-writebacks/operations/invalid", json=request(snap, action))
    assert response.status_code == 422 and response.json()["error"]["code"] == "invalid_attachment"
    action["contentBase64"] = base64.b64encode(b"not a pdf").decode()
    assert (await client.post("/check-writebacks/operations/invalid", json=request(snap, action))).status_code == 422
    action["contentBase64"] = base64.b64encode(b"%PDF-x!").decode().replace("IQ==", "IR==")
    assert (await client.post("/check-writebacks/operations/invalid", json=request(snap, action))).status_code == 422
    response = await client.post("/check-writebacks/operations/invalid", content=b"x" * 2_800_001)
    assert response.status_code == 413
    assert (await client.get("/check-writebacks/operations/invalid")).status_code == 404


@pytest.mark.anyio
@pytest.mark.parametrize("media,signature", [
    ("application/pdf", b"%PDF-"),
    ("image/png", b"\x89PNG\r\n\x1a\n"),
    ("image/jpeg", b"\xff\xd8\xff"),
])
async def test_valid_attachment_media_at_size_limit(setup, media, signature):
    client, _, _ = setup
    snap = await snapshot(client)
    content = signature + b"x" * (2 * 1024 * 1024 - len(signature))
    action = {"type": "attachment", "confirmed": True, "contentType": media,
              "contentBase64": base64.b64encode(content).decode()}
    response = await client.post("/check-writebacks/operations/size-boundary", json=request(snap, action))
    assert response.status_code == 200 and response.json()["status"] == "succeeded"


@pytest.mark.anyio
@pytest.mark.parametrize("field,value", [
    ("pending", None), ("pending", "false"), ("account", None),
    ("account", {}), ("amount", None), ("amount", "12.34"),
    ("amount", True), ("amount", float("nan")),
])
async def test_malformed_snapshot_fails_closed(setup, field, value):
    client, tx, _ = setup
    tx[field] = value
    result = await client.get("/check-writebacks/transactions/tx-synthetic")
    assert result.status_code == 502 and result.json()["error"]["code"] == "snapshot_unavailable"


@pytest.mark.anyio
async def test_auth_precedes_stream_and_chunked_body_is_bounded(setup):
    client, _, _ = setup

    class Body(AsyncByteStream):
        def __init__(self):
            self.consumed = 0

        async def __aiter__(self):
            for _ in range(4):
                self.consumed += 1
                yield b"x" * 1_000_000

    body = Body()
    response = await client.post("/check-writebacks/operations/stream",
                                 content=body, headers={"Authorization": ""})
    assert response.status_code == 401
    assert body.consumed == 0
    body = Body()
    response = await client.post("/check-writebacks/operations/stream", content=body)
    assert response.status_code == 413
    assert body.consumed == 3


@pytest.mark.anyio
async def test_errors_and_transport_logs_are_sanitized(setup, monkeypatch, caplog):
    client, _, _ = setup
    monkeypatch.setattr(main, "DEMO_MODE", False)
    provider = AsyncMock()
    provider.get_transaction_details.side_effect = RuntimeError("private-upstream-detail")
    monkeypatch.setattr(main, "get_client", AsyncMock(return_value=provider))
    with caplog.at_level(logging.INFO):
        response = await client.get("/check-writebacks/transactions/tx-synthetic")
        logging.getLogger("uvicorn.access").info("GET /check-writebacks/transactions/tx-synthetic")
        logging.getLogger("httpx").info("POST https://api.cloudinary.com/private-signed-url")
    assert response.status_code == 502
    assert "private-upstream-detail" not in response.text
    assert "tx-synthetic" not in response.text
    assert "private-upstream-detail" not in caplog.text
    assert "tx-synthetic" not in caplog.text
    assert "private-signed-url" not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("outcome,other", [("applied", "not_applied"), ("not_applied", "applied")])
async def test_payee_reconciliation_unblocks_without_retrying_original(setup, monkeypatch, outcome, other):
    client, tx, _ = setup
    monkeypatch.setattr(main, "DEMO_MODE", False)
    provider = AsyncMock()
    provider.get_transaction_details.return_value = {"getTransaction": tx}
    provider.update_transaction.return_value = {"updateTransaction": {"errors": [], "transaction": {}}}
    monkeypatch.setattr(main, "get_client", AsyncMock(return_value=provider))
    monkeypatch.setattr(main, "list_transaction_attachments", AsyncMock(
        return_value=TransactionAttachmentSnapshot("tx-synthetic", ())))
    snap = await snapshot(client)
    data = request(snap, {"type": "payee", "confirmed": True, "merchantName": "New"})
    url = "/check-writebacks/operations/payee-uncertain"
    first = await client.post(url, json=data)
    assert first.json()["status"] == "unknown"
    assert (await client.post(url, json=data)).json() == first.json()
    assert provider.update_transaction.await_count == 1
    assert provider.get_transaction_details.await_args.kwargs == {"redirect_posted": False}
    blocked = await client.post("/check-writebacks/operations/payee-new", json=data)
    assert blocked.status_code == 409 and blocked.json()["error"]["code"] == "payee_unresolved"
    assert provider.update_transaction.await_count == 1
    reconcile = {"contractVersion": "1.0", "confirmed": True, "outcome": "attached"}
    for wrong_outcome in ("attached", "not_attached"):
        reconcile["outcome"] = wrong_outcome
        rejected = await client.post(url + "/reconcile", json=reconcile)
        assert rejected.status_code == 409 and rejected.json()["error"]["code"] == "reconciliation_conflict"
    assert (await client.get(url)).json()["reconciliationOutcome"] is None
    reconcile["outcome"] = outcome
    reconcile["confirmed"] = False
    assert (await client.post(url + "/reconcile", json=reconcile)).status_code == 422
    reconcile["confirmed"] = True
    resolved = await client.post(url + "/reconcile", json=reconcile)
    assert resolved.status_code == 200
    assert resolved.json()["status"] == "unknown"
    assert resolved.json()["reconciliationOutcome"] == outcome
    assert resolved.json()["reconciliationBasis"] == "operator_asserted"
    assert (await client.get(url)).json() == resolved.json()
    assert (await client.post(url + "/reconcile", json=reconcile)).json() == resolved.json()
    assert (await client.post(url, json=data)).json() == resolved.json()
    assert (await client.post(url + "/replay", json=data)).json() == resolved.json()
    assert provider.update_transaction.await_count == 1
    reconcile["outcome"] = other
    conflict = await client.post(url + "/reconcile", json=reconcile)
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "reconciliation_conflict"
    assert (await client.get(url)).json() == resolved.json()
    next_result = await client.post("/check-writebacks/operations/payee-new", json=data)
    assert next_result.status_code == 200 and next_result.json()["status"] == "unknown"
    assert provider.update_transaction.await_count == 2


@pytest.mark.anyio
async def test_interruption_after_claim_cannot_be_retried(setup, monkeypatch):
    client, tx, _ = setup
    monkeypatch.setattr(main, "DEMO_MODE", False)
    provider = AsyncMock()
    provider.get_transaction_details.return_value = {"getTransaction": tx}
    monkeypatch.setattr(main, "get_client", AsyncMock(return_value=provider))
    monkeypatch.setattr(main, "list_transaction_attachments", AsyncMock(
        return_value=TransactionAttachmentSnapshot("tx-synthetic", ())))

    class Interrupted(BaseException):
        pass

    upload = AsyncMock(side_effect=Interrupted())
    monkeypatch.setattr(main, "upload_transaction_attachment", upload)
    snap = await snapshot(client)
    data = request(snap, attachment())
    with pytest.raises(Interrupted):
        await main.create_check_operation(
            CheckWritebackRequest.model_validate(data),
            "interrupted",
        )
    response = await client.get("/check-writebacks/operations/interrupted")
    assert response.json()["status"] == "unknown"
    response = await client.post("/check-writebacks/operations/interrupted", json=data)
    assert response.json()["status"] == "unknown"
    response = await client.post("/check-writebacks/operations/another", json=data)
    assert response.status_code == 409 and response.json()["error"]["code"] == "attachment_unresolved"
    assert upload.await_count == 1


@pytest.mark.anyio
async def test_confirmed_attached_assertion_cannot_be_reversed(setup, monkeypatch):
    client, tx, _ = setup
    monkeypatch.setattr(main, "DEMO_MODE", False)
    provider = AsyncMock()
    provider.get_transaction_details.return_value = {"getTransaction": tx}
    monkeypatch.setattr(main, "get_client", AsyncMock(return_value=provider))
    monkeypatch.setattr(main, "list_transaction_attachments", AsyncMock(
        return_value=TransactionAttachmentSnapshot("tx-synthetic", ())))
    monkeypatch.setattr(main, "upload_transaction_attachment", AsyncMock(side_effect=RuntimeError()))
    snap = await snapshot(client)
    payload = request(snap, attachment())
    url = "/check-writebacks/operations/uncertain-attached"
    assert (await client.post(url, json=payload)).json()["status"] == "unknown"
    reconcile = {"contractVersion": "1.0", "confirmed": True, "outcome": "attached"}
    result = await client.post(url + "/reconcile", json=reconcile)
    assert result.json()["reconciliationOutcome"] == "attached"
    assert (await client.post(url + "/reconcile", json=reconcile)).json() == result.json()
    reconcile["outcome"] = "not_attached"
    assert (await client.post(url + "/reconcile", json=reconcile)).status_code == 409
    assert (await client.post("/check-writebacks/operations/new", json=payload)).json()["error"]["code"] == "attachment_unresolved"
