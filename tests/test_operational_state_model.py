"""AIDLC-60: entity contracts, initiative-scoped keys and the generated table definition."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from ai_dlc.adapters.dynamodb import keys
from ai_dlc.adapters.dynamodb.schema import cloudformation_template, table_definition
from ai_dlc.application.workspace import (
    Session,
    SessionEvent,
    TaskRecord,
    Workspace,
    new_sortable_id,
)

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[1]


def workspace(**changes):
    data = dict(
        workspace_id="ws-1",
        initiative_id="initiative-alpha",
        name="Checkout latency",
        owner_id="user-1",
        owner_provider="test",
        initiative_revision=3,
        created_at=NOW,
        updated_at=NOW,
    )
    data.update(changes)
    return Workspace(**data)


def task(**changes):
    data = dict(
        task_id="task-1",
        workspace_id="ws-1",
        initiative_id="initiative-alpha",
        title="Investigate",
        principal_id="user-1",
        provider="test",
        created_at=NOW,
        updated_at=NOW,
        initiative_revision=3,
    )
    data.update(changes)
    return TaskRecord(**data)


def test_every_partition_key_and_index_key_is_initiative_scoped():
    built = [
        keys.workspace_pk("init-a", "w"),
        keys.plan_pk("init-a", "p"),
        keys.plan_request_pk("init-a", "idp", "user"),
        keys.execution_pk("init-a", "e"),
        keys.execution_request_pk("init-a", "idp", "user"),
        keys.artifact_pk("init-a", "a"),
        keys.audit_pk("init-a", NOW),
        keys.shared_workspaces_gsi1pk("init-a", "active"),
        keys.owner_gsi2pk("init-a", "idp", "user"),
        keys.execution_state_gsi1pk("init-a", "queued"),
        keys.audit_target_gsi2pk("init-a", "workspace", "w"),
    ]
    assert all(key.startswith("INIT#init-a#") for key in built)
    assert all(keys.partition_initiative(key) == "init-a" for key in built)
    assert len(set(built)) == len(built)
    assert keys.workspace_pk("init-a", "w") != keys.workspace_pk("init-b", "w")
    # Only the reserved platform audit partition has no initiative.
    assert keys.partition_initiative(keys.audit_pk(None, NOW)) is None
    with pytest.raises(ValueError):
        keys.partition_initiative("WS#w")


def test_free_form_components_cannot_forge_a_key_boundary():
    forged = keys.owner_gsi2pk("init-a", "idp", "user#OWNER#idp#victim")
    assert forged.count("#") == keys.owner_gsi2pk("init-a", "idp", "user").count("#")
    assert keys.part("a%23b") != keys.part("a#b")
    for bad in ("init#b", "", "../x", "a b"):
        with pytest.raises(ValueError):
            keys.workspace_pk(bad, "w")
        with pytest.raises(ValueError):
            keys.workspace_pk("init-a", bad)


def test_sort_keys_keep_collections_apart_and_ordered():
    assert keys.task_sk("t").startswith(keys.task_sk())
    assert not keys.task_artifact_sk("t", "a").startswith(keys.task_sk())
    assert not keys.session_event_sk("s", 1).startswith(keys.session_sk())
    assert keys.session_event_sk("s", 2) < keys.session_event_sk("s", 10)
    assert keys.step_sk(2) < keys.step_sk(10)
    later = NOW + timedelta(microseconds=1)
    assert keys.audit_sk(NOW, "z") < keys.audit_sk(later, "a")
    assert keys.audit_pk("init-a", NOW) == "INIT#init-a#AUDIT#20261201"


def test_sortable_ids_are_time_ordered_valid_identifiers():
    first, second = new_sortable_id(NOW), new_sortable_id(NOW + timedelta(milliseconds=1))
    assert first < second and len(first) == 32
    assert keys.task_sk(first)
    with pytest.raises(ValueError):
        new_sortable_id(datetime(2026, 1, 1))


def test_workspace_and_session_contracts_reject_inconsistent_state():
    assert workspace().status == "active"
    archived = workspace(status="archived", archived_at=NOW)
    assert Workspace.model_validate_json(archived.model_dump_json()) == archived
    for bad in (
        dict(status="archived"),
        dict(archived_at=NOW),
        dict(name="   "),
        dict(initiative_revision=0),
        dict(created_at=datetime(2026, 1, 1)),
        dict(unknown=True),
    ):
        with pytest.raises(ValidationError):
            workspace(**bad)
    with pytest.raises(ValidationError):
        Session(
            session_id="s",
            workspace_id="ws-1",
            initiative_id="initiative-alpha",
            principal_id="user-1",
            provider="test",
            started_at=NOW,
            status="ended",
        )


def test_task_pins_revisions_and_requires_a_plan_before_an_execution():
    record = task()
    assert (record.state, record.waiting_reason, record.execution_revision) == (
        "waiting",
        "not_started",
        0,
    )
    linked = task(plan_id="p", plan_initiative_revision=3)
    assert linked.plan_initiative_revision == 3
    for bad in (
        dict(plan_id="p"),
        dict(execution_id="e", execution_initiative_revision=3),
        dict(state="running"),
        dict(state="completed", waiting_reason="queued"),
        dict(state="paused", waiting_reason=None),
    ):
        with pytest.raises(ValidationError):
            task(**bad)


def test_session_events_are_bounded_so_bodies_stay_out_of_operational_records():
    event = dict(
        session_id="s",
        workspace_id="ws-1",
        initiative_id="initiative-alpha",
        sequence=1,
        kind="user_message",
        principal_id="user-1",
        created_at=NOW,
    )
    assert SessionEvent(**event, text="x" * 8192).sequence == 1
    with pytest.raises(ValidationError):
        SessionEvent(**event, text="x" * 8193)


def test_table_definition_matches_documented_keys_and_checked_in_template():
    definition = table_definition("aidlc-operational")
    assert definition["KeySchema"] == [
        {"AttributeName": "pk", "KeyType": "HASH"},
        {"AttributeName": "sk", "KeyType": "RANGE"},
    ]
    assert [index["IndexName"] for index in definition["GlobalSecondaryIndexes"]] == [
        "gsi1",
        "gsi2",
    ]
    assert definition["BillingMode"] == "PAY_PER_REQUEST"
    template = cloudformation_template()
    committed = json.loads(
        (ROOT / "infrastructure/dynamodb/operational-state-table.json").read_text()
    )
    assert committed == template
    table = template["Resources"]["OperationalStateTable"]
    assert table["DeletionPolicy"] == "Retain"
    assert table["Properties"]["PointInTimeRecoverySpecification"] == {
        "PointInTimeRecoveryEnabled": True
    }
    with pytest.raises(ValueError):
        table_definition(" ")
