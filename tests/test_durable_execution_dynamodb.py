"""AIDLC-62: the Epic 7 recovery, planning and conformance suites on shared DynamoDB state.

Every test function below is the *same* function object the SQLite suites run. Only the
repository factories are replaced, so admission, claims, fencing, retries, cancellation,
reconciliation and fresh-instance resume are verified against the DynamoDB adapters with
no relaxed assertion.
"""

import pytest
import support.orchestration as conformance_support
import test_orchestration_conformance as conformance
import test_planning as planning
import test_recovery as recovery
from support.operational_backend import DynamoBackend
from test_gateway import A

from ai_dlc.application.planning import PlanError

# These open the SQLite file directly; their DynamoDB equivalents are written out below.
SQLITE_ONLY = {
    "test_storage_unavailable_prevents_admission",
    "test_plan_is_explicit_persisted_and_fresh_adapter_can_load",
    "test_storage_failure_cannot_produce_execution_eligibility",
    "test_invalid_submission_does_not_insert_any_rows",
    "test_handoff_rechecks_authorization_and_storage_validation",
}


@pytest.fixture(autouse=True)
def backend(monkeypatch, request):
    module = request.function.__module__
    initiative = "travel-platform" if module == conformance.__name__ else A.initiative.id
    backend = DynamoBackend(initiative)
    monkeypatch.setattr(recovery, "SQLiteExecutionRepository", backend.executions)
    monkeypatch.setattr(planning, "SQLitePlanRepository", backend.plans)
    monkeypatch.setattr(conformance_support, "SQLiteExecutionRepository", backend.executions)
    monkeypatch.setattr(conformance_support, "SQLitePlanRepository", backend.plans)
    return backend


for _module in (recovery, planning, conformance):
    for _name in dir(_module):
        if _name.startswith("test_") and _name not in SQLITE_ONLY:
            globals()[f"{_name}__{_module.__name__.removeprefix('test_')}"] = getattr(
                _module, _name
            )
del _module, _name


def test_storage_unavailable_prevents_admission_on_dynamodb(tmp_path, backend):
    f = recovery.fixture(tmp_path)
    backend.dynamodb.fail("transact_write_items", "ServiceUnavailable")
    with pytest.raises(PlanError, match="execution_storage_failed"):
        f.start()
    assert not f.calls
    # Nothing was half-written: the same key admits cleanly afterwards.
    assert f.start().state == "queued"


def test_plan_storage_failure_is_safe_and_fresh_adapter_loads_on_dynamodb(tmp_path, backend):
    service, _, calls = planning.setup(tmp_path)
    backend.dynamodb.fail("transact_write_items", "ServiceUnavailable")
    with pytest.raises(PlanError, match="plan_persistence_failed"):
        service.accept(planning.request(), planning.USER)
    plan = service.accept(planning.request(), planning.USER)
    assert backend.raw_plans().get(plan.plan_id, initiative_id=plan.initiative_id) == plan
    backend.dynamodb.fail("get_item", "ServiceUnavailable")
    with pytest.raises(PlanError, match="plan_persistence_failed"):
        service.load_for_execution(plan.plan_id, plan.initiative_id, planning.USER)
    assert not calls


def test_invalid_submission_writes_nothing_and_handoff_revalidates_on_dynamodb(tmp_path, backend):
    limited, _, _ = planning.setup(tmp_path, limits=planning.PlanLimits(max_steps=1))
    with pytest.raises(ValueError):
        limited.accept(planning.request(), planning.USER)
    assert not backend.dynamodb.calls

    service, _, _ = planning.setup(tmp_path)
    plan = service.accept(planning.request(), planning.USER)
    denied, _, _ = planning.setup(tmp_path, allowed=False)
    with pytest.raises(PlanError, match="authorization_failed"):
        denied.load_for_execution(plan.plan_id, plan.initiative_id, planning.USER)
    # A stored document that no longer validates never becomes an executable plan.
    key = {"pk": {"S": f"INIT#{plan.initiative_id}#PLAN#{plan.plan_id}"}, "sk": {"S": "META"}}
    stored = backend.dynamodb.get_item(TableName="aidlc-operational-test", Key=key)["Item"]
    backend.dynamodb.put_item(
        TableName="aidlc-operational-test", Item={**stored, "doc": {"S": "{}"}}
    )
    with pytest.raises(PlanError, match="plan_persistence_failed"):
        service.load_for_execution(plan.plan_id, plan.initiative_id, planning.USER)
