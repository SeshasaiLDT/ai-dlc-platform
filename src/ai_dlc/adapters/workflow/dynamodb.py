"""Shared durable execution state on DynamoDB (AIDLC-62).

One small header item plus one item per step. The AIDLC-57 transition rules are applied to
a consistent read and committed with a condition on the header revision, so a write wins
only if the state it validated against is still current. Transactions never span a remote
call. Step payloads above the inline limit are offloaded to an immutable payload store.
"""

import json
from collections import OrderedDict

from ai_dlc.adapters.audit.dynamodb import audit_operations
from ai_dlc.adapters.dynamodb import keys
from ai_dlc.adapters.dynamodb.schema import GSI1
from ai_dlc.adapters.dynamodb.table import (
    ConditionFailed,
    InvalidCursor,
    OperationalTable,
    StoreUnavailable,
    TransactionRejected,
)
from ai_dlc.adapters.s3.objects import ObjectStoreError, sha256_hex
from ai_dlc.application.planning import PlanError
from ai_dlc.application.workflow.recovery_models import DurableStep, ExecutionRecord
from ai_dlc.application.workflow.recovery_ports import ExecutionPayloadStore
from ai_dlc.application.workflow.recovery_rules import (
    TERMINAL_STATES,
    cancel_change,
    claim_change,
    save_change,
)

_TRANSACTION_ITEMS = 100  # DynamoDB's limit for one transaction
INLINE_PAYLOAD_BYTES = 32 * 1024
MAX_PAYLOAD_BYTES = 16 * 1024 * 1024
_FAILURES = (StoreUnavailable, ObjectStoreError, ValueError, KeyError)


