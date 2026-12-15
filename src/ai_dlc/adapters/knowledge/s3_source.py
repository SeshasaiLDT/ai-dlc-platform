"""Read one exact object version from the intake bucket (injected ``s3`` client).

The version named by the event is the one that is read. "Latest" is never read: a later upload
has its own event, and reading it here would attribute its content to the wrong revision.
"""

from __future__ import annotations

from ai_dlc.application.knowledge.ingestion import IngestionFailed, IngestionRejected

_GONE = frozenset({"NoSuchKey", "NoSuchVersion", "404", "NotFound", "MethodNotAllowed"})
_DENIED = frozenset({"AccessDenied", "403", "KMS.AccessDeniedException"})


def _code(error: Exception) -> str:
    response = getattr(error, "response", None)
    if isinstance(response, dict):
        code = response.get("Error", {}).get("Code")
        if isinstance(code, str):
            return code
    return ""


class S3ObjectReader:
    def __init__(self, client) -> None:
        self._client = client

    def read(self, bucket: str, key: str, version_id: str, *, max_bytes: int) -> bytes:
        try:
            response = self._client.get_object(Bucket=bucket, Key=key, VersionId=version_id)
        except Exception as error:  # noqa: BLE001 - SDK messages can name the role and key
            code = _code(error)
            if code in _GONE:
                # The version was deleted (or is a delete marker) before it was read.
                raise IngestionRejected("object_version_not_found") from None
            raise IngestionFailed(
                "object_read_denied" if code in _DENIED else "object_read_failed"
            ) from None
        if response.get("VersionId") != version_id:
            raise IngestionFailed("object_version_mismatch")
        length = response.get("ContentLength")
        if isinstance(length, int) and length > max_bytes:
            raise IngestionRejected("object_too_large")
        try:
            # One byte past the limit is enough to know the object is too large.
            body = response["Body"].read(max_bytes + 1)
        except Exception:  # noqa: BLE001
            raise IngestionFailed("object_read_failed") from None
        if len(body) > max_bytes:
            raise IngestionRejected("object_too_large")
        return body
