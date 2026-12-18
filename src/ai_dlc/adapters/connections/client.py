"""The outbound HTTP client live provider adapters and probes share in a deployment."""

import httpx


def provider_http_client() -> httpx.Client:
    """No redirects (a provider cannot send a credential elsewhere), bounded waits, and no
    proxy or credential settings taken from the process environment."""
    return httpx.Client(
        follow_redirects=False,
        timeout=httpx.Timeout(10.0, connect=5.0),
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        trust_env=False,
    )
