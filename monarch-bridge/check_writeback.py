"""Private durable journal for confirmed check writebacks."""

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from bridge_runtime import _restrict_permissions, ensure_external_session_path


class Journal:
    def __init__(self, session_path: Path):
        ensure_external_session_path(session_path)
        directory = session_path.parent
        directory.mkdir(parents=True, exist_ok=True)
        _restrict_permissions(directory, directory=True)
        self.path = directory / "check-writebacks.sqlite3"
        if self.path.is_symlink():
            raise RuntimeError("Invalid journal")
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        _restrict_permissions(self.path)
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value BLOB NOT NULL)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS operations ("
                "operation_key TEXT PRIMARY KEY, transaction_key TEXT NOT NULL, "
                "fingerprint TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL, "
                "reconciliation TEXT)"
            )
            db.execute(
                "INSERT OR IGNORE INTO meta VALUES ('secret', ?)",
                (secrets.token_bytes(32),),
            )
        with self.connect() as db:
            self.secret = db.execute("SELECT value FROM meta WHERE key='secret'").fetchone()[0]

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        try:
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db
        finally:
            db.close()

    def digest(self, namespace: str, value: object) -> str:
        encoded = json.dumps(
            [namespace, value], sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode()
        return hmac.new(self.secret, encoded, hashlib.sha256).hexdigest()

    def get(self, operation_key: str):
        with self.connect() as db:
            return db.execute(
                "SELECT fingerprint, kind, status, reconciliation FROM operations WHERE operation_key=?",
                (operation_key,),
            ).fetchone()

    def claim(self, operation_key: str, transaction_key: str, fingerprint: str, kind: str) -> str:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if kind == "attachment" and db.execute(
                "SELECT 1 FROM operations WHERE transaction_key=? AND kind='attachment' "
                "AND status='unknown' AND (reconciliation IS NULL OR reconciliation='attached')",
                (transaction_key,),
            ).fetchone():
                return "attachment_unresolved"
            if kind == "payee" and db.execute(
                "SELECT 1 FROM operations WHERE transaction_key=? AND kind='payee' AND status='unknown' "
                "AND (reconciliation IS NULL OR reconciliation NOT IN ('applied', 'not_applied'))",
                (transaction_key,),
            ).fetchone():
                return "payee_unresolved"
            db.execute(
                "INSERT INTO operations VALUES (?, ?, ?, ?, 'unknown', NULL)",
                (operation_key, transaction_key, fingerprint, kind),
            )
        return "claimed"

    def finish(self, operation_key: str, status: str):
        with self.connect() as db:
            db.execute("UPDATE operations SET status=? WHERE operation_key=?", (status, operation_key))

    def reconcile(self, operation_key: str, outcome: str) -> bool:
        with self.connect() as db:
            cursor = db.execute(
                "UPDATE operations SET reconciliation=? WHERE operation_key=? "
                "AND status='unknown' AND reconciliation IS NULL "
                "AND ((kind='attachment' AND ? IN ('attached', 'not_attached')) "
                "OR (kind='payee' AND ? IN ('applied', 'not_applied')))",
                (outcome, operation_key, outcome, outcome),
            )
            return cursor.rowcount == 1