class DynamoDbExecutionRepository:
    def __init__(
        self,
        client,
        table_name: str,
        payloads: ExecutionPayloadStore,
        *,
        inline_payload_bytes: int = INLINE_PAYLOAD_BYTES,
        max_payload_bytes: int = MAX_PAYLOAD_BYTES,
        audit=None,
    ):
        # `audit(before, after, limit=)` returns the audit events for one committed change;
        # they are written in the same transaction as that change (AIDLC-66).
        self._audit = audit
        if not 0 < inline_payload_bytes <= 256 * 1024 or max_payload_bytes < inline_payload_bytes:
            raise ValueError("payload limits must fit a DynamoDB item")
        self._table = OperationalTable(client, table_name)
        self._payloads = payloads
        self._inline, self._max = inline_payload_bytes, max_payload_bytes
        # Offloaded payloads are immutable and content addressed, so caching them is safe.
        self._cache: OrderedDict[str, bytes] = OrderedDict()

    # -- item encoding --------------------------------------------------------------------

    def _header(self, record: ExecutionRecord) -> dict:
        pk = keys.execution_pk(record.initiative_id, record.execution_id)
        resumable = record.state not in TERMINAL_STATES
        return {
            "pk": pk,
            "sk": keys.META,
            "entity": "execution",
            "initiative_id": record.initiative_id,
            "revision": record.revision,
            "claim_token": record.claim_token,
            "state": record.state,
            "step_count": len(record.steps),
            "doc": record.model_dump_json(exclude={"steps"}),
            # Sparse: terminal executions leave the worker index.
            "gsi1pk": keys.execution_state_gsi1pk(record.initiative_id, record.state)
            if resumable
            else None,
            "gsi1sk": f"{keys.timestamp(record.updated_at)}#{record.execution_id}"
            if resumable
            else None,
        }

    def _step(self, record: ExecutionRecord, index: int) -> dict:
        step = record.steps[index]
        data = step.model_dump(mode="json")
        reference = None
        result = data.get("result")
        if result and (result.get("output") is not None or result.get("evidence_metadata")):
            payload = json.dumps(
                {"output": result["output"], "evidence_metadata": result["evidence_metadata"]},
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode()
            if len(payload) > self._max:
                raise ValueError("step payload exceeds the operational payload limit")
            if len(payload) > self._inline:
                digest = sha256_hex(payload)
                key = f"{record.initiative_id}/{record.execution_id}/{index:03d}/{digest}"
                # Written before the conditional item write; an orphan is unreferenced.
                self._payloads.put(key, payload)
                self._remember(key, payload)
                result["output"], result["evidence_metadata"] = None, None
                reference = {"key": key, "sha256": digest, "size": len(payload)}
        return {
            "pk": keys.execution_pk(record.initiative_id, record.execution_id),
            "sk": keys.step_sk(index),
            "entity": "execution_step",
            "initiative_id": record.initiative_id,
            "doc": json.dumps({"step": data, "payload": reference}, separators=(",", ":")),
        }

    def _remember(self, key: str, payload: bytes) -> None:
        self._cache[key] = payload
        self._cache.move_to_end(key)
        while len(self._cache) > 64 or sum(map(len, self._cache.values())) > 2 * self._max:
            self._cache.popitem(last=False)

    def _decode_step(self, item: dict, initiative_id: str, execution_id: str) -> DurableStep:
        stored = json.loads(item["doc"])
        data, reference = stored["step"], stored["payload"]
        if reference is not None:
            key = reference["key"]
            # The reference must stay inside this execution's own payload namespace.
            if not key.startswith(f"{initiative_id}/{execution_id}/"):
                raise ValueError("payload reference escapes its execution")
            payload = self._cache.get(key)
            if payload is None:
                payload = self._payloads.get(key)
            if len(payload) != reference["size"] or sha256_hex(payload) != reference["sha256"]:
                raise ValueError("payload digest mismatch")
            self._remember(key, payload)
            data["result"].update(json.loads(payload))
        return DurableStep.model_validate(data)

    def _audited(self, before, after, room: int) -> list[dict]:
        if self._audit is None:
            return []
        return audit_operations(self._table, self._audit(before, after, limit=room))

    def _load(self, initiative_id: str, execution_id: str) -> ExecutionRecord:
        pk = keys.execution_pk(initiative_id, execution_id)
        items = {item["sk"]: item for item in self._table.query_all(pk)}
        header = items.get(keys.META)
        if header is None:
            # An execution of another initiative is simply absent from this partition.
            raise PlanError("execution_not_found")
        steps = [
            self._decode_step(items[keys.step_sk(index)], initiative_id, execution_id)
            for index in range(header["step_count"])
        ]
        record = ExecutionRecord.model_validate({**json.loads(header["doc"]), "steps": steps})
        if (record.initiative_id, record.execution_id, record.revision) != (
            initiative_id,
            execution_id,
            header["revision"],
        ):
            raise ValueError("execution header does not match its key")
        return record

    @staticmethod
    def _required(initiative_id: str | None) -> str:
        if initiative_id is None:
            raise TypeError("initiative_id is required by initiative-keyed execution storage")
        return initiative_id

    # -- ExecutionRepository --------------------------------------------------------------

    def create(self, record):
        try:
            record = ExecutionRecord.model_validate_json(record.model_dump_json())
            marker_pk = keys.execution_request_pk(
                record.initiative_id, record.provider, record.principal_id
            )
            marker_sk = keys.part(record.idempotency_key)
            operations = [
                self._table.put_op(self._header(record), ("not_exists", "pk")),
                self._table.put_op(
                    {
                        "pk": marker_pk,
                        "sk": marker_sk,
                        "entity": "execution_request",
                        "initiative_id": record.initiative_id,
                        "execution_id": record.execution_id,
                    },
                    ("not_exists", "pk"),
                ),
                *(
                    self._table.put_op(self._step(record, index), ("not_exists", "pk"))
                    for index in range(len(record.steps))
                ),
            ]
            operations += self._audited(None, record, _TRANSACTION_ITEMS - len(operations))
            try:
                self._table.transact(operations)
                return record
            except TransactionRejected:
                marker = self._table.get(marker_pk, marker_sk)
                if marker is None:
                    raise PlanError("execution_conflict") from None
                original = self._load(record.initiative_id, marker["execution_id"])
                if original.plan_id != record.plan_id:
                    raise PlanError("execution_conflict") from None
                return original
        except PlanError:
            raise
        except _FAILURES:
            raise PlanError("execution_storage_failed") from None

    def get(self, execution_id, *, initiative_id=None):
        try:
            return self._load(self._required(initiative_id), execution_id)
        except PlanError:
            raise
        except _FAILURES:
            raise PlanError("execution_storage_failed") from None

    def _header_only(self, initiative_id, execution_id, change, *, retries):
        """Read, apply a rule, and commit the header only if the revision is unchanged."""
        try:
            for _ in range(retries):
                old = self._load(initiative_id, execution_id)
                new = change(old)
                if new is old:
                    return old
                new = ExecutionRecord.model_validate_json(new.model_dump_json())
                conditions = (("exists", "pk"), ("eq", "revision", old.revision))
                audit = self._audited(old, new, _TRANSACTION_ITEMS - 1)
                try:
                    if audit:
                        self._table.transact(
                            [self._table.put_op(self._header(new), *conditions), *audit]
                        )
                    else:
                        self._table.put(self._header(new), *conditions)
                    return new
                except ConditionFailed:
                    continue  # another writer moved the revision; re-read and re-decide
                except TransactionRejected as error:
                    if error.failed and error.failed[0]:
                        continue
                    raise PlanError("execution_storage_failed") from None
            raise PlanError("execution_conflict")
        except PlanError:
            raise
        except _FAILURES:
            raise PlanError("execution_storage_failed") from None

    def claim(self, execution_id, token, now, seconds, *, initiative_id=None):
        return self._header_only(
            self._required(initiative_id),
            execution_id,
            lambda old: claim_change(old, token, now, seconds),
            retries=3,
        )

    def cancel(self, execution_id, now, *, initiative_id=None):
        # Cancellation intent must not be lost to a concurrent heartbeat: retry harder.
        return self._header_only(
            self._required(initiative_id),
            execution_id,
            lambda old: cancel_change(old, now),
            retries=8,
        )

    def save(self, record, token, now):
        try:
            old = self._load(record.initiative_id, record.execution_id)
            new = ExecutionRecord.model_validate_json(
                save_change(old, record, token, now).model_dump_json()
            )
            operations = [
                self._table.put_op(
                    self._header(new),
                    ("exists", "pk"),
                    ("eq", "revision", old.revision),
                    ("eq", "claim_token", token),
                ),
                *(
                    self._table.put_op(self._step(new, index), ("exists", "pk"))
                    for index, (before, after) in enumerate(zip(old.steps, new.steps, strict=True))
                    if before != after
                ),
            ]
            operations += self._audited(old, new, _TRANSACTION_ITEMS - len(operations))
            try:
                self._table.transact(operations)
            except TransactionRejected:
                raise PlanError("execution_conflict") from None
            return new
        except PlanError:
            raise
        except _FAILURES:
            raise PlanError("execution_storage_failed") from None

    # -- worker discovery -----------------------------------------------------------------

    def list_by_state(self, initiative_id, state, *, limit=25, cursor=None):
        """Oldest-first execution IDs in one non-terminal state, for a resume scheduler.

        Reads an eventually consistent index: a listed execution must still be claimed, and
        the claim decides.
        """
        try:
            items, token = self._table.query(
                keys.execution_state_gsi1pk(initiative_id, state),
                index=GSI1,
                limit=limit,
                cursor=cursor,
            )
        except InvalidCursor:
            raise PlanError("invalid_cursor") from None
        except _FAILURES:
            raise PlanError("execution_storage_failed") from None
        return tuple(item["gsi1sk"].rsplit("#", 1)[-1] for item in items), token
