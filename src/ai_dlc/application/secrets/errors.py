"""Secret failures. Messages never contain a secret name, alias or value."""


class SecretError(Exception):
    code = "secret_unavailable"

    def __init__(self) -> None:
        super().__init__(self.code)


class SecretNotFoundError(SecretError):
    code = "secret_not_found"


class SecretAccessDeniedError(SecretError):
    """The workload identity, or the initiative, is not allowed this secret."""

    code = "secret_access_denied"


class SecretUnavailableError(SecretError):
    code = "secret_unavailable"


class SecretMalformedError(SecretError):
    code = "secret_malformed"
