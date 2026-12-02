"""In-process S3 double for tests and local development. Not durable, not AWS.

Modelled: put/get/head/delete, `IfNoneMatch="*"` create-only writes, SHA-256 checksums and
user metadata. Not modelled: versioning, object lock, lifecycle, encryption, IAM.
"""

import base64
import hashlib
from copy import deepcopy
from io import BytesIO
from threading import RLock


class LocalS3Error(Exception):
    """Shaped like botocore.exceptions.ClientError: adapters read only `response`."""

    def __init__(self, code: str, status: int):
        self.response = {
            "Error": {"Code": code, "Message": code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }
        super().__init__(code)


class LocalS3Client:
    def __init__(self, *buckets: str):
        self._buckets: dict[str, dict[str, dict]] = {name: {} for name in buckets}
        self._lock = RLock()
        self._failures: list[tuple[str, str]] = []
        self.calls: list[tuple[str, dict]] = []

    def fail(self, operation: str, code: str = "InternalError", times: int = 1) -> None:
        self._failures.extend([(operation, code)] * times)

    def _enter(self, operation: str, kwargs: dict) -> dict:
        self.calls.append((operation, {k: v for k, v in kwargs.items() if k != "Body"}))
        for index, (name, code) in enumerate(self._failures):
            if name == operation:
                del self._failures[index]
                raise LocalS3Error(code, 500)
        bucket = self._buckets.get(kwargs.get("Bucket"))
        if bucket is None:
            raise LocalS3Error("NoSuchBucket", 404)
        return bucket

    def put_object(self, **kwargs):
        with self._lock:
            bucket = self._enter("put_object", kwargs)
            key, body = kwargs["Key"], bytes(kwargs["Body"])
            if kwargs.get("IfNoneMatch") == "*" and key in bucket:
                raise LocalS3Error("PreconditionFailed", 412)
            digest = base64.b64encode(hashlib.sha256(body).digest()).decode()
            if kwargs.get("ChecksumSHA256") not in (None, digest):
                raise LocalS3Error("BadDigest", 400)
            bucket[key] = {
                "Body": body,
                "ChecksumSHA256": digest,
                "ContentType": kwargs.get("ContentType", "binary/octet-stream"),
                "Metadata": dict(kwargs.get("Metadata") or {}),
            }
            return {"ChecksumSHA256": digest}

    def _object(self, operation: str, kwargs: dict) -> dict:
        bucket = self._enter(operation, kwargs)
        stored = bucket.get(kwargs["Key"])
        if stored is None:
            raise LocalS3Error("NoSuchKey" if operation == "get_object" else "404", 404)
        return stored

    def head_object(self, **kwargs):
        with self._lock:
            stored = self._object("head_object", kwargs)
            return {
                "ContentLength": len(stored["Body"]),
                "ChecksumSHA256": stored["ChecksumSHA256"],
                "ContentType": stored["ContentType"],
                "Metadata": deepcopy(stored["Metadata"]),
            }

    def get_object(self, **kwargs):
        with self._lock:
            stored = self._object("get_object", kwargs)
            return {
                "Body": BytesIO(stored["Body"]),
                "ContentLength": len(stored["Body"]),
                "ChecksumSHA256": stored["ChecksumSHA256"],
                "ContentType": stored["ContentType"],
                "Metadata": deepcopy(stored["Metadata"]),
            }

    def delete_object(self, **kwargs):
        with self._lock:
            self._enter("delete_object", kwargs).pop(kwargs["Key"], None)
            return {}

    def keys(self, bucket: str) -> tuple[str, ...]:
        """Test inspection only."""
        with self._lock:
            return tuple(sorted(self._buckets[bucket]))

    def corrupt(self, bucket: str, key: str, body: bytes) -> None:
        """Test hook: replace stored bytes without updating the checksum."""
        with self._lock:
            self._buckets[bucket][key]["Body"] = body
