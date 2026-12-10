"""AWS Secrets Manager behind the ``SecretStore`` port.

The client is injected (``boto3.client("secretsmanager")``); this module imports no SDK. It
reads ``AWSCURRENT`` only, so a rotation becomes visible on the next uncached read. IAM decides
which names this workload may read; a denial is reported as such and never retried.
"""

from ai_dlc.application.secrets import (
    SecretAccessDeniedError,
    SecretMalformedError,
    SecretNotFoundError,
    SecretUnavailableError,
    StoredSecret,
)

_DENIED = {"AccessDeniedException", "UnauthorizedOperation", "KMSAccessDeniedException"}
_MISSING = {"ResourceNotFoundException"}


def _code(error: Exception) -> str:
    response = getattr(error, "response", None)
    if isinstance(response, dict):
        code = response.get("Error", {}).get("Code")
        if isinstance(code, str):
            return code
    return ""


class SecretsManagerStore:
    def __init__(self, client) -> None:
        self._client = client

    def get(self, name: str) -> StoredSecret:
        try:
            response = self._client.get_secret_value(SecretId=name, VersionStage="AWSCURRENT")
        except Exception as error:
            code = _code(error)
            # `from None`: an SDK message can quote the secret name or the calling role.
            if code in _DENIED:
                raise SecretAccessDeniedError from None
            if code in _MISSING:
                raise SecretNotFoundError from None
            raise SecretUnavailableError from None
        document, version = response.get("SecretString"), response.get("VersionId")
        if not isinstance(document, str) or not isinstance(version, str):
            raise SecretMalformedError
        return StoredSecret(document, version)
