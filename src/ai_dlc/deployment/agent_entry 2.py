"""Container entry point for one hosted capability agent.

Run as ``python -m ai_dlc.deployment.agent_entry``.

AgentCore Runtime tells a container its own invocation URL in ``AGENTCORE_RUNTIME_URL``. That is
the address the Agent Card should advertise, and it is not known when the runtime's environment
is written, so it is resolved here. Callers never route by the card: the control plane uses the
endpoints in its own configuration.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

from ai_dlc.composition.capability_agents import main

_PUBLIC_URL = "AIDLC_CAPABILITY_PUBLIC_URL"


def resolve_environment(environ: Mapping[str, str]) -> dict[str, str]:
    resolved = dict(environ)
    if resolved.get(_PUBLIC_URL):
        return resolved
    runtime_url = resolved.get("AGENTCORE_RUNTIME_URL", "")
    if runtime_url.startswith("https://"):
        resolved[_PUBLIC_URL] = runtime_url
    else:
        # Outside AgentCore (or if the variable is absent): a stable, non-routable identity.
        capability = resolved.get("AIDLC_CAPABILITY_CAPABILITY", "agent").replace("_", "-")
        resolved[_PUBLIC_URL] = f"https://{capability}.agents.invalid/"
    return resolved


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(environ=resolve_environment(os.environ)))
