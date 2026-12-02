"""Create-only immutable objects in one bucket/prefix, verified by SHA-256."""

import base64
import hashlib
from typing import Protocol


class S3Client(Protocol):
    """The boto3 S3 client subset used here; this package has no SDK dependency."""

    def put_object(self, **kwargs: object) -> dict: ...

    def get_object(self, **kwargs: object) -> dict: ...

    def head_object(self, **kwargs: object) -> dict: ...

    def delete_object(self, **kwargs: object) -> dict: ...


class ObjectStoreError(Exception):
    """Storage failed or returned bytes that do not match the expected digest."""


class ObjectExists(ObjectStoreError):
    """A create-only write found an object already at the key."""


class ObjectMissing(ObjectStoreError):
    pass


def _error(error: Exception) -> tuple[str | None, int | None]:
    response = getattr(error, "response", None)
    if not isinstance(response, dict):
        return None, None
    return (
        (response.get("Error") or {}).get("Code"),
        (response.get("ResponseMetadata") or {}).get("HTTPStatusCode"),
    )


def sha256_hex(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


class S3ObjectStore:
    """Keys are relative; the bucket and prefix are deployment configuration, never caller input."""

    def __init__(self, client: S3Client, bucket: str, prefix: str = ""):
        if not isinstance(bucket, str) or not bucket.strip():
            raise ValueError("bucket required")
        prefix = prefix.strip("/")
        if any(part in ("", ".", "..") for part in prefix.split("/")) and prefix:
            raise ValueError("prefix must be a contained relative path")
        self._client, self._bucket, self._prefix = client, bucket, prefix

    def _key(self, key: str) -> str:
        if (
            not isinstance(key, str)
            or not key
            or key.startswith("/")
            or "\\" in key
            or any(part in ("", ".", "..") for part in key.split("/"))
        ):
            raise ObjectStoreError("invalid object key")
        return f"{self._prefix}/{key}" if self._prefix else key

    def create(
        self,
        key: str,
        body: bytes,
        *,
        content_type: str = "application/octet-stream",
        metadata: dict[str, str] | None = None,
    ) -> str:
        """Write once. Returns the hex SHA-256; raises ObjectExists if the key is taken."""
        digest = hashlib.sha256(body).digest()
        try:
            self._client.put_object(
                Bucket=self._bucket,
                Key=self._key(key),
                Body=body,
                IfNoneMatch="*",
                ChecksumSHA256=base64.b64encode(digest).decode(),
                ContentType=content_type,
                Metadata=dict(metadata or {}),
            )
        except ObjectStoreError:
            raise
        except Exception as error:
            code, status = _error(error)
            if code == "PreconditionFailed" or status == 412:
                raise ObjectExists("object already exists") from None
            raise ObjectStoreError("object write failed") from None
        return digest.hex()

    def describe(self, key: str) -> tuple[int, str] | None:
        """(size, hex SHA-256) of a stored object, or None when it does not exist."""
        try:
            head = self._client.head_object(
                Bucket=self._bucket, Key=self._key(key), ChecksumMode="ENABLED"
            )
        except ObjectStoreError:
            raise
        except Exception as error:
            code, status = _error(error)
            if status == 404 or code in {"404", "NoSuchKey", "NotFound"}:
                return None
            raise ObjectStoreError("object lookup failed") from None
        try:
            return int(head["ContentLength"]), base64.b64decode(head["ChecksumSHA256"]).hex()
        except Exception:
            raise ObjectStoreError("object has no SHA-256 checksum") from None

    def read(self, key: str, *, sha256: str) -> bytes:
        """Return the bytes only if they hash to ``sha256``."""
        try:
            body = self._client.get_object(Bucket=self._bucket, Key=self._key(key))["Body"].read()
        except ObjectStoreError:
            raise
        except Exception as error:
            code, status = _error(error)
            if status == 404 or code in {"NoSuchKey", "404", "NotFound"}:
                raise ObjectMissing("object not found") from None
            raise ObjectStoreError("object read failed") from None
        if sha256_hex(body) != sha256:
            raise ObjectStoreError("object digest mismatch")
        return body

    def delete(self, key: str) -> None:
        try:
            self._client.delete_object(Bucket=self._bucket, Key=self._key(key))
        except ObjectStoreError:
            raise
        except Exception:
            raise ObjectStoreError("object delete failed") from None


class S3ExecutionPayloadStore:
    """ExecutionPayloadStore on S3: content-addressed keys make re-writes harmless."""

    def __init__(self, client: S3Client, bucket: str, prefix: str = "execution-payloads"):
        self._objects = S3ObjectStore(client, bucket, prefix)

    def put(self, key: str, body: bytes) -> None:
        try:
            self._objects.create(key, body, content_type="application/json")
        except ObjectExists:
            pass  # same key means same digest in the key: the bytes are already stored

    def get(self, key: str) -> bytes:
        # The key ends with the digest the record also stores; the caller verifies it.
        return self._objects.read(key, sha256=key.rsplit("/", 1)[-1])
