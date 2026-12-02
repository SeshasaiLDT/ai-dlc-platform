"""Wire the Epic AIDLC-8 operational services over injected AWS clients.

Nothing here creates a client, a table or a bucket. A deployment factory builds boto3
clients with its own credentials and passes them in; tests pass the local doubles.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from ai_dlc.adapters.workspace.dynamodb import DynamoDbWorkspaceRepository
from ai_dlc.application.workspace.service import WorkspaceService


@dataclass(frozen=True)
class OperationalState:
    workspaces: WorkspaceService


def build_operational_state(
    *,
    dynamodb_client,
    table_name: str,
    contexts,
    authorization,
    approvals=None,
    environment: str = "runtime",
    clock=lambda: datetime.now(UTC),
) -> OperationalState:
    """`contexts` and `authorization` must be the instances planning and dispatch use."""
    workspaces = WorkspaceService(
        contexts,
        authorization,
        DynamoDbWorkspaceRepository(dynamodb_client, table_name),
        approvals=approvals,
        environment=environment,
        clock=clock,
    )
    return OperationalState(workspaces=workspaces)
