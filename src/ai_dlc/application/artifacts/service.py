"""Authorized artifact publication, retrieval, approval and lineage (AIDLC-63).

Order of every read: membership and artifact permission, then metadata, then the access
rule for that record, then (for bodies) the storage binding. A caller who may not see an
artifact gets the same answer as for a missing one.
"""

import base64
import binascii
import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import Field, model_validator

from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.authorization import AdminAction, AuthorizationRequest
from ai_dlc.application.planning import PlanError
from ai_dlc.application.planning.models import Identifier
from ai_dlc.application.resource_bindings.errors import (
    BindingNotFoundError,
    BindingResolutionDeniedError,
)
from ai_dlc.application.resource_bindings.models import (
    LogicalResourceRef,
    ResourceAccess,
    ResourceType,
)
from ai_dlc.application.workflow.recovery_models import ExecutionRequest
from ai_dlc.application.workspace.models import (
    ArtifactLink,
    Page,
    new_sortable_id,
)
from ai_dlc.application.workspace.ports import WorkspaceError
from ai_dlc.application.workspace.service import (
    Cursor,
    Limit,
    ListTaskItems,
    ListWorkspaceItems,
    TaskRef,
    WorkspaceRef,
    WorkspaceService,
)
from ai_dlc.domain.identity import AdminPermission, Principal, ToolPermission

from .models import (
    LINEAGE_RULES,
    MAX_EVIDENCE,
    MAX_PREDECESSORS,
    ArtifactApproval,
    ArtifactBody,
    ArtifactKind,
    ArtifactLineage,
    ArtifactRecord,
    ArtifactView,
    EvidenceRef,
    ExecutionLineage,
    ModelProvenance,
    Predecessor,
    Producer,
)
from .ports import ArtifactBodyStore, ArtifactError, ArtifactRepository

MAX_ARTIFACT_BYTES = 4 * 1024 * 1024
MAX_LINEAGE_NODES = 64
PENDING_GRACE = timedelta(minutes=15)
MediaType = Field(pattern=r"^[a-z0-9][a-z0-9.+-]*/[a-z0-9][a-z0-9.+-]*$", max_length=100)


class ReportedEvidence(ContractModel):
    source_id: str = Field(min_length=1, max_length=256)
    citation: str | None = Field(default=None, max_length=1024)


class _Publication(WorkspaceRef):
    task_id: Identifier | None = None
    kind: ArtifactKind
    title: str = Field(min_length=1, max_length=200)
    store_id: Identifier
    sensitivity: Literal["standard", "restricted"] = "standard"
    predecessors: tuple[Predecessor, ...] = Field(default=(), max_length=MAX_PREDECESSORS)

    @model_validator(mode="after")
    def distinct_predecessors(self):
        ids = [item.artifact_id for item in self.predecessors]
        if len(set(ids)) != len(ids):
            raise ValueError("predecessors must be distinct")
        return self


class PublishArtifact(_Publication):
    media_type: str = MediaType
    # (4 MiB of bytes) * 4/3, rounded up.
    body_base64: str = Field(min_length=0, max_length=5_592_408)
    # Claims by the caller. Stored as `reported`; they never become `verified`.
    reported_agent_id: str | None = Field(default=None, min_length=1, max_length=128)
    reported_model_id: str | None = Field(default=None, min_length=1, max_length=128)
    evidence: tuple[ReportedEvidence, ...] = Field(default=(), max_length=MAX_EVIDENCE)


class PublishStepOutput(_Publication):
    """Publish the persisted output of one succeeded durable step. No body is supplied."""

    task_id: Identifier
    step_id: Identifier


class ArtifactRef(ContractModel):
    initiative_id: Identifier
    artifact_id: Identifier


class ReconcileArtifacts(ContractModel):
    initiative_id: Identifier
    limit: int = Limit
    cursor: str | None = Cursor


class ReconcileResult(ContractModel):
    published: tuple[str, ...] = ()
    abandoned: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    next_cursor: str | None = None


