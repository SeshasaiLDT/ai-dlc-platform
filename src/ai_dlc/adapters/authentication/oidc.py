"""OIDC bearer validation behind the ``AuthenticationProvider`` port (AIDLC-88).

Verifies an RS256 JSON Web Token against a configured issuer: signature, issuer, audience,
expiry, not-before and subject. Works with any OIDC provider that publishes a JWKS, including
an Amazon Cognito user pool used for prototype staging.

Trust comes only from configuration. The issuer, the accepted audiences and the JWKS location
are fixed when the provider is built. Nothing is discovered from the token: its ``iss``, ``jku``,
``jwk`` and ``x5u`` values are never followed, and ``alg`` must be exactly ``RS256``.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Callable
from math import isfinite
from threading import Lock
from time import monotonic, time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from ai_dlc.application.authentication import (
    AuthenticationProviderError,
    BearerCredential,
    ExpiredCredentialsError,
    InvalidAudienceError,
    InvalidClaimsError,
    InvalidCredentialsError,
    InvalidIssuerError,
    MissingSubjectError,
    ValidatedIdentityClaims,
)

MAX_TOKEN_BYTES = 16_384
_MIN_MODULUS_BITS = 2048
# When the key source cannot be reached: how long verified keys stay usable, and how often
# the source is asked again.
_MAX_STALE_SECONDS = 3600.0
_RETRY_SECONDS = 30.0


def _b64(segment: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
    except (binascii.Error, ValueError):
        raise InvalidCredentialsError from None


def _json(segment: str) -> dict:
    try:
        value = json.loads(_b64(segment))
    except ValueError:
        raise InvalidCredentialsError from None
    if not isinstance(value, dict):
        raise InvalidCredentialsError
    return value


class HttpJwksFetcher:
    """Reads the key set from the configured HTTPS URL. No redirects, bounded time and size."""

    def __init__(self, jwks_uri: str, *, timeout_seconds: float = 5.0) -> None:
        if not jwks_uri.startswith("https://"):
            raise ValueError("jwks_uri must be https")
        self._uri, self._timeout = jwks_uri, timeout_seconds

    def __call__(self) -> dict:
        import httpx

        response = httpx.get(self._uri, timeout=self._timeout, follow_redirects=False)
        response.raise_for_status()
        if len(response.content) > 262_144:
            raise ValueError("key set too large")
        return response.json()


class OidcJwtProvider:
    def __init__(
        self,
        *,
        issuer: str,
        audiences: frozenset[str] | set[str] | tuple[str, ...],
        jwks: Callable[[], dict],
        provider: str = "oidc",
        token_uses: frozenset[str] = frozenset({"access", "id"}),
        leeway_seconds: int = 30,
        refresh_seconds: float = 300.0,
        clock: Callable[[], float] = time,
        monotonic_clock: Callable[[], float] = monotonic,
    ) -> None:
        if not issuer.startswith("https://") or not audiences:
            raise ValueError("an https issuer and at least one audience are required")
        self._issuer, self._audiences = issuer, frozenset(audiences)
        self._jwks, self._provider, self._token_uses = jwks, provider, token_uses
        self._leeway, self._refresh = leeway_seconds, refresh_seconds
        self._clock, self._monotonic = clock, monotonic_clock
        self._keys: dict[str, rsa.RSAPublicKey] = {}
        self._loaded_at: float | None = None
        self._retry_at = float("-inf")
        self._lock = Lock()

    # -- keys -----------------------------------------------------------------------------

    def _load(self) -> None:
        keys: dict[str, rsa.RSAPublicKey] = {}
        for entry in self._jwks().get("keys", ()):
            if (
                not isinstance(entry, dict)
                or entry.get("kty") != "RSA"
                or entry.get("use", "sig") != "sig"
                or entry.get("alg", "RS256") != "RS256"
                or not isinstance(entry.get("kid"), str)
            ):
                continue
            try:
                numbers = rsa.RSAPublicNumbers(
                    int.from_bytes(_b64(entry["e"]), "big"),
                    int.from_bytes(_b64(entry["n"]), "big"),
                )
                key = numbers.public_key()
            except Exception:  # noqa: BLE001 - a malformed key is skipped, never trusted
                continue
            if key.key_size >= _MIN_MODULUS_BITS:
                keys[entry["kid"]] = key
        self._keys, self._loaded_at = keys, self._monotonic()

    def _key(self, kid: str) -> rsa.RSAPublicKey:
        with self._lock:
            now = self._monotonic()
            stale = self._loaded_at is None or now - self._loaded_at > self._refresh
            # An unknown key ID may be a rotation; look again, but not on every bad token.
            unknown_retry = (
                kid not in self._keys and self._loaded_at is not None and now - self._loaded_at > 10
            )
            if (stale or unknown_retry) and now >= self._retry_at:
                try:
                    self._load()
                except Exception:  # noqa: BLE001 - the key source is down; see below
                    # Keys already verified stay usable for a bounded time, and the source is
                    # asked again at most once per interval rather than on every request.
                    self._retry_at = now + _RETRY_SECONDS
            usable = self._loaded_at is not None and now - self._loaded_at <= max(
                self._refresh, _MAX_STALE_SECONDS
            )
            if not usable and now < self._retry_at:
                # No keys to verify with and the source is failing: a provider failure, not a
                # verdict on this token.
                raise AuthenticationProviderError
            key = self._keys.get(kid) if usable else None
        if key is None:
            raise InvalidCredentialsError
        return key

    # -- validation -----------------------------------------------------------------------

    def validate(self, credential: BearerCredential) -> ValidatedIdentityClaims:
        token = credential.value
        if len(token) > MAX_TOKEN_BYTES or token.count(".") != 2:
            raise InvalidCredentialsError
        head, body, signature = token.split(".")
        header = _json(head)
        if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
            raise InvalidCredentialsError
        if header.get("typ", "JWT").upper() not in {"JWT", "AT+JWT"}:
            raise InvalidCredentialsError
        key = self._key(header["kid"])
        try:
            key.verify(
                _b64(signature), f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256()
            )
        except InvalidSignature:
            raise InvalidCredentialsError from None
        claims = _json(body)

        if claims.get("iss") != self._issuer:
            raise InvalidIssuerError
        now = self._clock()
        expires = claims.get("exp")
        if type(expires) not in (int, float) or not isfinite(expires):
            raise InvalidClaimsError
        if now >= expires + self._leeway:
            raise ExpiredCredentialsError
        not_before = claims.get("nbf")
        if not_before is not None and (
            type(not_before) not in (int, float)
            or not isfinite(not_before)
            or now < not_before - self._leeway
        ):
            raise InvalidCredentialsError
        audience = claims.get("aud")
        if audience is None:
            # Cognito access tokens carry the app client in `client_id` and have no `aud`.
            # A token that names an audience is judged by that audience alone.
            presented = {claims.get("client_id")}
        else:
            presented = set(audience if isinstance(audience, list) else [audience])
        if not {item for item in presented if isinstance(item, str)} & self._audiences:
            raise InvalidAudienceError
        use = claims.get("token_use")
        if use is not None and use not in self._token_uses:
            raise InvalidClaimsError
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject.strip():
            raise MissingSubjectError
        name, email = claims.get("name"), claims.get("email")
        return ValidatedIdentityClaims(
            subject_id=subject,
            provider=self._provider,
            display_name=name if isinstance(name, str) and len(name) <= 200 else None,
            # An unverified address is not an identity attribute.
            email=email
            if isinstance(email, str) and claims.get("email_verified") is True
            else None,
        )
