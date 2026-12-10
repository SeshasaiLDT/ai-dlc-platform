"""A local double for tests and local runs. It is never composed into a deployment."""

import json

from ai_dlc.application.secrets import (
    SecretAccessDeniedError,
    SecretNotFoundError,
    SecretUnavailableError,
    StoredSecret,
)


class InMemorySecretStore:
    def __init__(self, secrets: dict[str, dict] | None = None) -> None:
        self._versions: dict[str, list[str]] = {}
        self.denied: set[str] = set()
        self.unavailable = False
        self.reads: list[str] = []
        for name, document in (secrets or {}).items():
            self.rotate(name, document)

    def rotate(self, name: str, document: dict) -> str:
        versions = self._versions.setdefault(name, [])
        versions.append(json.dumps(document))
        return f"v{len(versions)}"

    def get(self, name: str) -> StoredSecret:
        self.reads.append(name)
        if self.unavailable:
            raise SecretUnavailableError
        if name in self.denied:
            raise SecretAccessDeniedError
        versions = self._versions.get(name)
        if not versions:
            raise SecretNotFoundError
        return StoredSecret(versions[-1], f"v{len(versions)}")
