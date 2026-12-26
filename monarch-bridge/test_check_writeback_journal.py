"""Durable journal behavior across independently created processes."""

import subprocess
import sys
from pathlib import Path

import pytest

from bridge_runtime import SessionInUseError, _SessionLease
from check_writeback import Journal


def test_journal_persists_claim_and_key_across_processes(tmp_path):
    session = tmp_path / "session.json"
    journal = Journal(session)
    operation = journal.digest("operation", "invented-operation")
    transaction = journal.digest("transaction", "invented-transaction")
    fingerprint = journal.digest("request", {"example": "invented"})
    assert journal.claim(operation, transaction, fingerprint, "attachment") == "claimed"

    script = (
        "import sys; from pathlib import Path; from check_writeback import Journal; "
        "j=Journal(Path(sys.argv[1])); "
        "key=j.digest('operation','invented-operation'); "
        "assert key == sys.argv[2]; assert j.get(key)[2] == 'unknown'; "
        "assert j.claim(j.digest('operation','another'), "
        "j.digest('transaction','invented-transaction'), "
        "j.digest('request',{'example':'second'}), 'attachment') == 'attachment_unresolved'"
    )
    subprocess.run(
        [sys.executable, "-c", script, str(session), operation],
        check=True, capture_output=True, text=True, cwd=Path(__file__).parent,
    )
    reopened = Journal(session)
    assert reopened.digest("operation", "invented-operation") == operation
    assert reopened.get(operation)[2] == "unknown"


def test_writeback_lease_excludes_other_processes(tmp_path):
    lease_path = tmp_path / "check-writeback.lease"
    script = (
        "import sys; from pathlib import Path; from bridge_runtime import _SessionLease; "
        "lease=_SessionLease(Path(sys.argv[1])); lease.acquire(); "
        "print('ready', flush=True); sys.stdin.read(1); lease.release()"
    )
    with subprocess.Popen(
        [sys.executable, "-c", script, str(lease_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        cwd=Path(__file__).parent,
    ) as child:
        try:
            assert child.stdout.readline().strip() == "ready"
            with pytest.raises(SessionInUseError):
                _SessionLease(lease_path).acquire()
        finally:
            child.communicate(input="x", timeout=10)
        assert child.returncode == 0
    lease = _SessionLease(lease_path)
    lease.acquire()
    lease.release()
