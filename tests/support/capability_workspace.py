"""Real isolated task workspaces (local Git mirror, subprocess executor) bound to agent contexts."""

import subprocess

from test_local_workspace import USER, A, B, World, git

from ai_dlc.application.agent_harness import McpClient, create_agent_context
from ai_dlc.application.authorization import resolve_authorization_context
from ai_dlc.application.capability_agents.base import Bound
from ai_dlc.application.gateway.context import TrustedGatewayContext
from ai_dlc.application.local_workspace import LocalWorkspaceToolProvider
from ai_dlc.application.resource_bindings import TrustedResolutionContext

SOURCE_FILES = {
    "src/orders/service.py": "from orders.pricing import total\n\n\ndef place(order):\n"
    "    return total(order.lines)\n",
    "src/orders/pricing.py": "def total(lines):\n    return sum(line.price for line in lines)\n",
    "tests/test_pricing.py": "from orders.pricing import total\n\n\ndef test_total():\n"
    "    assert total([]) == 0\n",
    "requirements.txt": "pydantic\n",
}


class WorkspaceRuntime:
    """The real local-workspace stack: policy, bindings, manager, executor, audit and handoff."""

    def __init__(self, tmp_path, **world_kwargs):
        (tmp_path / "workspaces").mkdir()
        self.world = World(tmp_path, **world_kwargs)
        self.profiles = {item.initiative.id: item for item in self.world.profiles}
        for name, text in SOURCE_FILES.items():
            path = self.world.mirror / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        git("add", "--all", cwd=self.world.mirror)
        git("commit", "-m", "add sources", cwd=self.world.mirror)

    def context(self, profile=A, *, task="task-one", **kwargs):
        auth = resolve_authorization_context(
            USER, profile.initiative.id, profile, self.world.memberships, self.world.roles
        )
        kwargs.setdefault("correlation_id", "trace-1")
        return create_agent_context(task_id=task, authorization=auth, **kwargs)

    def binder(self, model, *, approval_id=None, extras=None):
        def bind(context):
            profile = self.profiles[context.initiative_id]
            trusted = TrustedGatewayContext(
                TrustedResolutionContext(
                    "dev", profile, context.authorization, context.correlation_id
                ),
                1,
                "workspace-one",
                context.task_id,
                approval_id,
                frozenset(),
                10.0,
                False,
            )
            return Bound(
                tools=McpClient((LocalWorkspaceToolProvider(self.world.handler, trusted),)),
                model=model,
                profile=profile,
                initiative_revision=1,
                extras=extras,
            )

        return bind

    def workspace_root(self, profile=A, task="task-one"):
        return self.world.manager.get(self.world.key(profile, task), USER.subject_id).root

    def source_head(self):
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.world.mirror, capture_output=True, text=True
        ).stdout.strip()


__all__ = ["A", "B", "USER", "WorkspaceRuntime"]