def body_key(record: ArtifactRecord) -> str:
    """Server-derived, relative to the bound prefix; never taken from a request."""
    return f"{record.initiative_id}/{record.artifact_id}/{record.sha256}"


class ArtifactService:
    def __init__(
        self,
        workspaces: WorkspaceService,
        repository: ArtifactRepository,
        bodies: ArtifactBodyStore,
        bindings,
        *,
        recovery=None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        id_factory: Callable[[datetime], str] = new_sortable_id,
        audit=None,
    ):
        self.audit = audit
        self.workspaces, self.repository, self.bodies, self.bindings = (
            workspaces,
            repository,
            bodies,
            bindings,
        )
        self.recovery, self.clock, self.id_factory = recovery, clock, id_factory

    # -- access ---------------------------------------------------------------------------

    def _trusted(self, principal: Principal, initiative_id: str, permission: ToolPermission):
        """Membership and the artifact permission, before any artifact record is touched."""
        try:
            trusted = self.workspaces.trusted(principal, initiative_id)
        except WorkspaceError:
            raise ArtifactError("authorization_failed") from None
        if not trusted.resolution.authorization.can_use_tool(permission):
            raise ArtifactError("authorization_failed")
        return trusted

    def _binding(self, trusted, store_id: str, access: ResourceAccess):
        try:
            return self.bindings.resolve(
                LogicalResourceRef(ResourceType.ARTIFACT_STORE, store_id),
                context=trusted.resolution,
                access=access,
            ).binding.details
        except BindingResolutionDeniedError:
            raise ArtifactError("authorization_failed") from None
        except BindingNotFoundError:
            raise ArtifactError("artifact_store_not_configured") from None
        except (ValueError, TypeError):
            raise ArtifactError("authorization_failed") from None

    def _is_reviewer(self, principal: Principal, trusted, *, audited: bool) -> bool:
        if not trusted.resolution.authorization.can_administer(
            AdminPermission.INITIATIVE_APPROVAL_MANAGE
        ):
            return False
        if not audited:
            return True
        try:
            self.workspaces.authorization.require(
                AuthorizationRequest(
                    principal,
                    trusted.resolution.authorization.initiative_id,
                    AdminAction(AdminPermission.INITIATIVE_APPROVAL_MANAGE),
                ),
                profile=trusted.resolution.profile,
                initiative_revision=trusted.initiative_revision,
            )
        except Exception:
            return False
        return True

    @staticmethod
    def _created(record, principal: Principal) -> bool:
        return (record.created_by, record.created_provider) == (
            principal.subject_id,
            principal.provider,
        )

    def _may_read(self, record: ArtifactRecord, principal: Principal, trusted) -> bool:
        if record.status != "published":
            return False
        workspace = self.workspaces.repository.get_workspace(
            record.initiative_id, record.workspace_id
        )
        visible = workspace is not None and (
            workspace.visibility == "initiative"
            or (workspace.owner_id, workspace.owner_provider)
            == (principal.subject_id, principal.provider)
        )
        if visible and (record.sensitivity == "standard" or self._created(record, principal)):
            return True
        # Reviewers reach artifacts they must approve; that use of the grant is audited.
        return self._is_reviewer(principal, trusted, audited=True)

    def _readable(self, request: ArtifactRef, principal: Principal):
        request = ArtifactRef.model_validate(request.model_dump())
        trusted = self._trusted(principal, request.initiative_id, ToolPermission.ARTIFACT_READ)
        record = self.repository.get(request.initiative_id, request.artifact_id)
        if record is None or not self._may_read(record, principal, trusted):
            raise ArtifactError("artifact_not_found")
        return record, trusted

    def _view(self, record: ArtifactRecord) -> ArtifactView:
        return ArtifactView(
            artifact=record,
            approval=self.repository.get_approval(record.initiative_id, record.artifact_id),
        )

    # -- publication ----------------------------------------------------------------------

    def _target(self, request: _Publication, principal: Principal):
        """Authorize the destination. Returns (trusted context, resolved store binding)."""
        trusted = self._trusted(principal, request.initiative_id, ToolPermission.ARTIFACT_WRITE)
        try:
            workspace, _ = self.workspaces.workspace_for(request, principal, write=True)
            owner = (workspace.owner_id, workspace.owner_provider) == (
                principal.subject_id,
                principal.provider,
            )
            if request.task_id is not None:
                self.workspaces.owned_task(
                    TaskRef(
                        initiative_id=request.initiative_id,
                        workspace_id=request.workspace_id,
                        task_id=request.task_id,
                    ),
                    principal,
                )
            elif not owner:
                raise ArtifactError("authorization_failed")
        except WorkspaceError as error:
            raise ArtifactError(error.code) from None
        return trusted, self._binding(trusted, request.store_id, ResourceAccess.WRITE)

    def _check_predecessors(self, request: _Publication, principal: Principal, trusted) -> None:
        for item in request.predecessors:
            record = self.repository.get(request.initiative_id, item.artifact_id)
            # Another initiative's artifact cannot be found here: the key is initiative scoped.
            if record is None or not self._may_read(record, principal, trusted):
                raise ArtifactError("predecessor_not_found")
            rule = LINEAGE_RULES.get(item.relation)
            if rule is None:
                continue
            if request.kind != rule[0] or record.kind != rule[1]:
                raise ArtifactError("lineage_invalid")
            if item.relation == "implements" and (
                self.repository.get_approval(record.initiative_id, record.artifact_id) is None
            ):
                raise ArtifactError("design_not_approved")

    def _store(self, record: ArtifactRecord, binding, body: bytes) -> ArtifactView:
        """pending metadata -> body -> verify -> published metadata with links and edges."""
        existing = self.repository.get(record.initiative_id, record.artifact_id)
        if existing is None:
            self.repository.reserve(record)
        elif existing.status == "published" and (
            existing.sha256,
            existing.workspace_id,
            existing.task_id,
            existing.kind,
        ) == (record.sha256, record.workspace_id, record.task_id, record.kind):
            return self._view(existing)  # the same publication, repeated
        elif existing.status != "pending" or existing.sha256 != record.sha256:
            raise ArtifactError("conflict")
        else:
            record = existing
        key = body_key(record)
        self.bodies.write(binding, key, body, media_type=record.media_type)
        if self.bodies.describe(binding, key) != (record.size_bytes, record.sha256):
            raise ArtifactError("artifact_storage_failed")
        published = ArtifactRecord.model_validate(
            {
                **record.model_dump(),
                "status": "published",
                "published_at": self._now(),
                "revision": record.revision + 1,
            }
        )
        return ArtifactView(
            artifact=self.repository.publish(
                published, **self._audited("artifact.published", published)
            )
        )

    def _now(self) -> datetime:
        return self.clock().astimezone(UTC)

    def _audited(self, action: str, record: ArtifactRecord, *, actor=None, **details) -> dict:
        """The audit event the repository commits together with this artifact change."""
        if self.audit is None:
            return {}
        from ai_dlc.application.audit.models import Actor

        lineage = record.lineage
        return {
            "audit": (
                self.audit.event(
                    # The author recorded on the artifact, unless someone else is acting.
                    actor=Actor.user(actor)
                    if actor is not None
                    else Actor(type="user", id=record.created_by, provider=record.created_provider),
                    action=action,
                    target_type="artifact",
                    target_id=record.artifact_id,
                    initiative_id=record.initiative_id,
                    result="success",
                    correlation_id=record.task_id or record.artifact_id,
                    trace_id=lineage.trace_id if lineage else None,
                    execution_id=lineage.execution_id if lineage else None,
                    initiative_revision=record.initiative_revision,
                    details={
                        "kind": record.kind,
                        "workspace_id": record.workspace_id,
                        "task_id": record.task_id,
                        "sensitivity": record.sensitivity,
                        "size_bytes": record.size_bytes,
                        **details,
                    },
                ),
            )
        }

    def _record(self, request, principal, trusted, body, artifact_id, **fields) -> ArtifactRecord:
        try:
            return ArtifactRecord(
                artifact_id=artifact_id,
                initiative_id=request.initiative_id,
                workspace_id=request.workspace_id,
                task_id=request.task_id,
                kind=request.kind,
                title=request.title,
                sensitivity=request.sensitivity,
                store_id=request.store_id,
                sha256=hashlib.sha256(body).hexdigest(),
                size_bytes=len(body),
                predecessors=request.predecessors,
                created_by=principal.subject_id,
                created_provider=principal.provider,
                created_at=self._now(),
                initiative_revision=trusted.initiative_revision,
                **fields,
            )
        except ValueError:
            raise ArtifactError("lineage_invalid") from None

    def publish(self, request: PublishArtifact, principal: Principal) -> ArtifactView:
        request = PublishArtifact.model_validate(request.model_dump())
        try:
            body = base64.b64decode(request.body_base64, validate=True)
        except (binascii.Error, ValueError):
            raise ArtifactError("invalid_body") from None
        if len(body) > MAX_ARTIFACT_BYTES:
            raise ArtifactError("invalid_body")
        trusted, binding = self._target(request, principal)
        self._check_predecessors(request, principal, trusted)
        now = self._now()
        record = self._record(
            request,
            principal,
            trusted,
            body,
            self.id_factory(now),
            media_type=request.media_type,
            producer=Producer(status="reported", agent_id=request.reported_agent_id)
            if request.reported_agent_id
            else Producer(),
            model=ModelProvenance(status="reported", model_id=request.reported_model_id)
            if request.reported_model_id
            else ModelProvenance(),
            evidence=tuple(
                EvidenceRef(status="reported", **item.model_dump()) for item in request.evidence
            ),
        )
        return self._store(record, binding, body)

    def publish_step_output(self, request: PublishStepOutput, principal: Principal) -> ArtifactView:
        """Register a succeeded step's persisted output with platform-recorded lineage."""
        request = PublishStepOutput.model_validate(request.model_dump())
        if self.recovery is None:
            raise ArtifactError("execution_not_configured")
        trusted, binding = self._target(request, principal)
        task = self.workspaces.repository.get_task(
            request.initiative_id, request.workspace_id, request.task_id
        )
        if task is None or task.execution_id is None:
            raise ArtifactError("execution_required")
        try:
            execution = self.recovery.status(
                ExecutionRequest(execution_id=task.execution_id, initiative_id=task.initiative_id),
                principal,
            )
        except PlanError as error:
            raise ArtifactError(error.code) from None
        step = next((s for s in execution.steps if s.step_id == request.step_id), None)
        if step is None:
            raise ArtifactError("step_not_found")
        result = step.result
        if step.state != "succeeded" or result is None or result.output is None:
            raise ArtifactError("step_not_succeeded")
        self._check_predecessors(request, principal, trusted)
        body = json.dumps(result.output, sort_keys=True, separators=(",", ":")).encode()
        if len(body) > MAX_ARTIFACT_BYTES:
            raise ArtifactError("invalid_body")
        attempt = next((a for a in reversed(step.attempts) if a.outcome == "succeeded"), None)
        # The dispatch record names the agent the platform selected. That is observed, not
        # claimed. Which model the agent used is not observable here, so it is not asserted.
        agent_id = result.agent_id or (attempt.agent_id if attempt else None)
        citations = (result.evidence_metadata or {}).get("citations")
        evidence = tuple(
            EvidenceRef(status="reported", source_id=item["source_id"][:256])
            for item in (citations if isinstance(citations, list) else ())[:MAX_EVIDENCE]
            if isinstance(item, dict)
            and isinstance(item.get("source_id"), str)
            and item["source_id"]
        )
        # Deterministic ID: publishing the same step output twice is one artifact.
        identity = f"{task.execution_id}\0{step.step_id}\0{request.kind}".encode()
        record = self._record(
            request,
            principal,
            trusted,
            body,
            f"s{hashlib.sha256(identity).hexdigest()[:31]}",
            media_type="application/json",
            producer=Producer(
                status="verified", agent_id=agent_id, capability=str(result.capability.value)
            )
            if agent_id
            else Producer(),
            evidence=evidence,
            lineage=ExecutionLineage(
                execution_id=execution.execution_id,
                step_id=step.step_id,
                attempt=attempt.number if attempt else None,
                trace_id=execution.trace_id,
                remote_task_id=result.remote_task_id,
            ),
        )
        return self._store(record, binding, body)

    # -- retrieval ------------------------------------------------------------------------

    def get(self, request: ArtifactRef, principal: Principal) -> ArtifactView:
        record, _ = self._readable(request, principal)
        return self._view(record)

    def body(self, request: ArtifactRef, principal: Principal) -> ArtifactBody:
        record, trusted = self._readable(request, principal)
        binding = self._binding(trusted, record.store_id, ResourceAccess.READ)
        data = self.bodies.read(binding, body_key(record), sha256=record.sha256)
        return ArtifactBody(
            artifact_id=record.artifact_id,
            media_type=record.media_type,
            sha256=record.sha256,
            size_bytes=record.size_bytes,
            body_base64=base64.b64encode(data).decode(),
        )

    def _links(self, page: Page[ArtifactLink], principal: Principal, trusted) -> Page[ArtifactLink]:
        reviewer = None
        kept = []
        for link in page.items:
            if link.sensitivity == "restricted" and (link.created_by, link.created_provider) != (
                principal.subject_id,
                principal.provider,
            ):
                if reviewer is None:
                    reviewer = self._is_reviewer(principal, trusted, audited=True)
                if not reviewer:
                    continue  # withheld; a page may therefore be shorter than its limit
            kept.append(link)
        return Page[ArtifactLink](items=tuple(kept), next_cursor=page.next_cursor)

    def _listing(self, request, principal):
        trusted = self._trusted(principal, request.initiative_id, ToolPermission.ARTIFACT_READ)
        try:
            self.workspaces.workspace_for(request, principal)
        except WorkspaceError as error:
            raise ArtifactError(error.code) from None
        return trusted

    def list_workspace(self, request: ListWorkspaceItems, principal) -> Page[ArtifactLink]:
        request = ListWorkspaceItems.model_validate(request.model_dump())
        trusted = self._listing(request, principal)
        page = self.repository.list_workspace(
            request.initiative_id, request.workspace_id, limit=request.limit, cursor=request.cursor
        )
        return self._links(page, principal, trusted)

    def list_task(self, request: ListTaskItems, principal) -> Page[ArtifactLink]:
        request = ListTaskItems.model_validate(request.model_dump())
        trusted = self._listing(request, principal)
        page = self.repository.list_task(
            request.initiative_id,
            request.workspace_id,
            request.task_id,
            limit=request.limit,
            cursor=request.cursor,
        )
        return self._links(page, principal, trusted)

    def lineage(self, request: ArtifactRef, principal: Principal) -> ArtifactLineage:
        """Bounded walk towards the roots, plus direct successors. Unreadable nodes are
        counted in `withheld`, never described."""
        record, trusted = self._readable(request, principal)
        ancestors, withheld, truncated = [], 0, False
        seen, queue = {record.artifact_id}, [item.artifact_id for item in record.predecessors]
        while queue:
            artifact_id = queue.pop(0)
            if artifact_id in seen:
                continue
            seen.add(artifact_id)
            if len(ancestors) >= MAX_LINEAGE_NODES:
                truncated = True
                break
            ancestor = self.repository.get(record.initiative_id, artifact_id)
            if ancestor is None or not self._may_read(ancestor, principal, trusted):
                withheld += 1
                continue
            ancestors.append(self._view(ancestor))
            queue.extend(item.artifact_id for item in ancestor.predecessors)
        page = self.repository.successors(
            record.initiative_id, record.artifact_id, limit=25, cursor=None
        )
        successors = []
        for edge in page.items:
            successor = self.repository.get(record.initiative_id, edge.artifact_id)
            if successor is not None and self._may_read(successor, principal, trusted):
                successors.append(edge)
            else:
                withheld += 1
        return ArtifactLineage(
            artifact=self._view(record),
            ancestors=tuple(ancestors),
            successors=tuple(successors),
            withheld=withheld,
            truncated=truncated or page.next_cursor is not None,
        )

    # -- approval -------------------------------------------------------------------------

    def approve(self, request: ArtifactRef, principal: Principal) -> ArtifactView:
        """Write-once approval of the exact published content, by someone other than its author."""
        request = ArtifactRef.model_validate(request.model_dump())
        trusted = self._trusted(principal, request.initiative_id, ToolPermission.ARTIFACT_READ)
        if not self._is_reviewer(principal, trusted, audited=True):
            raise ArtifactError("authorization_failed")
        record = self.repository.get(request.initiative_id, request.artifact_id)
        if record is None or record.status != "published":
            raise ArtifactError("artifact_not_found")
        if self._created(record, principal):
            raise ArtifactError("self_approval_denied")
        approval = self.repository.approve(
            ArtifactApproval(
                artifact_id=record.artifact_id,
                initiative_id=record.initiative_id,
                sha256=record.sha256,
                approved_by=principal.subject_id,
                approved_provider=principal.provider,
                approved_at=self._now(),
            ),
            **self._audited("artifact.approved", record, actor=principal, sha256=record.sha256),
        )
        return ArtifactView(artifact=record, approval=approval)

    # -- partial-failure repair -----------------------------------------------------------

    def reconcile(self, request: ReconcileArtifacts, principal: Principal) -> ReconcileResult:
        """Finish or abandon publications interrupted between the metadata and body writes.

        A pending record whose verified body exists is published; one without a body is
        abandoned after a grace period. Nothing unverified is ever published.
        """
        request = ReconcileArtifacts.model_validate(request.model_dump())
        trusted = self._trusted(principal, request.initiative_id, ToolPermission.ARTIFACT_READ)
        if not self._is_reviewer(principal, trusted, audited=True):
            raise ArtifactError("authorization_failed")
        page = self.repository.list_pending(
            request.initiative_id, limit=request.limit, cursor=request.cursor
        )
        published, abandoned, skipped = [], [], []
        for listed in page.items:
            record = self.repository.get(listed.initiative_id, listed.artifact_id)
            if record is None or record.status != "pending":
                continue  # the index is eventually consistent; someone else finished it
            try:
                binding = self.bindings.resolve(
                    LogicalResourceRef(ResourceType.ARTIFACT_STORE, record.store_id),
                    context=trusted.resolution,
                    access=ResourceAccess.READ,
                ).binding.details
                stored = self.bodies.describe(binding, body_key(record))
                if stored == (record.size_bytes, record.sha256):
                    self.repository.publish(
                        ArtifactRecord.model_validate(
                            {
                                **record.model_dump(),
                                "status": "published",
                                "published_at": self._now(),
                                "revision": record.revision + 1,
                            }
                        ),
                        **self._audited(
                            "artifact.published", record, actor=principal, reconciled=True
                        ),
                    )
                    published.append(record.artifact_id)
                elif self._now() - record.created_at >= PENDING_GRACE:
                    self.repository.abandon(
                        ArtifactRecord.model_validate(
                            {
                                **record.model_dump(),
                                "status": "abandoned",
                                "revision": record.revision + 1,
                            }
                        ),
                        **self._audited("artifact.abandoned", record, actor=principal),
                    )
                    abandoned.append(record.artifact_id)
                else:
                    skipped.append(record.artifact_id)  # may still be in flight
            except Exception:
                skipped.append(record.artifact_id)
        return ReconcileResult(
            published=tuple(published),
            abandoned=tuple(abandoned),
            skipped=tuple(skipped),
            next_cursor=page.next_cursor,
        )
