"""Sample code file for the Travel Platform knowledge source `codebase` (synthetic)."""

import secrets

# Crockford Base32: no I, L, O or U, so a code read aloud is not misheard.
ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
CODE_LENGTH = 8
HOLD_WINDOW_MINUTES = 17


def new_confirmation_code() -> str:
    """A random eight-character booking confirmation code."""
    return "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))


def is_confirmation_code(value: str) -> bool:
    return len(value) == CODE_LENGTH and all(char in ALPHABET for char in value)
