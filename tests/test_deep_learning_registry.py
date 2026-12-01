from pathlib import Path

from src.deep_learning.registry import DeepLearningRegistry
from src.deep_learning.storage import open_dataset_storage



def _make_candidate_model_for_approval(tmp_path, monkeypatch, suffix="APPROVAL"):
    from src.deep_learning import registry as registry_module
    from src.deep_learning import storage as storage_module

    storage_root = tmp_path / "model-approval-storage"
    monkeypatch.setattr(registry_module, "get_dataset_root", lambda: storage_root)
    monkeypatch.setattr(storage_module, "get_dataset_root", lambda: storage_root)
    registry = DeepLearningRegistry(tmp_path / ("model-approval-" + suffix + ".sqlite3"))
    dataset = registry.create_dataset(
        data_id="EVA-DATA-" + suffix, owner_id="alice", workspace_id="team-a",
        file_name="train.csv", file_path=str(tmp_path / "train.csv"),
        file_type=".csv", size_bytes=10, sha256="c" * 64,
        classification="internal",
    )
    job = registry.approve_dataset(
        dataset["dataset_id"], owner_id="alice", workspace_id="team-a",
        device="cpu", environment="local",
    )
    assert registry.claim_job(job["job_id"], owner_id="alice", workspace_id="team-a")
    model_id = "EVA-MODEL-" + ("B" if suffix == "APPROVAL" else "C") * 32
    relative = "processed/{}/{}_v1.json".format(dataset["dataset_id"], model_id)
    with open_dataset_storage() as storage:
        storage.ensure_directory_tree("processed/" + dataset["dataset_id"])
        storage.atomic_write(relative, b"candidate-model-artifact")
        artifact_identity, artifact_sha256 = storage.file_integrity(relative)
        artifact_path = str(storage.root / relative)
    registry.record_artifact_intent(
        job["job_id"], owner_id="alice", workspace_id="team-a",
        dataset_id=dataset["dataset_id"], model_id=model_id,
        version=1, artifact_path=artifact_path,
    )
    registry.record_artifact_identity(
        job["job_id"], owner_id="alice", workspace_id="team-a",
        dataset_id=dataset["dataset_id"], model_id=model_id,
        version=1, identity=artifact_identity,
        sha256=artifact_sha256,
    )
    registry.register_model_and_complete_job(
        job_id=job["job_id"], model_id=model_id, version=1,
        dataset_id=dataset["dataset_id"], data_id=dataset["data_id"],
        owner_id="alice", workspace_id="team-a", model_family="XGBoost",
        task_type="classification", artifact_path=artifact_path,
        metrics={"accuracy": 0.95}, preprocessing={},
        execution={"actual_device": "cpu"},
    )
    return registry, model_id, relative


