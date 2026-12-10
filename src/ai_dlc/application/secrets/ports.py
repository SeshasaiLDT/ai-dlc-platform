from typing import Protocol

from .models import StoredSecret


class SecretStore(Protocol):
    def get(self, name: str) -> StoredSecret:
        """The current version, or raise a ``SecretError`` subclass. Never log the result."""
