"""Connection secrets: aliases in, opaque credentials out (AIDLC-85)."""

from .errors import (
    SecretAccessDeniedError,
    SecretError,
    SecretMalformedError,
    SecretNotFoundError,
    SecretUnavailableError,
)
from .models import ConnectionSecret, SecretRef, StoredSecret
from .ports import SecretStore
from .service import ConnectionSecrets, CredentialRejected

__all__ = [
    "ConnectionSecret",
    "ConnectionSecrets",
    "CredentialRejected",
    "SecretAccessDeniedError",
    "SecretError",
    "SecretMalformedError",
    "SecretNotFoundError",
    "SecretRef",
    "SecretStore",
    "SecretUnavailableError",
    "StoredSecret",
]