def test_model_rollback_restores_verified_superseded_version_and_audits(tmp_path, monkeypatch):
    import pytest

    registry, model_id, _ = _make_candidate_model_for_approval(
        tmp_path, monkeypatch, suffix="ROLLBACK"
    )
    registry.approve_model(
        model_id, 1, owner_id="alice", workspace_id="team-a", approved_by="alice"
    )
    with registry.connect() as conn:
        current = conn.execute(
            "SELECT * FROM dl_models WHERE model_id=? AND version=1", (model_id,)
        ).fetchone()
        conn.execute(
            """INSERT INTO dl_models
               (model_id,version,dataset_id,data_id,owner_id,workspace_id,model_family,
                task_type,artifact_path,metrics_json,preprocessing_json,status,created_at,
                approved_by,approved_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (model_id, 2, current["dataset_id"], current["data_id"], "alice", "team-a",
             "XGBoost", "classification", current["artifact_path"], "{}", "{}",
             "approved", current["created_at"], "alice", current["approved_at"]),
        )
        conn.execute(
            "UPDATE dl_models SET status='superseded' WHERE model_id=? AND version=1",
            (model_id,),
        )

    with pytest.raises(PermissionError):
        registry.rollback_model(
            model_id, 1, owner_id="alice", workspace_id="team-a",
            actor_id="mallory", reason="Unauthorized rollback attempt",
        )

    restored = registry.rollback_model(
        model_id, 1, owner_id="alice", workspace_id="team-a",
        actor_id="alice", reason="Restore previous verified model",
    )
    assert restored["version"] == 1
    assert restored["status"] == "approved"
    versions = {m["version"]: m["status"] for m in registry.list_models(
        owner_id="alice", workspace_id="team-a"
    )}
    assert versions == {1: "approved", 2: "superseded"}
    events = registry.list_model_lifecycle_events(
        model_id, owner_id="alice", workspace_id="team-a"
    )
    assert [event["action"] for event in events] == [
        "approve", "rollback", "rollback_superseded"
    ]
    assert all(event["actor_id"] == "alice" for event in events)




def _supersede_rollback_target(registry, model_id):
    with registry.connect() as conn:
        current = conn.execute(
            "SELECT * FROM dl_models WHERE model_id=? AND version=1", (model_id,)
        ).fetchone()
        conn.execute(
            """INSERT INTO dl_models
               (model_id,version,dataset_id,data_id,owner_id,workspace_id,model_family,
                task_type,artifact_path,metrics_json,preprocessing_json,status,created_at,
                approved_by,approved_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (model_id, 2, current["dataset_id"], current["data_id"], "alice", "team-a",
             "XGBoost", "classification", current["artifact_path"], "{}", "{}",
             "approved", current["created_at"], "alice", current["approved_at"]),
        )
        conn.execute(
            "UPDATE dl_models SET status='superseded' WHERE model_id=? AND version=1",
            (model_id,),
        )


def test_model_rollback_rejects_in_place_artifact_tampering_without_state_change(
    tmp_path, monkeypatch
):
    import pytest
    from src.deep_learning.secure_fs import IdentityMismatchError

    registry, model_id, relative = _make_candidate_model_for_approval(
        tmp_path, monkeypatch, suffix="ROLLBACK_TAMPER"
    )
    registry.approve_model(
        model_id, 1, owner_id="alice", workspace_id="team-a", approved_by="alice"
    )
    _supersede_rollback_target(registry, model_id)
    with open_dataset_storage() as storage:
        target = storage.root / relative
        original_identity = storage.file_identity(relative)
    target.write_bytes(b"modified content, same path and inode")
    with open_dataset_storage() as storage:
        changed_identity = storage.file_identity(relative)
    assert changed_identity == original_identity

    with pytest.raises(IdentityMismatchError, match="content changed"):
        registry.rollback_model(
            model_id, 1, owner_id="alice", workspace_id="team-a",
            actor_id="alice", reason="Reject modified artifact",
        )
    versions = {m["version"]: m["status"] for m in registry.list_models(
        owner_id="alice", workspace_id="team-a"
    )}
    assert versions == {1: "superseded", 2: "approved"}
    assert [e["action"] for e in registry.list_model_lifecycle_events(
        model_id, owner_id="alice", workspace_id="team-a"
    )] == ["approve"]


def test_model_rollback_rejects_revoked_source_dataset(tmp_path, monkeypatch):
    import pytest

    registry, model_id, _ = _make_candidate_model_for_approval(
        tmp_path, monkeypatch, suffix="ROLLBACK_REVOKED"
    )
    registry.approve_model(
        model_id, 1, owner_id="alice", workspace_id="team-a", approved_by="alice"
    )
    _supersede_rollback_target(registry, model_id)
    with registry.connect() as conn:
        conn.execute(
            """UPDATE dl_datasets SET status='revoked'
               WHERE owner_id=? AND workspace_id=?""",
            ("alice", "team-a"),
        )

    with pytest.raises(ValueError, match="Source dataset is not approved"):
        registry.rollback_model(
            model_id, 1, owner_id="alice", workspace_id="team-a",
            actor_id="alice", reason="Dataset approval was revoked",
        )
    versions = {m["version"]: m["status"] for m in registry.list_models(
        owner_id="alice", workspace_id="team-a"
    )}
    assert versions == {1: "superseded", 2: "approved"}
    assert [e["action"] for e in registry.list_model_lifecycle_events(
        model_id, owner_id="alice", workspace_id="team-a"
    )] == ["approve"]


def test_model_rollback_rejects_missing_training_provenance(tmp_path, monkeypatch):
    import pytest

    registry, model_id, _ = _make_candidate_model_for_approval(
        tmp_path, monkeypatch, suffix="ROLLBACK_NO_PROVENANCE"
    )
    registry.approve_model(
        model_id, 1, owner_id="alice", workspace_id="team-a", approved_by="alice"
    )
    _supersede_rollback_target(registry, model_id)
    with registry.connect() as conn:
        conn.execute(
            """UPDATE dl_training_jobs SET metadata_json='{}'
               WHERE owner_id=? AND workspace_id=? AND status='completed'""",
            ("alice", "team-a"),
        )

    with pytest.raises(ValueError, match="Completed training provenance is missing"):
        registry.rollback_model(
            model_id, 1, owner_id="alice", workspace_id="team-a",
            actor_id="alice", reason="Missing provenance must block rollback",
        )
    versions = {m["version"]: m["status"] for m in registry.list_models(
        owner_id="alice", workspace_id="team-a"
    )}
    assert versions == {1: "superseded", 2: "approved"}
    assert [e["action"] for e in registry.list_model_lifecycle_events(
        model_id, owner_id="alice", workspace_id="team-a"
    )] == ["approve"]

def test_model_approval_requires_explicit_actor_and_records_approval(tmp_path, monkeypatch):
    import pytest

    registry, model_id, _ = _make_candidate_model_for_approval(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="approver identity"):
        registry.approve_model(
            model_id, 1, owner_id="alice", workspace_id="team-a", approved_by=" "
        )
    with pytest.raises(PermissionError, match="scoped dataset owner"):
        registry.approve_model(
            model_id, 1, owner_id="alice", workspace_id="team-a", approved_by="mallory"
        )
    approved = registry.approve_model(
        model_id, 1, owner_id="alice", workspace_id="team-a",
        approved_by="alice",
    )
    assert approved["status"] == "approved"
    assert approved["approved_by"] == "alice"
    assert approved["approved_at"]
    assert "artifact_path" not in approved
    events = registry.list_model_lifecycle_events(
        model_id, owner_id="alice", workspace_id="team-a"
    )
    assert len(events) == 1
    assert events[0]["action"] == "approve"
    assert events[0]["actor_id"] == "alice"
    assert events[0]["previous_status"] == "candidate"
    assert events[0]["new_status"] == "approved"


def test_model_approval_rejects_replaced_artifact(tmp_path, monkeypatch):
    import pytest

    registry, model_id, relative = _make_candidate_model_for_approval(
        tmp_path, monkeypatch, suffix="REPLACED"
    )
    with open_dataset_storage() as storage:
        storage.atomic_write(relative, b"tampered-model-artifact", replace=True)
    with pytest.raises(Exception, match="identity changed"):
        registry.approve_model(
            model_id, 1, owner_id="alice", workspace_id="team-a",
            approved_by="alice",
        )
    models = registry.list_models(owner_id="alice", workspace_id="team-a")
    assert len(models) == 1
    assert models[0]["status"] == "candidate"


def test_dataset_registry_persists_and_scopes_by_owner(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "dl.sqlite3")
    created = registry.create_dataset(
        data_id="EVA-DATA-1", owner_id="alice", workspace_id="team-a",
        file_name="defects.csv", file_path=str(tmp_path / "defects.csv"),
        file_type=".csv", size_bytes=20, sha256="a" * 64,
        classification="restricted",
    )
    assert created["status"] == "awaiting_training_approval"
    assert "file_path" not in created
    assert len(registry.list_datasets(owner_id="alice", workspace_id="team-a")) == 1
    assert registry.list_datasets(owner_id="bob", workspace_id="team-a") == []
    assert registry.get_dataset(created["dataset_id"], owner_id="bob", workspace_id="team-a") is None


def test_approval_queues_one_persistent_training_job(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "dl.sqlite3")
    dataset = registry.create_dataset(
        data_id="EVA-DATA-2", owner_id="alice", workspace_id="team-a",
        file_name="measurements.csv", file_path=str(tmp_path / "measurements.csv"),
        file_type=".csv", size_bytes=42, sha256="b" * 64,
        classification="internal",
    )
    first = registry.approve_dataset(
        dataset["dataset_id"], owner_id="alice", workspace_id="team-a",
        device="cpu", environment="local",
    )
    second = registry.approve_dataset(
        dataset["dataset_id"], owner_id="alice", workspace_id="team-a",
        device="cpu", environment="local",
    )
    assert first["job_id"] == second["job_id"]
    assert first["status"] == "queued"
    assert registry.get_job(first["job_id"], owner_id="alice", workspace_id="team-a")["stage"] == "queued_for_training_worker"
    assert registry.get_job(first["job_id"], owner_id="bob", workspace_id="team-a") is None


def test_unapproved_dataset_cannot_be_queued(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "dl.sqlite3")
    dataset = registry.create_dataset(
        data_id="EVA-DATA-3", owner_id="alice", workspace_id="team-a",
        file_name="labels.csv", file_path=str(tmp_path / "labels.csv"),
        file_type=".csv", size_bytes=12, sha256="c" * 64,
        classification="confidential",
    )
    # Queue creation is intentionally only exposed through approve_dataset;
    # a fresh dataset remains in the approval-pending state.
    assert registry.get_dataset(dataset["dataset_id"], owner_id="alice", workspace_id="team-a")["status"] == "awaiting_training_approval"


def test_prepared_dataset_can_be_queued_after_approval(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "dl.sqlite3")
    dataset = registry.create_dataset(
        data_id="EVA-DATA-PREPARED", owner_id="alice", workspace_id="team-a",
        file_name="inspection.csv", file_path=str(tmp_path / "inspection.csv"),
        file_type=".csv", size_bytes=24, sha256="d" * 64,
        classification="restricted",
    )
    registry.update_dataset_metadata(
        dataset["dataset_id"], owner_id="alice", workspace_id="team-a",
        updates={"preparation_status": "completed", "label_status": "not_reviewed"},
        status="prepared",
    )
    job = registry.approve_dataset(
        dataset["dataset_id"], owner_id="alice", workspace_id="team-a",
        device="cpu", environment="local",
    )
    assert job["status"] == "queued"
    assert registry.get_dataset(dataset["dataset_id"], owner_id="alice", workspace_id="team-a")["status"] == "approved"


def test_job_state_transitions_and_model_registration(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "dl.sqlite3")
    dataset = registry.create_dataset(
        data_id="EVA-DATA-WORKER", owner_id="alice", workspace_id="team-a",
        file_name="train.csv", file_path=str(tmp_path / "train.csv"),
        file_type=".csv", size_bytes=120, sha256="e" * 64,
        classification="restricted",
    )
    registry.update_dataset_metadata(
        dataset["dataset_id"], owner_id="alice", workspace_id="team-a",
        updates={"label_review": {"status": "verified"}}, status="reviewed",
    )
    job = registry.approve_dataset(
        dataset["dataset_id"], owner_id="alice", workspace_id="team-a",
        device="cpu", environment="local",
    )
    running = registry.update_job(
        job["job_id"], owner_id="alice", workspace_id="team-a",
        status="running", stage="training", progress=20,
    )
    assert running["status"] == "running"
    assert running["progress"] == 20
    model = registry.create_model(
        model_id="EVA-MODEL-TEST", version=1, dataset_id=dataset["dataset_id"],
        data_id="EVA-DATA-WORKER", owner_id="alice", workspace_id="team-a",
        model_family="XGBoost", task_type="classification",
        artifact_path=str(tmp_path / "model.json"), metrics={"accuracy": 0.9},
        preprocessing={"target_column": "label"}, status="candidate",
    )
    assert model["status"] == "candidate"
    assert "artifact_path" not in model
    listed = registry.list_models(owner_id="alice", workspace_id="team-a")
    assert len(listed) == 1
    assert listed[0]["metrics"]["accuracy"] == 0.9


def test_training_job_claim_is_atomic_and_only_succeeds_once(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "dl.sqlite3")
    dataset = registry.create_dataset(
        data_id="EVA-DATA-CLAIM", owner_id="alice", workspace_id="team-a",
        file_name="train.csv", file_path=str(tmp_path / "train.csv"),
        file_type=".csv", size_bytes=12, sha256="f" * 64,
        classification="restricted",
    )
    job = registry.approve_dataset(
        dataset["dataset_id"], owner_id="alice", workspace_id="team-a",
        device="cpu", environment="local",
    )
    assert registry.claim_job(job["job_id"], owner_id="alice", workspace_id="team-a") is True
    assert registry.claim_job(job["job_id"], owner_id="alice", workspace_id="team-a") is False
    assert registry.get_job(job["job_id"], owner_id="alice", workspace_id="team-a")["status"] == "running"


def test_local_worker_claims_only_one_training_job_at_a_time(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "dl.sqlite3")
    jobs = []
    for index in range(2):
        dataset = registry.create_dataset(
            data_id=f"EVA-DATA-SERIAL-{index}", owner_id="alice", workspace_id="team-a",
            file_name=f"train-{index}.csv", file_path=str(tmp_path / f"train-{index}.csv"),
            file_type=".csv", size_bytes=12, sha256=str(index) * 64,
            classification="restricted",
        )
        jobs.append(registry.approve_dataset(
            dataset["dataset_id"], owner_id="alice", workspace_id="team-a",
            device="cpu", environment="local",
        ))
    assert registry.claim_job(jobs[0]["job_id"], owner_id="alice", workspace_id="team-a") is True
    assert registry.claim_job(jobs[1]["job_id"], owner_id="alice", workspace_id="team-a") is False
    registry.update_job(
        jobs[0]["job_id"], owner_id="alice", workspace_id="team-a",
        status="completed", stage="completed", progress=100,
    )
    assert registry.claim_job(jobs[1]["job_id"], owner_id="alice", workspace_id="team-a") is True



def test_concurrent_claim_attempts_only_start_one_worker(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    registry = DeepLearningRegistry(tmp_path / "concurrent-claims.sqlite3")
    dataset = registry.create_dataset(
        data_id="EVA-DATA-CONCURRENT", owner_id="alice", workspace_id="team-a",
        file_name="train.csv", file_path=str(tmp_path / "train.csv"),
        file_type=".csv", size_bytes=12, sha256="1" * 64,
        classification="restricted",
    )
    job = registry.approve_dataset(
        dataset["dataset_id"], owner_id="alice", workspace_id="team-a",
        device="cpu", environment="local",
    )

    def attempt_claim(_):
        return registry.claim_job(
            job["job_id"], owner_id="alice", workspace_id="team-a"
        )

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(attempt_claim, range(12)))

    assert sum(results) == 1
    persisted = registry.get_job(
        job["job_id"], owner_id="alice", workspace_id="team-a"
    )
    assert persisted["status"] == "running"
    assert persisted["stage"] == "validating"


def test_job_state_machine_rejects_invalid_terminal_transitions(tmp_path):
    import pytest

    registry = DeepLearningRegistry(tmp_path / "job-state.sqlite3")
    dataset = registry.create_dataset(
        data_id="EVA-DATA-STATE", owner_id="alice", workspace_id="team-a",
        file_name="train.csv", file_path=str(tmp_path / "train.csv"),
        file_type=".csv", size_bytes=12, sha256="2" * 64,
        classification="restricted",
    )
    job = registry.approve_dataset(
        dataset["dataset_id"], owner_id="alice", workspace_id="team-a",
        device="cpu", environment="local",
    )

    with pytest.raises(ValueError, match="Invalid training job transition"):
        registry.update_job(
            job["job_id"], owner_id="alice", workspace_id="team-a",
            status="completed", stage="completed", progress=100,
        )

    assert registry.claim_job(
        job["job_id"], owner_id="alice", workspace_id="team-a"
    ) is True
    registry.update_job(
        job["job_id"], owner_id="alice", workspace_id="team-a",
        status="completed", stage="completed", progress=100,
    )

    with pytest.raises(ValueError, match="Invalid training job transition"):
        registry.update_job(
            job["job_id"], owner_id="alice", workspace_id="team-a",
            status="running", stage="training", progress=20,
        )

    assert registry.get_job(
        job["job_id"], owner_id="alice", workspace_id="team-a"
    )["status"] == "completed"


def test_job_updates_remain_scope_protected(tmp_path):
    import pytest

    registry = DeepLearningRegistry(tmp_path / "job-scope.sqlite3")
    dataset = registry.create_dataset(
        data_id="EVA-DATA-SCOPE", owner_id="alice", workspace_id="team-a",
        file_name="train.csv", file_path=str(tmp_path / "train.csv"),
        file_type=".csv", size_bytes=12, sha256="3" * 64,
        classification="restricted",
    )
    job = registry.approve_dataset(
        dataset["dataset_id"], owner_id="alice", workspace_id="team-a",
        device="cpu", environment="local",
    )

    with pytest.raises(KeyError, match="Training job not found"):
        registry.update_job(
            job["job_id"], owner_id="mallory", workspace_id="team-a",
            status="running", stage="training", progress=20,
        )

    assert registry.get_job(
        job["job_id"], owner_id="alice", workspace_id="team-a"
    )["status"] == "queued"


def test_local_worker_serializes_jobs_across_workspaces(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "cross-workspace-serial.sqlite3")
    jobs = []
    scopes = [("alice", "team-a"), ("bob", "team-b")]
    for index, (owner_id, workspace_id) in enumerate(scopes):
        dataset = registry.create_dataset(
            data_id=f"EVA-DATA-CROSS-SCOPE-{index}",
            owner_id=owner_id, workspace_id=workspace_id,
            file_name=f"synthetic-{index}.csv",
            file_path=str(tmp_path / f"synthetic-{index}.csv"),
            file_type=".csv", size_bytes=12, sha256=str(index + 5) * 64,
            classification="internal",
        )
        jobs.append(registry.approve_dataset(
            dataset["dataset_id"], owner_id=owner_id,
            workspace_id=workspace_id, device="cpu", environment="local",
        ))

    assert registry.claim_job(
        jobs[0]["job_id"], owner_id="alice", workspace_id="team-a"
    ) is True
    assert registry.claim_job(
        jobs[1]["job_id"], owner_id="bob", workspace_id="team-b"
    ) is False

    registry.update_job(
        jobs[0]["job_id"], owner_id="alice", workspace_id="team-a",
        status="completed", stage="completed", progress=100,
    )
    assert registry.claim_job(
        jobs[1]["job_id"], owner_id="bob", workspace_id="team-b"
    ) is True


def test_failed_job_is_terminal_and_cannot_be_reclaimed(tmp_path):
    import pytest

    registry = DeepLearningRegistry(tmp_path / "failed-terminal.sqlite3")
    dataset = registry.create_dataset(
        data_id="EVA-DATA-FAILED-TERMINAL",
        owner_id="alice", workspace_id="team-a",
        file_name="synthetic.csv",
        file_path=str(tmp_path / "synthetic.csv"),
        file_type=".csv", size_bytes=12, sha256="a" * 64,
        classification="internal",
    )
    job = registry.approve_dataset(
        dataset["dataset_id"], owner_id="alice",
        workspace_id="team-a", device="cpu", environment="local",
    )

    assert registry.claim_job(
        job["job_id"], owner_id="alice", workspace_id="team-a"
    ) is True

    registry.update_job(
        job["job_id"], owner_id="alice", workspace_id="team-a",
        status="failed", stage="failed", progress=0,
        error_code="RuntimeError",
        metadata={"failure_message": "synthetic failure"},
    )

    assert registry.claim_job(
        job["job_id"], owner_id="alice", workspace_id="team-a"
    ) is False

    for status in ("queued", "running", "completed"):
        with pytest.raises(ValueError, match="Invalid training job transition"):
            registry.update_job(
                job["job_id"], owner_id="alice", workspace_id="team-a",
                status=status, stage="retry", progress=10,
            )

    persisted = registry.get_job(
        job["job_id"], owner_id="alice", workspace_id="team-a"
    )
    assert persisted["status"] == "failed"
    assert persisted["error_code"] == "RuntimeError"


def test_new_job_can_be_queued_after_previous_job_failed(tmp_path):
    import json

    registry = DeepLearningRegistry(tmp_path / "failed-requeue.sqlite3")
    dataset = registry.create_dataset(
        data_id="EVA-DATA-FAILED-REQUEUE",
        owner_id="alice", workspace_id="team-a",
        file_name="synthetic.csv",
        file_path=str(tmp_path / "synthetic.csv"),
        file_type=".csv", size_bytes=12, sha256="b" * 64,
        classification="internal",
    )

    first = registry.approve_dataset(
        dataset["dataset_id"], owner_id="alice",
        workspace_id="team-a", device="cpu", environment="local",
    )
    assert registry.claim_job(
        first["job_id"], owner_id="alice", workspace_id="team-a"
    ) is True

    registry.update_job(
        first["job_id"], owner_id="alice", workspace_id="team-a",
        status="failed", stage="failed", progress=0,
        error_code="RuntimeError",
        metadata={"failure_message": "first attempt failed"},
    )

    second = registry.approve_dataset(
        dataset["dataset_id"], owner_id="alice",
        workspace_id="team-a", device="cpu", environment="local",
    )

    assert second["job_id"] != first["job_id"]
    assert second["status"] == "queued"

    old_job = registry.get_job(
        first["job_id"], owner_id="alice", workspace_id="team-a"
    )
    new_job = registry.get_job(
        second["job_id"], owner_id="alice", workspace_id="team-a"
    )

    assert old_job["status"] == "failed"
    assert new_job["status"] == "queued"

    with registry.connect() as conn:
        row = conn.execute(
            "SELECT metadata_json FROM dl_training_jobs WHERE job_id=?",
            (first["job_id"],),
        ).fetchone()

    assert json.loads(row["metadata_json"])["failure_message"] == "first attempt failed"


def test_registry_securely_creates_missing_parent_directories(tmp_path):
    database = tmp_path / "private" / "registry dir" / "registry.sqlite3"
    registry = DeepLearningRegistry(database)
    assert database.is_file()
    assert registry._storage.file_identity(database.name) == registry._db_identity


def test_registry_rejects_database_symlink(tmp_path):
    import os
    import pytest
    from src.deep_learning.secure_fs import SecureFilesystemError

    if os.name == "nt":
        pytest.skip("Symlink creation requires platform-specific Windows privileges.")

    target = tmp_path / "target.sqlite3"
    target.write_bytes(b"not a registry")
    database = tmp_path / "registry.sqlite3"
    database.symlink_to(target)

    with pytest.raises(SecureFilesystemError):
        DeepLearningRegistry(database)


def test_registry_detects_database_replacement_after_bootstrap(tmp_path):
    import os
    import pytest
    from src.deep_learning.secure_fs import SecureFilesystemError

    if os.name == "nt":
        pytest.skip("Symlink creation requires platform-specific Windows privileges.")

    database = tmp_path / "registry.sqlite3"
    registry = DeepLearningRegistry(database)
    database.unlink()
    target = tmp_path / "replacement.sqlite3"
    target.write_bytes(b"replacement")
    database.symlink_to(target)

    with pytest.raises(SecureFilesystemError):
        with registry.connect():
            pass


def test_registry_does_not_recreate_database_removed_after_bootstrap(tmp_path):
    import pytest
    from src.deep_learning.secure_fs import SecureFilesystemError

    database = tmp_path / "registry.sqlite3"
    registry = DeepLearningRegistry(database)
    database.unlink()

    with pytest.raises(SecureFilesystemError):
        with registry.connect():
            pass
    assert not database.exists()



def test_registry_close_releases_secure_storage_and_blocks_new_connections(tmp_path):
    import pytest
    from src.deep_learning.secure_fs import SecureFilesystemError

    registry = DeepLearningRegistry(tmp_path / "registry.sqlite3")
    registry.close()
    registry.close()
    with pytest.raises(SecureFilesystemError, match="Registry is closed"):
        with registry.connect():
            pass


def test_registry_context_manager_closes_secure_storage(tmp_path):
    import pytest
    from src.deep_learning.secure_fs import SecureFilesystemError

    database = tmp_path / "registry.sqlite3"
    with DeepLearningRegistry(database) as registry:
        with registry.connect() as connection:
            assert connection.execute("SELECT 1").fetchone()[0] == 1

    with pytest.raises(SecureFilesystemError, match="Registry is closed"):
        with registry.connect():
            pass


def test_registry_rejects_existing_database_with_broad_posix_permissions(tmp_path):
    import os
    import pytest
    from src.deep_learning.secure_fs import SecureFilesystemError

    if os.name != "posix":
        pytest.skip("POSIX file-mode validation test")

    database = tmp_path / "insecure-registry.sqlite3"
    database.write_bytes(b"")
    database.chmod(0o644)
    with pytest.raises(SecureFilesystemError, match="group or other-user access"):
        DeepLearningRegistry(database)


def test_registry_rejects_permissions_weakened_after_bootstrap(tmp_path):
    import os
    import pytest
    from src.deep_learning.secure_fs import SecureFilesystemError

    if os.name != "posix":
        pytest.skip("POSIX file-mode validation test")

    database = tmp_path / "registry-permission-change.sqlite3"
    registry = DeepLearningRegistry(database)
    try:
        database.chmod(0o644)
        with pytest.raises(
            SecureFilesystemError, match="group or other-user access"
        ):
            with registry.connect():
                pass
    finally:
        registry.close()


def test_registry_creates_database_with_private_posix_permissions(tmp_path):
    import os
    import pytest

    if os.name != "posix":
        pytest.skip("POSIX file-mode validation test")

    database = tmp_path / "private-registry.sqlite3"
    registry = DeepLearningRegistry(database)
    try:
        assert database.stat().st_mode & 0o077 == 0
    finally:
        registry.close()


def test_registry_rejects_wal_journal_mode(tmp_path):
    import sqlite3
    import pytest
    from src.deep_learning.secure_fs import SecureFilesystemError

    database = tmp_path / "registry-wal.sqlite3"
    registry = DeepLearningRegistry(database)
    try:
        with sqlite3.connect(database) as connection:
            mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        assert mode.lower() == "wal"

        with pytest.raises(
            SecureFilesystemError, match="requires SQLite DELETE journal mode"
        ):
            with registry.connect():
                pass
    finally:
        registry.close()


def test_registry_enforces_hardened_sqlite_connection_pragmas(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "hardened-pragmas.sqlite3")
    try:
        with registry.connect() as connection:
            assert connection.execute("PRAGMA trusted_schema").fetchone()[0] == 0
            assert connection.execute("PRAGMA secure_delete").fetchone()[0] == 1
            assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert connection.execute("PRAGMA temp_store").fetchone()[0] == 2

        # Connection-local security settings must be re-applied on every open.
        with registry.connect() as connection:
            assert connection.execute("PRAGMA trusted_schema").fetchone()[0] == 0
            assert connection.execute("PRAGMA secure_delete").fetchone()[0] == 1
            assert connection.execute("PRAGMA temp_store").fetchone()[0] == 2
    finally:
        registry.close()



def test_registry_rejects_database_with_foreign_application_id(tmp_path):
    import sqlite3
    import pytest
    from src.deep_learning.secure_fs import SecureFilesystemError

    database = tmp_path / "foreign-application.sqlite3"
    registry = DeepLearningRegistry(database)
    registry.close()

    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA application_id=12345")

    with pytest.raises(
        SecureFilesystemError, match="different application"
    ):
        DeepLearningRegistry(database)


def test_registry_rejects_unrecognized_existing_database_tables(tmp_path):
    import sqlite3
    import pytest
    from src.deep_learning.secure_fs import SecureFilesystemError

    database = tmp_path / "foreign-schema.sqlite3"
    registry = DeepLearningRegistry(database)
    registry.close()

    with sqlite3.connect(database) as connection:
        connection.execute("DROP TABLE dl_artifact_cleanup_claims")
        connection.execute("DROP TABLE dl_models")
        connection.execute("DROP TABLE dl_training_jobs")
        connection.execute("DROP TABLE dl_datasets")
        connection.execute("CREATE TABLE unrelated_application_data (value TEXT)")

    with pytest.raises(
        SecureFilesystemError, match="non-EVA tables"
    ):
        DeepLearningRegistry(database)



def test_registry_rejects_application_id_changed_after_bootstrap(tmp_path):
    import sqlite3
    import pytest
    from src.deep_learning.secure_fs import SecureFilesystemError

    database = tmp_path / "application-id-change.sqlite3"
    registry = DeepLearningRegistry(database)
    try:
        with sqlite3.connect(database) as connection:
            connection.execute("PRAGMA application_id=12345")

        with pytest.raises(
            SecureFilesystemError, match="application_id changed or is invalid"
        ):
            with registry.connect():
                pass
    finally:
        registry.close()


def test_registry_persists_its_application_id(tmp_path):
    import sqlite3

    database = tmp_path / "eva-application-id.sqlite3"
    registry = DeepLearningRegistry(database)
    try:
        with sqlite3.connect(database) as connection:
            application_id = connection.execute(
                "PRAGMA application_id"
            ).fetchone()[0]
        assert application_id == registry.SQLITE_APPLICATION_ID
    finally:
        registry.close()



def test_cleanup_pending_artifact_removes_exact_published_file(tmp_path, monkeypatch):
    import json

    from src.deep_learning.registry import DeepLearningRegistry
    from src.deep_learning.storage import open_dataset_storage

    data_root = tmp_path / "cleanup-datasets"
    data_root.mkdir(mode=0o700)
    monkeypatch.setenv("EVA_DL_DATASET_DIR", str(data_root))

    registry = DeepLearningRegistry(tmp_path / "cleanup-filesystem.sqlite3")
    dataset = registry.create_dataset(
        data_id="EVA-DATA-CLEANUP-FILESYSTEM",
        owner_id="alice",
        workspace_id="team-a",
        file_name="data.csv",
        file_path=str(data_root / "data.csv"),
        file_type=".csv",
        size_bytes=1,
        sha256="c" * 64,
        classification="internal",
    )
    job = registry.approve_dataset(
        dataset["dataset_id"],
        owner_id="alice",
        workspace_id="team-a",
        device="cpu",
        environment="local",
    )
    registry.claim_job(
        job["job_id"], owner_id="alice", workspace_id="team-a"
    )

    model_id = "EVA-MODEL-" + "A" * 32
    version = 1
    relative_path = (
        f"processed/{dataset['dataset_id']}/{model_id}_v{version}.json"
    )
    artifact_path = data_root / relative_path
    with open_dataset_storage() as storage:
        storage.ensure_directory_tree(f"processed/{dataset['dataset_id']}")
        storage.atomic_write(relative_path, b'{"temporary_model": true}')
        artifact_identity, artifact_sha256 = storage.file_integrity(relative_path)

    registry.record_artifact_intent(
        job["job_id"],
        owner_id="alice",
        workspace_id="team-a",
        dataset_id=dataset["dataset_id"],
        model_id=model_id,
        version=version,
        artifact_path=str(artifact_path),
    )
    registry.record_artifact_identity(
        job["job_id"],
        owner_id="alice",
        workspace_id="team-a",
        dataset_id=dataset["dataset_id"],
        model_id=model_id,
        version=version,
        identity=artifact_identity,
    )
    registry.update_job(
        job["job_id"],
        owner_id="alice",
        workspace_id="team-a",
        status="failed",
        stage="failed",
        progress=0,
        error_code="OSError",
        metadata={"artifact_cleanup": {"status": "pending"}},
    )

    registry.cleanup_pending_artifacts()

    assert not artifact_path.exists()
    with registry.connect() as conn:
        row = conn.execute(
            "SELECT metadata_json FROM dl_training_jobs WHERE job_id=?",
            (job["job_id"],),
        ).fetchone()
        claim = conn.execute(
            "SELECT status FROM dl_artifact_cleanup_claims WHERE model_id=? AND version=?",
            (model_id, version),
        ).fetchone()
    cleanup = json.loads(row["metadata_json"])["artifact_cleanup"]
    assert cleanup["status"] == "removed"
    assert claim["status"] == "removed"


def test_cleanup_pending_artifacts_retries_regular_failed_jobs(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "cleanup-retry.sqlite3")
    dataset = registry.create_dataset(
        data_id="EVA-DATA-CLEANUP-RETRY", owner_id="alice",
        workspace_id="team-a", file_name="data.csv",
        file_path=str(tmp_path / "data.csv"), file_type=".csv",
        size_bytes=1, sha256="a" * 64, classification="internal",
    )
    job = registry.approve_dataset(
        dataset["dataset_id"], owner_id="alice", workspace_id="team-a",
        device="cpu", environment="local",
    )
    registry.update_job(
        job["job_id"], owner_id="alice", workspace_id="team-a",
        status="running", stage="training", progress=20,
    )
    registry.update_job(
        job["job_id"], owner_id="alice", workspace_id="team-a",
        status="failed", stage="failed", progress=0,
        error_code="OSError",
        metadata={"artifact_cleanup": {"status": "pending"}},
    )

    calls = []
    registry.cleanup_failed_job_artifact = (
        lambda job_id, *, require_verified_recovery=False:
        calls.append((job_id, require_verified_recovery))
    )
    registry.cleanup_pending_artifacts()

    assert calls == [(job["job_id"], False)]


def test_cleanup_pending_artifacts_preserves_verified_recovery_gate(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "cleanup-recovery.sqlite3")
    dataset = registry.create_dataset(
        data_id="EVA-DATA-CLEANUP-RECOVERY", owner_id="alice",
        workspace_id="team-a", file_name="data.csv",
        file_path=str(tmp_path / "data.csv"), file_type=".csv",
        size_bytes=1, sha256="b" * 64, classification="internal",
    )
    job = registry.approve_dataset(
        dataset["dataset_id"], owner_id="alice", workspace_id="team-a",
        device="cpu", environment="local",
    )
    registry.update_job(
        job["job_id"], owner_id="alice", workspace_id="team-a",
        status="running", stage="training", progress=20,
    )
    registry.update_job(
        job["job_id"], owner_id="alice", workspace_id="team-a",
        status="failed", stage="failed", progress=0,
        error_code="WorkerProcessLost",
        metadata={
            "artifact_cleanup": {"status": "pending"},
            "recovery": {"reason": "verified_worker_process_not_alive"},
        },
    )

    calls = []
    registry.cleanup_failed_job_artifact = (
        lambda job_id, *, require_verified_recovery=False:
        calls.append((job_id, require_verified_recovery))
    )
    registry.cleanup_pending_artifacts()

    assert calls == [(job["job_id"], True)]

def test_model_registration_rolls_back_when_job_completion_fails(tmp_path, monkeypatch):
    import pytest
    from src.deep_learning import registry as registry_module
    from src.deep_learning import storage as storage_module

    storage_root = tmp_path / "dataset-storage"
    monkeypatch.setattr(registry_module, "get_dataset_root", lambda: storage_root)
    monkeypatch.setattr(storage_module, "get_dataset_root", lambda: storage_root)
    registry = DeepLearningRegistry(tmp_path / "atomic-finalize.sqlite3")
    dataset = registry.create_dataset(data_id="EVA-DATA-ATOMIC", owner_id="alice", workspace_id="team-a", file_name="train.csv", file_path=str(tmp_path / "train.csv"), file_type=".csv", size_bytes=10, sha256="a" * 64, classification="internal")
    job = registry.approve_dataset(dataset["dataset_id"], owner_id="alice", workspace_id="team-a", device="cpu", environment="local")
    assert registry.claim_job(job["job_id"], owner_id="alice", workspace_id="team-a")
    model_id = "EVA-MODEL-" + "F" * 32
    relative = "processed/{}/{}_v1.json".format(dataset["dataset_id"], model_id)
    with open_dataset_storage() as storage:
        storage.ensure_directory_tree("processed/" + dataset["dataset_id"])
        storage.atomic_write(relative, b"verified-model-artifact")
        artifact_identity, artifact_sha256 = storage.file_integrity(relative)
        artifact_path = str(storage.root / relative)
    registry.record_artifact_intent(job["job_id"], owner_id="alice", workspace_id="team-a", dataset_id=dataset["dataset_id"], model_id=model_id, version=1, artifact_path=artifact_path)
    registry.record_artifact_identity(job["job_id"], owner_id="alice", workspace_id="team-a", dataset_id=dataset["dataset_id"], model_id=model_id, version=1, identity=artifact_identity, sha256=artifact_sha256)
    with registry.connect() as conn:
        conn.execute("CREATE TRIGGER reject_completion BEFORE UPDATE OF status ON dl_training_jobs WHEN NEW.status='completed' BEGIN SELECT RAISE(ABORT, 'synthetic completion failure'); END")
    with pytest.raises(Exception, match="synthetic completion failure"):
        registry.register_model_and_complete_job(job_id=job["job_id"], model_id=model_id, version=1, dataset_id=dataset["dataset_id"], data_id=dataset["data_id"], owner_id="alice", workspace_id="team-a", model_family="XGBoost", task_type="classification", artifact_path=artifact_path, metrics={"accuracy": 0.9}, preprocessing={}, execution={"actual_device": "cpu"})
    assert registry.list_models(owner_id="alice", workspace_id="team-a") == []
    current = registry.get_job(job["job_id"], owner_id="alice", workspace_id="team-a")
    assert current["status"] == "running"


def test_model_registration_rejects_replaced_artifact_identity(tmp_path, monkeypatch):
    import pytest
    from src.deep_learning import registry as registry_module
    from src.deep_learning import storage as storage_module
    storage_root = tmp_path / "dataset-storage"
    monkeypatch.setattr(registry_module, "get_dataset_root", lambda: storage_root)
    monkeypatch.setattr(storage_module, "get_dataset_root", lambda: storage_root)
    registry = DeepLearningRegistry(tmp_path / "artifact-replacement.sqlite3")
    dataset = registry.create_dataset(data_id="EVA-DATA-REPLACED", owner_id="alice", workspace_id="team-a", file_name="train.csv", file_path=str(tmp_path / "train.csv"), file_type=".csv", size_bytes=10, sha256="b" * 64, classification="internal")
    job = registry.approve_dataset(dataset["dataset_id"], owner_id="alice", workspace_id="team-a", device="cpu", environment="local")
    assert registry.claim_job(job["job_id"], owner_id="alice", workspace_id="team-a")
    model_id = "EVA-MODEL-" + "A" * 32
    relative = "processed/{}/{}_v1.json".format(dataset["dataset_id"], model_id)
    with open_dataset_storage() as storage:
        storage.ensure_directory_tree("processed/" + dataset["dataset_id"])
        storage.atomic_write(relative, b"original-artifact")
        original_identity, original_sha256 = storage.file_integrity(relative)
        artifact_path = str(storage.root / relative)
    registry.record_artifact_intent(job["job_id"], owner_id="alice", workspace_id="team-a", dataset_id=dataset["dataset_id"], model_id=model_id, version=1, artifact_path=artifact_path)
    registry.record_artifact_identity(job["job_id"], owner_id="alice", workspace_id="team-a", dataset_id=dataset["dataset_id"], model_id=model_id, version=1, identity=original_identity, sha256=original_sha256)
    with open_dataset_storage() as storage:
        storage.atomic_write(relative, b"replacement-artifact", replace=True)
    with pytest.raises(Exception, match="identity changed"):
        registry.register_model_and_complete_job(job_id=job["job_id"], model_id=model_id, version=1, dataset_id=dataset["dataset_id"], data_id=dataset["data_id"], owner_id="alice", workspace_id="team-a", model_family="XGBoost", task_type="classification", artifact_path=artifact_path, metrics={"accuracy": 0.9}, preprocessing={}, execution={"actual_device": "cpu"})
    assert registry.list_models(owner_id="alice", workspace_id="team-a") == []

def test_create_model_cannot_bypass_explicit_approval(tmp_path):
    import pytest

    registry = DeepLearningRegistry(tmp_path / "no-direct-approval.sqlite3")
    with pytest.raises(ValueError, match="registered as candidates"):
        registry.create_model(
            model_id="EVA-MODEL-" + "B" * 32,
            version=1,
            dataset_id="EVA-DSET-" + "C" * 32,
            data_id="EVA-DATA-DIRECT-APPROVAL",
            owner_id="alice",
            workspace_id="team-a",
            model_family="XGBoost",
            task_type="classification",
            artifact_path=str(tmp_path / "unverified.json"),
            metrics={},
            preprocessing={},
            status="approved",
        )

def test_approving_new_version_supersedes_previous_approved_version(tmp_path, monkeypatch):
    registry, model_id, _ = _make_candidate_model_for_approval(
        tmp_path, monkeypatch, suffix="VERSION2"
    )
    with registry.connect() as conn:
        conn.execute(
            "INSERT INTO dl_models "
            "(model_id,version,dataset_id,data_id,owner_id,workspace_id,"
            "model_family,task_type,artifact_path,metrics_json,"
            "preprocessing_json,status,created_at,approved_by,approved_at) "
            "SELECT model_id,0,dataset_id,data_id,owner_id,workspace_id,"
            "model_family,task_type,artifact_path,metrics_json,"
            "preprocessing_json,'approved',created_at,'alice',created_at "
            "FROM dl_models WHERE model_id=? AND version=1",
            (model_id,),
        )
    approved = registry.approve_model(
        model_id, 1, owner_id="alice", workspace_id="team-a", approved_by="alice"
    )
    assert approved["status"] == "approved"
    versions = {m["version"]: m["status"] for m in registry.list_models(
        owner_id="alice", workspace_id="team-a"
    )}
    assert versions == {0: "superseded", 1: "approved"}


def test_model_lifecycle_history_isolated_by_owner_and_workspace(tmp_path, monkeypatch):
    registry, model_id, _ = _make_candidate_model_for_approval(
        tmp_path, monkeypatch, suffix="HISTORY_SCOPE"
    )
    registry.approve_model(
        model_id, 1, owner_id="alice", workspace_id="team-a",
        approved_by="alice",
    )

    owner_events = registry.list_model_lifecycle_events(
        model_id, owner_id="mallory", workspace_id="team-a",
    )
    workspace_events = registry.list_model_lifecycle_events(
        model_id, owner_id="alice", workspace_id="team-b",
    )
    scoped_events = registry.list_model_lifecycle_events(
        model_id, owner_id="alice", workspace_id="team-a",
    )

    assert owner_events == []
    assert workspace_events == []
    assert len(scoped_events) == 1
    assert scoped_events[0]["actor_id"] == "alice"
    assert scoped_events[0]["action"] == "approve"



def test_agent_job_registry_persists_private_job_state_across_instances(tmp_path):
    db_path = tmp_path / "agent-jobs.sqlite3"
    first = DeepLearningRegistry(db_path)
    first.create_agent_job("agent-job-001", "Inspect the local CAD project", str(tmp_path))
    first.update_agent_job(
        "agent-job-001", status="waiting_approval",
        pending=[{"tool": "terminal", "summary": "Run tests", "action": "pytest -q"}],
        counts={"ActionEvent": 1}, log=["Approval requested"],
    )
    first.close()

    second = DeepLearningRegistry(db_path)
    job = second.get_agent_job("agent-job-001")
    assert job["task"] == "Inspect the local CAD project"
    assert job["workspace"] == str(tmp_path)
    assert job["status"] == "waiting_approval"
    assert job["pending"] == [
        {"tool": "terminal", "summary": "Run tests", "action": "pytest -q"}
    ]
    assert job["counts"] == {"ActionEvent": 1}
    assert job["log"] == ["Approval requested"]
    second.close()


def test_agent_job_restart_recovery_fails_closed_on_pending_approval(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "agent-recovery.sqlite3")
    registry.create_agent_job("agent-job-002", "Review source", str(tmp_path))
    registry.update_agent_job(
        "agent-job-002", status="waiting_approval",
        pending=[{"tool": "terminal", "summary": "Delete files", "action": "rm -rf"}],
    )
    assert registry.recover_interrupted_agent_jobs() == 1
    recovered = registry.get_agent_job("agent-job-002")
    assert recovered["status"] == "interrupted"
    assert recovered["pending"] == []
    assert recovered["approved"] is False
    assert recovered["error_code"] == "service_restart"
    registry.close()


def test_agent_job_registry_rejects_invalid_status_and_unbounded_payloads(tmp_path):
    import pytest

    registry = DeepLearningRegistry(tmp_path / "agent-validation.sqlite3")
    registry.create_agent_job("agent-job-003", "Task", str(tmp_path))
    with pytest.raises(ValueError, match="Invalid agent job status"):
        registry.update_agent_job("agent-job-003", status="approved_without_user")
    with pytest.raises(ValueError, match="Invalid pending agent actions"):
        registry.update_agent_job(
            "agent-job-003", status="waiting_approval",
            pending=[{} for _ in range(101)],
        )
    registry.close()



def test_agent_job_registry_prunes_oldest_terminal_records_at_capacity(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "agent-retention.sqlite3")
    for index in range(100):
        registry.create_agent_job(
            f"agent-job-{index:03d}", "Task", str(tmp_path)
        )
    registry.update_agent_job("agent-job-000", status="done")
    registry.create_agent_job("agent-job-new", "New task", str(tmp_path))
    assert registry.get_agent_job("agent-job-000") is None
    assert registry.get_agent_job("agent-job-new")["status"] == "running"
    with registry.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_jobs").fetchone()[0] == 100
    registry.close()
