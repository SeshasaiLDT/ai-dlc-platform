"""Swap the Epic 7 SQLite repositories for the shared DynamoDB/S3 adapters in a test.

The AWS clients are local doubles; every repository built by the patched factories is a
fresh adapter instance over the same client, which is what "another process" looks like.
"""

from ai_dlc.adapters.dynamodb.local import LocalDynamoDbClient
from ai_dlc.adapters.dynamodb.schema import table_definition
from ai_dlc.adapters.planning.dynamodb import DynamoDbPlanRepository
from ai_dlc.adapters.s3.local import LocalS3Client
from ai_dlc.adapters.s3.objects import S3ExecutionPayloadStore
from ai_dlc.adapters.workflow.dynamodb import DynamoDbExecutionRepository

TABLE, BUCKET = "aidlc-operational-test", "aidlc-payloads-test"


class Bound:
    """Lets Epic 7 tests keep calling ``repository.get(id)`` without naming the initiative.

    It only fills in a missing ``initiative_id``; it never overrides one the service passed,
    and it records whether the service did pass it.
    """

    def __init__(self, repository, initiative_id, passed):
        self.__dict__.update(_repository=repository, _initiative=initiative_id, _passed=passed)

    def __getattr__(self, name):
        return getattr(self._repository, name)

    def __setattr__(self, name, value):
        setattr(self._repository, name, value)

    def __delattr__(self, name):
        # monkeypatch teardown removes an attribute it added (pytest >= 9.2); the patch
        # was forwarded to the repository, so its removal is forwarded too.
        # A test may patch the same name twice, so the override can already be gone.
        vars(self._repository).pop(name, None)

    def _call(self, name, args, kwargs):
        self._passed.append((name, "initiative_id" in kwargs))
        kwargs.setdefault("initiative_id", self._initiative)
        return getattr(self._repository, name)(*args, **kwargs)

    def get(self, *args, **kwargs):
        return self._call("get", args, kwargs)

    def claim(self, *args, **kwargs):
        return self._call("claim", args, kwargs)

    def cancel(self, *args, **kwargs):
        return self._call("cancel", args, kwargs)


class DynamoBackend:
    def __init__(self, initiative_id, *, inline_payload_bytes=32 * 1024):
        self.dynamodb = LocalDynamoDbClient(table_definition(TABLE))
        self.s3 = LocalS3Client(BUCKET)
        self.initiative_id = initiative_id
        self.inline_payload_bytes = inline_payload_bytes
        self.passed: list[tuple[str, bool]] = []

    def raw_executions(self):
        return DynamoDbExecutionRepository(
            self.dynamodb,
            TABLE,
            S3ExecutionPayloadStore(self.s3, BUCKET),
            inline_payload_bytes=self.inline_payload_bytes,
        )

    def raw_plans(self):
        return DynamoDbPlanRepository(self.dynamodb, TABLE)

    def executions(self, _path=None):
        return Bound(self.raw_executions(), self.initiative_id, self.passed)

    def plans(self, _path=None):
        return Bound(self.raw_plans(), self.initiative_id, self.passed)
