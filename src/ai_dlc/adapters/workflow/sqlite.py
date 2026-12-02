"""Transactional execution admission and fenced, bounded worker leases."""

import sqlite3
from contextlib import closing

from ai_dlc.application.planning import PlanError
from ai_dlc.application.workflow.recovery_models import ExecutionRecord
from ai_dlc.application.workflow.recovery_rules import cancel_change, claim_change, save_change


class SQLiteExecutionRepository:
    def __init__(self, path):
        if not str(path).strip() or str(path) == ":memory:":
            raise ValueError("durable path required")
        self.path = str(path)
        with closing(self._connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS workflow_executions (
                id TEXT PRIMARY KEY, initiative TEXT NOT NULL, principal TEXT NOT NULL,
                provider TEXT NOT NULL, submission TEXT NOT NULL, payload TEXT NOT NULL,
                UNIQUE(initiative, principal, provider, submission))""")

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def create(self, record):
        record = ExecutionRecord.model_validate_json(record.model_dump_json())
        try:
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT payload FROM workflow_executions WHERE initiative=? "
                    "AND principal=? AND provider=? AND submission=?",
                    (
                        record.initiative_id,
                        record.principal_id,
                        record.provider,
                        record.idempotency_key,
                    ),
                ).fetchone()
                if row:
                    original = ExecutionRecord.model_validate_json(row[0])
                    if original.plan_id != record.plan_id:
                        raise PlanError("execution_conflict")
                    return original
                db.execute(
                    "INSERT INTO workflow_executions VALUES (?,?,?,?,?,?)",
                    (
                        record.execution_id,
                        record.initiative_id,
                        record.principal_id,
                        record.provider,
                        record.idempotency_key,
                        record.model_dump_json(),
                    ),
                )
            return record
        except (sqlite3.Error, ValueError):
            raise PlanError("execution_storage_failed") from None

    def get(self, execution_id, *, initiative_id=None):
        """Keyed by execution ID alone; RecoveryService enforces the initiative match."""
        try:
            with closing(self._connect()) as db:
                row = db.execute(
                    "SELECT payload FROM workflow_executions WHERE id=?", (execution_id,)
                ).fetchone()
            if not row:
                raise PlanError("execution_not_found")
            return ExecutionRecord.model_validate_json(row[0])
        except (sqlite3.Error, ValueError):
            raise PlanError("execution_storage_failed") from None

    def _change(self, execution_id, change):
        try:
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT payload FROM workflow_executions WHERE id=?", (execution_id,)
                ).fetchone()
                if not row:
                    raise PlanError("execution_not_found")
                old = ExecutionRecord.model_validate_json(row[0])
                new = change(old)
                new = ExecutionRecord.model_validate_json(new.model_dump_json())
                db.execute(
                    "UPDATE workflow_executions SET payload=? WHERE id=?",
                    (new.model_dump_json(), execution_id),
                )
            return new
        except (sqlite3.Error, ValueError):
            raise PlanError("execution_storage_failed") from None

    def claim(self, execution_id, token, now, seconds, *, initiative_id=None):
        return self._change(execution_id, lambda old: claim_change(old, token, now, seconds))

    def save(self, record, token, now):
        return self._change(record.execution_id, lambda old: save_change(old, record, token, now))

    def cancel(self, execution_id, now, *, initiative_id=None):
        return self._change(execution_id, lambda old: cancel_change(old, now))
