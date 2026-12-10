"""OIDC bearer validation (AIDLC-88): real RS256 signatures from a key generated here."""

import base64
import json
import time

import pytest
from support.deployment import AUDIENCE, ISSUER, Identity

from ai_dlc.adapters.authentication.oidc import HttpJwksFetcher, OidcJwtProvider
from ai_dlc.application.authentication import (
    AuthenticationProviderError,
    AuthenticationService,
    BearerCredential,
    ExpiredCredentialsError,
    InvalidAudienceError,
    InvalidClaimsError,
    InvalidCredentialsError,
    InvalidIssuerError,
    MissingSubjectError,
)


class Clock:
    def __init__(self):
        self.now = time.monotonic()

    def __call__(self):
        return self.now


@pytest.fixture
def identity():
    return Identity()


def service(identity, clock=None, **options):
    provider = OidcJwtProvider(
        issuer=ISSUER,
        audiences={AUDIENCE},
        jwks=identity.jwks,
        provider="cognito",
        monotonic_clock=clock or time.monotonic,
        **options,
    )
    return AuthenticationService(provider)


def authenticate(identity, token, **options):
    return service(identity, **options).authenticate(BearerCredential(token))


def test_a_valid_token_becomes_a_principal_with_only_normalized_fields(identity):
    token = identity.token(
        "user-1", name="Dana", email="dana@example.org", email_verified=True, groups=["admins"]
    )
    principal = authenticate(identity, token)
    assert (principal.subject_id, principal.provider) == ("user-1", "cognito")
    assert (principal.display_name, principal.email) == ("Dana", "dana@example.org")
    assert not hasattr(principal, "groups")  # provider claims grant nothing


def test_an_unverified_email_is_not_an_identity_attribute(identity):
    token = identity.token("user-1", email="someone-else@example.org", email_verified=False)
    assert authenticate(identity, token).email is None


def test_an_id_token_is_accepted_by_its_audience_claim(identity):
    token = identity.token("user-1", client_id=None, aud=AUDIENCE, token_use="id")
    assert authenticate(identity, token).subject_id == "user-1"
    listed = identity.token("user-1", client_id=None, aud=["other", AUDIENCE])
    assert authenticate(identity, listed).subject_id == "user-1"


@pytest.mark.parametrize(
    ("claims", "error"),
    [
        ({"iss": "https://evil.example/pool"}, InvalidIssuerError),
        ({"iss": ISSUER + "/"}, InvalidIssuerError),
        ({"client_id": "another-app"}, InvalidAudienceError),
        ({"client_id": None, "aud": "another-app"}, InvalidAudienceError),
        ({"client_id": None}, InvalidAudienceError),
        # A token minted for another API through this client is not for this one.
        ({"aud": "another-api"}, InvalidAudienceError),
        ({"exp": float("nan")}, InvalidClaimsError),
        ({"exp": float("inf")}, InvalidClaimsError),
        ({"exp": 1}, ExpiredCredentialsError),
        ({"exp": "never"}, InvalidClaimsError),
        ({"exp": None}, InvalidClaimsError),
        ({"nbf": 99_999_999_999}, InvalidCredentialsError),
        ({"token_use": "refresh"}, InvalidClaimsError),
    ],
)
def test_claims_that_do_not_match_configuration_are_rejected(identity, claims, error):
    with pytest.raises(error):
        authenticate(identity, identity.token("user-1", **claims))


@pytest.mark.parametrize("subject", [None, "", "   "])
def test_a_token_without_a_subject_is_rejected(identity, subject):
    with pytest.raises(MissingSubjectError):
        authenticate(identity, identity.token(subject))


def test_a_token_signed_by_another_key_is_rejected_even_with_a_matching_key_id(identity):
    forged = identity.token("user-1", key=Identity().key)
    with pytest.raises(InvalidCredentialsError):
        authenticate(identity, forged)


