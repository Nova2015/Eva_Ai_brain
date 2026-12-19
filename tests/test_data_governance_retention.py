from pathlib import Path

import pytest

from src.data_governance import register_import
from src.data_governance.retention import (
    create_retention_hold,
    evaluate_retention_eligibility,
    release_retention_hold,
    set_retention_policy,
)
from src.data_governance.identity_store import list_audit_events, set_permissions


def _item(tmp_path, monkeypatch, permissions=None):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    source = tmp_path / "part.step"
    source.write_text("governed content", encoding="utf-8")
    return register_import(
        source, source="test", owner_id="owner-1",
        workspace_id="workspace-1", actor_id="owner-1",
        permissions=permissions,
    )


def _policy(**overrides):
    values = {
        "owner_id": "owner-1", "workspace_id": "workspace-1",
        "retention_days": 30, "policy_version": 1,
        "time_basis": "imported_at", "actor_id": "owner-1",
        "reason": "approved retention schedule",
        "effective_at": "2020-01-01T00:00:00+00:00",
    }
    values.update(overrides)
    return set_retention_policy(**values)


def test_policy_is_versioned_and_audited(tmp_path, monkeypatch):
    item = _item(tmp_path, monkeypatch)
    first = _policy()
    second = _policy(policy_version=2, retention_days=60)
    assert first["policy_version"] == 1
    assert second["policy_version"] == 2
    actions = [event["action"] for event in list_audit_events(item["data_id"])]
    assert actions.count("retention_policy_set") == 2


