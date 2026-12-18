"""Single-table key builders (AIDLC-60). Every partition key starts with the initiative."""

from datetime import UTC, datetime
from re import fullmatch

META = "META"
TASK_REFERENCE = "TASKREF"
ARTIFACT_APPROVAL = "APPROVAL"
PLATFORM = "PLATFORM"
_ID = r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}"


def part(value: str) -> str:
    """Escape a free-form component so it cannot forge a `#` key boundary."""
    if not isinstance(value, str) or not value:
        raise ValueError("key component must be a nonblank string")
    return value.replace("%", "%25").replace("#", "%23")


def _id(value: str) -> str:
    if not isinstance(value, str) or fullmatch(_ID, value) is None:
        raise ValueError("invalid identifier in key")
    return value


def initiative(initiative_id: str) -> str:
    return f"INIT#{_id(initiative_id)}"


def workspace_pk(initiative_id: str, workspace_id: str) -> str:
    return f"{initiative(initiative_id)}#WS#{_id(workspace_id)}"


def session_sk(session_id: str = "") -> str:
    return f"SESSION#{_id(session_id) if session_id else ''}"


def session_event_sk(session_id: str, sequence: int | None = None) -> str:
    prefix = f"SESSEVT#{_id(session_id)}#"
    return prefix if sequence is None else f"{prefix}{sequence:012d}"


def task_sk(task_id: str = "") -> str:
    return f"TASK#{_id(task_id) if task_id else ''}"


def approval_link_sk(task_id: str, approval_id: str = "") -> str:
    return f"APPROVAL#{_id(task_id)}#{part(approval_id) if approval_id else ''}"


def artifact_link_sk(artifact_id: str = "") -> str:
    return f"ARTIFACT#{_id(artifact_id) if artifact_id else ''}"


def task_artifact_sk(task_id: str, artifact_id: str = "") -> str:
    return f"TASKART#{_id(task_id)}#{_id(artifact_id) if artifact_id else ''}"


def shared_workspaces_gsi1pk(initiative_id: str, status: str) -> str:
    return f"{initiative(initiative_id)}#WSSHARED#{_id(status)}"


def owner_gsi2pk(initiative_id: str, provider: str, principal_id: str) -> str:
    return f"{initiative(initiative_id)}#OWNER#{part(provider)}#{part(principal_id)}"


def owner_workspace_gsi2sk(status: str, workspace_id: str = "") -> str:
    return f"WS#{_id(status)}#{_id(workspace_id) if workspace_id else ''}"


def plan_pk(initiative_id: str, plan_id: str) -> str:
    return f"{initiative(initiative_id)}#PLAN#{_id(plan_id)}"


def plan_request_pk(initiative_id: str, provider: str, principal_id: str) -> str:
    return f"{initiative(initiative_id)}#PLANREQ#{part(provider)}#{part(principal_id)}"


def execution_pk(initiative_id: str, execution_id: str) -> str:
    return f"{initiative(initiative_id)}#EXEC#{_id(execution_id)}"


def step_sk(index: int | None = None) -> str:
    return "STEP#" if index is None else f"STEP#{index:03d}"


def execution_request_pk(initiative_id: str, provider: str, principal_id: str) -> str:
    return f"{initiative(initiative_id)}#EXECREQ#{part(provider)}#{part(principal_id)}"


def execution_state_gsi1pk(initiative_id: str, state: str) -> str:
    return f"{initiative(initiative_id)}#EXECSTATE#{_id(state)}"


def artifact_pk(initiative_id: str, artifact_id: str) -> str:
    return f"{initiative(initiative_id)}#ART#{_id(artifact_id)}"


def artifact_pending_gsi1pk(initiative_id: str) -> str:
    return f"{initiative(initiative_id)}#ARTPENDING"


def predecessor_sk(artifact_id: str = "") -> str:
    return f"PRED#{_id(artifact_id) if artifact_id else ''}"


def successor_sk(artifact_id: str = "") -> str:
    return f"SUCC#{_id(artifact_id) if artifact_id else ''}"


def trace_pk(initiative_id: str, trace_id: str) -> str:
    return f"{initiative(initiative_id)}#TRACE#{_id(trace_id)}"


def span_sk(start: datetime | None = None, span_id: str = "") -> str:
    return "SPAN#" if start is None else f"SPAN#{timestamp(start)}#{_id(span_id)}"


def timestamp(instant: datetime) -> str:
    """Fixed-width UTC text that sorts chronologically."""
    if instant.tzinfo is None:
        raise ValueError("aware timestamp required")
    return instant.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def audit_pk(initiative_id: str | None, instant: datetime) -> str:
    scope = initiative(initiative_id) if initiative_id is not None else PLATFORM
    return f"{scope}#AUDIT#{instant.astimezone(UTC):%Y%m%d}"


def audit_sk(instant: datetime | None = None, event_id: str = "") -> str:
    return "" if instant is None else f"{timestamp(instant)}#{part(event_id)}"


def audit_target_gsi2pk(initiative_id: str | None, target_type: str, target_id: str) -> str:
    scope = initiative(initiative_id) if initiative_id is not None else PLATFORM
    return f"{scope}#AUDITTARGET#{part(target_type)}#{part(target_id)}"


def partition_initiative(pk: str) -> str | None:
    """The initiative a partition key belongs to; None for the platform partition."""
    if pk.startswith(f"{PLATFORM}#"):
        return None
    pieces = pk.split("#")
    if len(pieces) < 3 or pieces[0] != "INIT":
        raise ValueError("partition key is not initiative scoped")
    return pieces[1]


