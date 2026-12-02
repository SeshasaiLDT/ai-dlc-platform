"""Authorized, initiative-scoped metrics view (AIDLC-65)."""

from typing import Protocol

from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.authorization import AdminAction, AuthorizationRequest
from ai_dlc.application.planning.models import Identifier
from ai_dlc.application.workspace.ports import WorkspaceError
from ai_dlc.domain.identity import AdminPermission

from .metrics import Series


class MetricReader(Protocol):
    def read(self, *, initiative_id: str | None = None) -> tuple[Series, ...]: ...


class MetricsRequest(ContractModel):
    initiative_id: Identifier


class SeriesView(ContractModel):
    name: str
    kind: str
    unit: str
    labels: dict[str, str]
    count: int
    sum: float
    min: float | None
    max: float | None
    last: float


class MetricsView(ContractModel):
    initiative_id: str
    series: tuple[SeriesView, ...]


class MetricsQueryService:
    """Initiative administrators read their own initiative's series, and nothing else.

    Roll-ups and platform-wide series carry no initiative label and are never returned
    here; they are read in the monitoring system under its own access control.
    """

    def __init__(self, workspaces, reader: MetricReader):
        self.workspaces, self.reader = workspaces, reader

    def initiative_metrics(self, request: MetricsRequest, principal) -> MetricsView:
        request = MetricsRequest.model_validate(request.model_dump())
        trusted = self.workspaces.trusted(principal, request.initiative_id)
        try:
            self.workspaces.authorization.require(
                AuthorizationRequest(
                    principal,
                    request.initiative_id,
                    AdminAction(AdminPermission.INITIATIVE_POLICY_MANAGE),
                ),
                profile=trusted.resolution.profile,
                initiative_revision=trusted.initiative_revision,
            )
        except Exception:
            raise WorkspaceError("authorization_failed") from None
        series = sorted(
            (
                item
                for item in self.reader.read(initiative_id=request.initiative_id)
                # Defence in depth: the reader's filter is not the only check.
                if item.labels.get("initiative") == request.initiative_id
            ),
            key=lambda item: (item.name, sorted(item.labels.items())),
        )
        return MetricsView(
            initiative_id=request.initiative_id,
            series=tuple(
                SeriesView(
                    name=item.name,
                    kind=item.kind,
                    unit=item.unit,
                    labels=item.labels,
                    count=item.count,
                    sum=item.total,
                    min=item.minimum,
                    max=item.maximum,
                    last=item.last,
                )
                for item in series
            ),
        )