def test_policy_rejects_invalid_values_and_non_increasing_version(tmp_path, monkeypatch):
    _item(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        _policy(retention_days=0)
    with pytest.raises(ValueError):
        _policy(time_basis="created_at")
    _policy()
    with pytest.raises(ValueError, match="increase"):
        _policy(policy_version=1)


def test_missing_policy_fails_closed(tmp_path, monkeypatch):
    item = _item(tmp_path, monkeypatch)
    result = evaluate_retention_eligibility(
        item["data_id"], evaluation_time="2099-01-01T00:00:00+00:00"
    )
    assert result["status"] == "no_retention_policy"
    assert result["deletion_eligible"] is False
    assert result["deletion_performed"] is False


def test_not_expired_and_expired_are_distinct_from_deletion_authority(tmp_path, monkeypatch):
    item = _item(tmp_path, monkeypatch)
    _policy(retention_days=36500)
    active = evaluate_retention_eligibility(
        item["data_id"], evaluation_time="2026-01-01T00:00:00+00:00"
    )
    assert active["status"] == "retention_active"
    assert active["retention_expired"] is False
    assert active["deletion_eligible"] is False


def test_active_hold_blocks_expired_item_and_release_is_append_only(tmp_path, monkeypatch):
    item = _item(tmp_path, monkeypatch)
    _policy(retention_days=1)
    hold = create_retention_hold(
        item["data_id"], owner_id="owner-1", workspace_id="workspace-1",
        hold_type="legal", actor_id="owner-1", reason="legal preservation notice",
    )
    result = evaluate_retention_eligibility(
        item["data_id"], evaluation_time="2099-01-01T00:00:00+00:00"
    )
    assert result["status"] == "expired_on_hold"
    assert len(result["active_holds"]) == 1

    released = release_retention_hold(
        item["data_id"], hold["hold_id"], owner_id="owner-1",
        workspace_id="workspace-1", actor_id="owner-1",
        reason="legal hold formally lifted",
    )
    assert released["action"] == "released"
    after = evaluate_retention_eligibility(
        item["data_id"], evaluation_time="2099-01-01T00:00:00+00:00"
    )
    assert after["status"] == "expired_recovery_unverified"
    assert after["active_holds"] == []
    actions = [event["action"] for event in list_audit_events(item["data_id"])]
    assert "retention_hold_created" in actions
    assert "retention_hold_released" in actions


def test_cannot_release_unknown_or_already_released_hold(tmp_path, monkeypatch):
    item = _item(tmp_path, monkeypatch)
    with pytest.raises(KeyError):
        release_retention_hold(
            item["data_id"], "missing", owner_id="owner-1",
            workspace_id="workspace-1", actor_id="owner-1", reason="test",
        )
    hold = create_retention_hold(
        item["data_id"], owner_id="owner-1", workspace_id="workspace-1",
        hold_type="operational", actor_id="owner-1", reason="maintenance hold",
    )
    release_retention_hold(
        item["data_id"], hold["hold_id"], owner_id="owner-1",
        workspace_id="workspace-1", actor_id="owner-1", reason="resolved",
    )
    with pytest.raises(ValueError, match="already released"):
        release_retention_hold(
            item["data_id"], hold["hold_id"], owner_id="owner-1",
            workspace_id="workspace-1", actor_id="owner-1", reason="duplicate",
        )


def test_hold_scope_and_reason_are_required(tmp_path, monkeypatch):
    item = _item(tmp_path, monkeypatch)
    with pytest.raises(KeyError):
        create_retention_hold(
            item["data_id"], owner_id="other-owner", workspace_id="workspace-1",
            hold_type="legal", actor_id="actor", reason="scope mismatch",
        )
    with pytest.raises(ValueError):
        create_retention_hold(
            item["data_id"], owner_id="owner-1", workspace_id="workspace-1",
            hold_type="legal", actor_id="owner-1", reason=" ",
        )


def test_expired_without_recovery_is_not_purge_authorized(tmp_path, monkeypatch):
    item = _item(tmp_path, monkeypatch)
    _policy(retention_days=1)
    result = evaluate_retention_eligibility(
        item["data_id"], evaluation_time="2099-01-01T00:00:00+00:00"
    )
    assert result["retention_expired"] is True
    assert result["status"] == "expired_recovery_unverified"
    assert result["recovery_point_verified"] is False
    assert result["deletion_eligible"] is False


def test_invalid_evaluation_timestamp_fails_closed(tmp_path, monkeypatch):
    item = _item(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        evaluate_retention_eligibility(item["data_id"], evaluation_time="not-a-date")


def test_unknown_data_id_rejected(tmp_path, monkeypatch):
    _item(tmp_path, monkeypatch)
    with pytest.raises(KeyError):
        evaluate_retention_eligibility("EVA-DATA-MISSING")

def test_future_policy_does_not_override_current_policy(tmp_path, monkeypatch):
    item = _item(tmp_path, monkeypatch)
    _policy(
        retention_days=1,
        effective_at="2020-01-01T00:00:00+00:00",
    )
    _policy(
        policy_version=2,
        retention_days=36500,
        effective_at="2095-01-01T00:00:00+00:00",
    )

    result = evaluate_retention_eligibility(
        item["data_id"],
        evaluation_time="2090-01-01T00:00:00+00:00",
    )

    assert result["policy"]["policy_version"] == 1
    assert result["retention_expired"] is True
    assert result["status"] == "expired_recovery_unverified"


def test_retention_period_starts_at_later_of_effective_and_data_time(
    tmp_path, monkeypatch
):
    item = _item(tmp_path, monkeypatch)
    _policy(
        retention_days=30,
        effective_at="2027-01-01T00:00:00+00:00",
    )

    result = evaluate_retention_eligibility(
        item["data_id"],
        evaluation_time="2027-01-15T00:00:00+00:00",
    )

    assert result["status"] == "retention_active"
    assert result["retention_expired"] is False
    assert result["policy"]["retention_start"] == "2027-01-01T00:00:00+00:00"
    assert result["deletion_eligible"] is False

def test_retention_policy_rejects_actor_without_owner_and_write_authority(
    tmp_path, monkeypatch
):
    item = _item(
        tmp_path, monkeypatch,
        permissions={"read": ["owner-1"], "write": []},
    )
    before_audit = list_audit_events(item["data_id"])

    with pytest.raises(PermissionError):
        _policy(actor_id="attacker")

    with pytest.raises(PermissionError):
        _policy()

    result = evaluate_retention_eligibility(
        item["data_id"], evaluation_time="2099-01-01T00:00:00+00:00"
    )
    assert result["status"] == "no_retention_policy"
    assert list_audit_events(item["data_id"]) == before_audit


def test_create_retention_hold_rejects_actor_without_write_permission(
    tmp_path, monkeypatch
):
    item = _item(
        tmp_path, monkeypatch,
        permissions={"read": ["owner-1"], "write": []},
    )
    before_audit = list_audit_events(item["data_id"])

    with pytest.raises(PermissionError):
        create_retention_hold(
            item["data_id"], owner_id="owner-1", workspace_id="workspace-1",
            hold_type="legal", actor_id="owner-1", reason="unauthorized hold",
        )

    result = evaluate_retention_eligibility(
        item["data_id"], evaluation_time="2099-01-01T00:00:00+00:00"
    )
    assert result["active_holds"] == []
    assert list_audit_events(item["data_id"]) == before_audit


def test_release_retention_hold_rejects_actor_without_write_permission(
    tmp_path, monkeypatch
):
    item = _item(tmp_path, monkeypatch)
    hold = create_retention_hold(
        item["data_id"], owner_id="owner-1", workspace_id="workspace-1",
        hold_type="legal", actor_id="owner-1", reason="preserve data",
    )

    set_permissions(
        item["data_id"],
        {"read": ["owner-1"], "write": []},
        actor_id="owner-1",
    )
    before_audit = list_audit_events(item["data_id"])

    with pytest.raises(PermissionError):
        release_retention_hold(
            item["data_id"], hold["hold_id"],
            owner_id="owner-1", workspace_id="workspace-1",
            actor_id="owner-1", reason="unauthorized release",
        )

    result = evaluate_retention_eligibility(
        item["data_id"], evaluation_time="2099-01-01T00:00:00+00:00"
    )
    assert len(result["active_holds"]) == 1
    assert list_audit_events(item["data_id"]) == before_audit
