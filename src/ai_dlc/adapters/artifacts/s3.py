"""S3 artifact bodies (AIDLC-63).

A Resource Binding names a *bucket alias* and a prefix. The alias-to-bucket map is
deployment configuration held by this adapter; no request, record or agent supplies a
bucket name. Credentials belong to the injected client.
"""

from collections.abc import Mapping

from ai_dlc.adapters.s3.objects import (
    ObjectExists,
    ObjectStoreError,
    S3ObjectStore,
    sha256_hex,
)
from ai_dlc.application.artifacts.ports import ArtifactError
from ai_dlc.application.resource_bindings.models import ArtifactStoreBinding


class S3ArtifactBodyStore:
    def __init__(self, client, buckets: Mapping[str, str]):
        if any(
            not isinstance(name, str) or not isinstance(bucket, str) or not name or not bucket
            for name, bucket in buckets.items()
        ):
            raise ValueError("bucket aliases and names must be nonblank")
        self._client, self._buckets = client, dict(buckets)

    def _objects(self, binding: ArtifactStoreBinding) -> S3ObjectStore:
        if not isinstance(binding, ArtifactStoreBinding):
            raise ArtifactError("artifact_store_unavailable")
        bucket = self._buckets.get(binding.bucket_alias)
        if bucket is None:
            # A binding exists but this deployment has no bucket for its alias.
            raise ArtifactError("artifact_store_unavailable")
        return S3ObjectStore(self._client, bucket, binding.prefix)

    def write(self, binding, key, body, *, media_type):
        objects = self._objects(binding)
        try:
            try:
                objects.create(key, body, content_type=media_type)
            except ObjectExists:
                # Never overwritten. A repeat is accepted only if the stored bytes are
                # exactly the bytes being written.
                objects.read(key, sha256=sha256_hex(body))
        except ObjectStoreError:
            raise ArtifactError("artifact_storage_failed") from None

    def describe(self, binding, key):
        try:
            return self._objects(binding).describe(key)
        except ObjectStoreError:
            raise ArtifactError("artifact_storage_failed") from None

    def read(self, binding, key, *, sha256):
        try:
            return self._objects(binding).read(key, sha256=sha256)
        except ObjectStoreError:
            # Missing, unreadable or altered bytes are all the same answer: not served.
            raise ArtifactError("artifact_body_unavailable") from None

    def delete(self, binding, key):
        try:
            self._objects(binding).delete(key)
        except ObjectStoreError:
            raise ArtifactError("artifact_storage_failed") from None