def approval_ref_pk(initiative_id: str, approval_id: str) -> str:
    return f"{initiative(initiative_id)}#APPROVALREF#{part(approval_id)}"


def check_record_pk(initiative_id: str, record_id: str) -> str:
    return f"{initiative(initiative_id)}#CHECK#{_id(record_id)}"


# --- Configuration registries: initiatives, memberships, platform admins, models -----------
# Platform-scoped partitions start with `PLATFORM#`; the rest start with the initiative.

INITIATIVE_DIRECTORY_PK = f"{PLATFORM}#INITIATIVES"
PLATFORM_ADMINS_PK = f"{PLATFORM}#ADMINS"
MODEL_REGISTRY_PK = f"{PLATFORM}#MODELS"
MODEL_AUDIT_PK = f"{PLATFORM}#MODELAUDIT"


def initiative_config_pk(initiative_id: str) -> str:
    """Current registration (`META`) and its immutable revisions."""
    return f"{initiative(initiative_id)}#CONFIG"


def initiative_revision_sk(revision: int | None = None) -> str:
    return "REV#" if revision is None else f"REV#{revision:012d}"


def initiative_directory_sk(initiative_id: str = "") -> str:
    return f"INIT#{_id(initiative_id) if initiative_id else ''}"


def initiative_members_pk(initiative_id: str) -> str:
    return f"{initiative(initiative_id)}#MEMBERS"


def member_sk(principal_id: str = "") -> str:
    return f"MEMBER#{part(principal_id) if principal_id else ''}"


def principal_memberships_pk(principal_id: str) -> str:
    return f"{PLATFORM}#PRINCIPAL#{part(principal_id)}"


def principal_membership_sk(initiative_id: str = "") -> str:
    return f"MEMBERSHIP#{_id(initiative_id) if initiative_id else ''}"


def platform_admin_sk(principal_id: str = "") -> str:
    return f"ADMIN#{part(principal_id) if principal_id else ''}"


def model_sk(deployment_id: str = "") -> str:
    return f"MODEL#{_id(deployment_id) if deployment_id else ''}"


def model_audit_sk(instant: datetime, deployment_id: str, revision: int) -> str:
    """Orders by time, then deployment and revision."""
    return f"{timestamp(instant)}#{_id(deployment_id)}#{revision:012d}"


# --- end configuration registries ----------------------------------------------------------


# --- Connections and Resource Bindings ------------------------------------------------------
# Platform configuration. Bindings share one partition so the cross-initiative isolation rules
# are checked against a consistent read, and `BINDING_GUARD_SK` serialises their writes.

CONNECTIONS_PK = f"{PLATFORM}#CONNECTIONS"
BINDINGS_PK = f"{PLATFORM}#BINDINGS"
BINDING_GUARD_SK = "GUARD"


def connection_sk(connection_id: str = "") -> str:
    return f"CONN#{_id(connection_id) if connection_id else ''}"


def binding_sk(
    environment: str = "", initiative_id: str = "", resource_type: str = "", logical_id: str = ""
) -> str:
    """`BIND#<environment>#<initiative>#<type>#<logical id>`; trailing parts may be left out."""
    pieces = [
        _id(value) for value in (environment, initiative_id, resource_type, logical_id) if value
    ]
    return "BIND#" + "".join(f"{piece}#" for piece in pieces)


# --- end connections and resource bindings ---------------------------------------------------


# --- Approvals ---
# Tool-operation approvals. Everything that holds approval content lives under the initiative;
# the platform partitions hold only pointers (approval -> initiative, request key -> approval,
# principal -> approval), so `get(approval_id)` needs no initiative argument.


def tool_approval_pk(initiative_id: str, approval_id: str) -> str:
    """Current snapshot (`META`), its immutable versions and its audit events."""
    return f"{initiative(initiative_id)}#TOOLAPPROVAL#{part(approval_id)}"


def tool_approval_version_sk(version: int | None = None) -> str:
    return "VER#" if version is None else f"VER#{version:012d}"


def tool_approval_event_sk(version: int | None = None) -> str:
    """One audit event per version, so events sort in commit order."""
    return "EVT#" if version is None else f"EVT#{version:012d}"


def tool_approvals_pending_pk(initiative_id: str) -> str:
    return f"{initiative(initiative_id)}#TOOLAPPROVALPENDING"


def tool_approval_sk(approval_id: str = "") -> str:
    return f"APPROVAL#{part(approval_id) if approval_id else ''}"


def tool_approval_lookup_pk(approval_id: str) -> str:
    """Platform pointer (`META`) from an approval ID to its initiative."""
    return f"{PLATFORM}#TOOLAPPROVAL#{part(approval_id)}"


def tool_approval_request_key_pk(request_key_digest: str) -> str:
    """Uniqueness marker (`META`); the caller passes a fixed-width digest of the request key."""
    return f"{PLATFORM}#TOOLAPPROVALKEY#{_id(request_key_digest)}"


def principal_tool_approvals_pk(principal_id: str) -> str:
    return f"{PLATFORM}#PRINCIPAL#{part(principal_id)}#TOOLAPPROVALS"


def tool_approval_requested_sk(approval_id: str = "") -> str:
    return f"REQUESTED#{part(approval_id) if approval_id else ''}"


def tool_approval_decided_sk(approval_id: str = "") -> str:
    return f"DECIDED#{part(approval_id) if approval_id else ''}"


# --- end approvals ---
