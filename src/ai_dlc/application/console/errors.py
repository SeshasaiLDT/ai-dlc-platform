"""Stable, content-free errors for the console operations."""


class ConsoleError(Exception):
    """``code`` maps to an HTTP status in ``adapters.orchestrator.operations.error_status``."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)