def _segment(value: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()


@pytest.mark.parametrize(
    "header",
    [
        {"alg": "none"},
        {"alg": "HS256"},  # the public key must never be usable as an HMAC secret
        {"alg": "RS256", "kid": None},
        {"alg": "RS256", "typ": "secevent+jwt"},
        {"alg": "PS256"},
    ],
)
def test_only_rs256_with_a_known_key_is_accepted(identity, header):
    token = identity.token("user-1", header=header)
    with pytest.raises(InvalidCredentialsError):
        authenticate(identity, token)
    unsigned = token.rsplit(".", 1)[0] + "."
    with pytest.raises(InvalidCredentialsError):
        authenticate(identity, unsigned)


def test_key_locations_named_by_the_token_are_never_followed(identity):
    attacker = Identity(kid="attacker")
    token = attacker.token(
        "user-1",
        header={"jku": "https://evil.example/jwks.json", "jwk": attacker.jwks()["keys"][0]},
    )
    with pytest.raises(InvalidCredentialsError):
        authenticate(identity, token)
    assert identity.fetches == 1  # only the configured key set was read


@pytest.mark.parametrize(
    "token", ["a.b", "a.b.c.d", "!!!.###.$$$", "e30.e30.e30", "x" * 20_000 + ".a.b"]
)
def test_malformed_tokens_are_rejected_without_echoing_them(identity, token):
    with pytest.raises(InvalidCredentialsError) as raised:
        authenticate(identity, token)
    assert token[:12] not in str(raised.value)


def test_a_changed_payload_invalidates_the_signature(identity):
    head, body, signature = identity.token("user-1").split(".")
    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    claims["sub"] = "admin"
    with pytest.raises(InvalidCredentialsError):
        authenticate(identity, f"{head}.{_segment(claims)}.{signature}")


def test_a_rotated_signing_key_is_picked_up_without_refetching_on_every_bad_token(identity):
    clock = Clock()
    auth = service(identity, clock)
    assert auth.authenticate(BearerCredential(identity.token("user-1"))).subject_id == "user-1"
    assert identity.fetches == 1

    old_key, old_kid = identity.key, identity.kid
    rotated = Identity(kid="key-2")
    identity.key, identity.kid = rotated.key, rotated.kid
    fresh = identity.token("user-1")
    # Unknown key IDs right after a load do not trigger a fetch each time (no amplification).
    for _ in range(5):
        with pytest.raises(InvalidCredentialsError):
            auth.authenticate(BearerCredential(fresh))
    assert identity.fetches == 1
    clock.now += 11
    assert auth.authenticate(BearerCredential(fresh)).subject_id == "user-1"
    assert identity.fetches == 2
    # The retired key is gone with the key set that listed it.
    identity.key, identity.kid = old_key, old_kid
    with pytest.raises(InvalidCredentialsError):
        auth.authenticate(BearerCredential(identity.token("user-1")))


def test_a_key_set_that_cannot_be_read_is_a_provider_failure_not_a_valid_login(identity):
    def unreachable():
        raise ConnectionError("https://idp.internal/jwks timed out")

    provider = OidcJwtProvider(issuer=ISSUER, audiences={AUDIENCE}, jwks=unreachable)
    with pytest.raises(AuthenticationProviderError) as raised:
        AuthenticationService(provider).authenticate(BearerCredential(identity.token("user-1")))
    assert "idp.internal" not in str(raised.value)


def test_weak_or_malformed_keys_in_the_key_set_are_ignored(identity):
    from cryptography.hazmat.primitives.asymmetric import rsa

    weak = Identity(kid="weak")
    weak.key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    keys = [weak.jwks()["keys"][0], {"kty": "RSA", "kid": "broken", "n": "!", "e": "!"}, "junk"]
    provider = OidcJwtProvider(issuer=ISSUER, audiences={AUDIENCE}, jwks=lambda: {"keys": keys})
    with pytest.raises(InvalidCredentialsError):
        AuthenticationService(provider).authenticate(BearerCredential(weak.token("user-1")))


def test_configuration_must_be_https_and_name_an_audience(identity):
    with pytest.raises(ValueError):
        OidcJwtProvider(issuer="http://idp.example", audiences={AUDIENCE}, jwks=identity.jwks)
    with pytest.raises(ValueError):
        OidcJwtProvider(issuer=ISSUER, audiences=set(), jwks=identity.jwks)
    with pytest.raises(ValueError):
        HttpJwksFetcher("http://idp.example/jwks.json")


def test_a_key_source_outage_keeps_verified_keys_for_a_bounded_time_without_hammering(identity):
    clock, calls, down = Clock(), [], []

    def jwks():
        calls.append(clock.now)
        if down:
            raise ConnectionError("unreachable")
        return identity.jwks()

    provider = OidcJwtProvider(
        issuer=ISSUER, audiences={AUDIENCE}, jwks=jwks, monotonic_clock=clock
    )
    auth = AuthenticationService(provider)
    credential = BearerCredential(identity.token("user-1"))
    assert auth.authenticate(credential).subject_id == "user-1"

    down.append(True)
    clock.now += 301  # past the refresh interval
    for _ in range(5):
        assert auth.authenticate(credential).subject_id == "user-1"
    assert len(calls) == 2  # one failed refresh, then none until the retry interval passes
    clock.now += 31
    assert auth.authenticate(credential).subject_id == "user-1"
    assert len(calls) == 3

    clock.now += 3600  # verified keys are not trusted indefinitely
    with pytest.raises(AuthenticationProviderError):
        auth.authenticate(credential)

    down.clear()
    clock.now += 31
    assert auth.authenticate(credential).subject_id == "user-1"
