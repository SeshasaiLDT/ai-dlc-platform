"""Immutable accepted plans on the shared operational table (AIDLC-62)."""

from ai_dlc.adapters.dynamodb import keys
from ai_dlc.adapters.dynamodb.table import OperationalTable, StoreUnavailable, TransactionRejected
from ai_dlc.application.planning.models import TaskPlan, submission
from ai_dlc.application.planning.service import PlanError


class DynamoDbPlanRepository:
    """A plan is one item (bounded to 256 KiB by PlanningRequest) plus a uniqueness marker."""

    def __init__(self, client, table_name: str):
        self._table = OperationalTable(client, table_name)

    def accept(self, plan: TaskPlan) -> TaskPlan:
        try:
            plan = TaskPlan.model_validate_json(plan.model_dump_json())
            marker_pk = keys.plan_request_pk(
                plan.initiative_id, plan.identity_provider, plan.principal_id
            )
            common = {"initiative_id": plan.initiative_id, "plan_id": plan.plan_id}
            try:
                self._table.transact(
                    [
                        self._table.put_op(
                            {
                                "pk": keys.plan_pk(plan.initiative_id, plan.plan_id),
                                "sk": keys.META,
                                "entity": "plan",
                                "doc": plan.model_dump_json(),
                                **common,
                            },
                            ("not_exists", "pk"),
                        ),
                        self._table.put_op(
                            {
                                "pk": marker_pk,
                                "sk": keys.part(plan.request_id),
                                "entity": "plan_request",
                                **common,
                            },
                            ("not_exists", "pk"),
                        ),
                    ]
                )
                return plan  # Committed before eligibility is returned.
            except TransactionRejected:
                marker = self._table.get(marker_pk, keys.part(plan.request_id))
                if marker is None:  # plan ID collision without a prior submission
                    raise PlanError("plan_conflict") from None
                original = self.get(marker["plan_id"], initiative_id=plan.initiative_id)
                if submission(original) != submission(plan):
                    raise PlanError("plan_conflict") from None
                return original
        except PlanError:
            raise
        except (StoreUnavailable, ValueError):
            raise PlanError("plan_persistence_failed") from None

    def get(self, plan_id: str, *, initiative_id: str | None = None) -> TaskPlan:
        if initiative_id is None:
            raise TypeError("initiative_id is required by initiative-keyed plan storage")
        try:
            item = self._table.get(keys.plan_pk(initiative_id, plan_id), keys.META)
        except (StoreUnavailable, ValueError):
            raise PlanError("plan_persistence_failed") from None
        if item is None:
            # A plan of another initiative is simply absent from this partition.
            raise PlanError("plan_not_found")
        try:
            return TaskPlan.model_validate_json(item["doc"])
        except ValueError:
            raise PlanError("plan_persistence_failed") from None
