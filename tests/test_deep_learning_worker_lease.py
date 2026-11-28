from __future__ import annotations

import json
import os
import socket
import sqlite3
from pathlib import Path

import src.deep_learning.registry as registry_module
from src.deep_learning.registry import DeepLearningRegistry


def _running_job(tmp_path: Path) -> tuple[DeepLearningRegistry, dict, dict]:
    registry = DeepLearningRegistry(tmp_path / "registry.sqlite3")
    dataset = registry.create_dataset(
        data_id=f"DATA-{os.urandom(4).hex()}",
        owner_id="owner",
        workspace_id="workspace",
        file_name="synthetic.csv",
        file_path=str(tmp_path / "synthetic.csv"),
        file_type="csv",
        size_bytes=1,
        sha256="a" * 64,
        classification="internal",
    )
    job = registry.approve_dataset(
        dataset["dataset_id"],
        owner_id="owner",
        workspace_id="workspace",
        device="cpu",
    )
    assert registry.claim_job(
        job["job_id"], owner_id="owner", workspace_id="workspace"
    )
    return registry, dataset, job


def _make_heartbeat_stale(registry: DeepLearningRegistry, job_id: str) -> None:
    with registry.connect() as conn:
        conn.execute(
            "UPDATE dl_training_jobs SET heartbeat_at=? WHERE job_id=?",
            ("2000-01-01T00:00:00+00:00", job_id),
        )


def test_claim_records_unique_worker_lease_and_heartbeat_is_token_guarded(tmp_path):
    registry, _dataset, job = _running_job(tmp_path)
    lease = registry.get_worker_lease(job["job_id"])

    assert lease["worker_token"]
    assert lease["worker_hostname"] == socket.gethostname()
    assert lease["worker_pid"] == os.getpid()
    assert lease["heartbeat_at"]
    assert registry.heartbeat_job(
        job["job_id"], worker_token=lease["worker_token"]
    )
    assert not registry.heartbeat_job(job["job_id"], worker_token="wrong-token")


def test_recovery_does_not_fail_a_live_worker_even_with_stale_heartbeat(
    tmp_path, monkeypatch
):
    registry, _dataset, job = _running_job(tmp_path)
    _make_heartbeat_stale(registry, job["job_id"])
    monkeypatch.setattr(registry_module, "_is_recorded_process_alive", lambda *_: True)

    assert registry.recover_stale_jobs(stale_after_seconds=1) == []
    current = registry.get_job(
        job["job_id"], owner_id="owner", workspace_id="workspace"
    )
    assert current["status"] == "running"


def test_recovery_marks_only_verified_dead_worker_failed(tmp_path, monkeypatch):
    registry, _dataset, job = _running_job(tmp_path)
    _make_heartbeat_stale(registry, job["job_id"])
    monkeypatch.setattr(registry_module, "_is_recorded_process_alive", lambda *_: False)

    assert registry.recover_stale_jobs(stale_after_seconds=1) == [job["job_id"]]
    current = registry.get_job(
        job["job_id"], owner_id="owner", workspace_id="workspace"
    )
    assert current["status"] == "failed"
    assert current["error_code"] == "WorkerProcessLost"
    with registry.connect() as conn:
        row = conn.execute(
            "SELECT metadata_json FROM dl_training_jobs WHERE job_id=?",
            (job["job_id"],),
        ).fetchone()
    metadata = json.loads(row["metadata_json"])
    assert metadata["recovery"]["reason"] == "verified_worker_process_not_alive"
    assert registry.recover_stale_jobs(stale_after_seconds=1) == []



def test_recovery_keeps_job_running_when_process_liveness_is_unknown(
    tmp_path, monkeypatch
):
    registry, _dataset, job = _running_job(tmp_path)
    _make_heartbeat_stale(registry, job["job_id"])
    monkeypatch.setattr(
        registry_module, "_is_recorded_process_alive", lambda *_: None
    )

    assert registry.recover_stale_jobs(stale_after_seconds=1) == []
    current = registry.get_job(
        job["job_id"], owner_id="owner", workspace_id="workspace"
    )
    assert current["status"] == "running"
    assert current["error_code"] is None


def test_recovery_skips_other_hosts_and_jobs_without_process_identity(
    tmp_path, monkeypatch
):
    registry, _dataset, job = _running_job(tmp_path)
    _make_heartbeat_stale(registry, job["job_id"])
    with registry.connect() as conn:
        conn.execute(
            "UPDATE dl_training_jobs SET worker_hostname=?,worker_process_started_at=NULL "
            "WHERE job_id=?",
            ("another-host", job["job_id"]),
        )
    monkeypatch.setattr(registry_module, "_is_recorded_process_alive", lambda *_: False)

    assert registry.recover_stale_jobs(stale_after_seconds=1) == []
    current = registry.get_job(
        job["job_id"], owner_id="owner", workspace_id="workspace"
    )
    assert current["status"] == "running"


def test_legacy_registry_schema_gets_additive_lease_migration(tmp_path):
    db_path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """CREATE TABLE dl_training_jobs (
                job_id TEXT PRIMARY KEY, dataset_id TEXT NOT NULL,
                data_id TEXT NOT NULL, owner_id TEXT NOT NULL,
                workspace_id TEXT NOT NULL, status TEXT NOT NULL,
                stage TEXT NOT NULL, progress REAL NOT NULL DEFAULT 0,
                selected_device TEXT NOT NULL, execution_environment TEXT NOT NULL,
                error_code TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                metadata_json TEXT NOT NULL DEFAULT '{}'
            )"""
        )

    # The legacy fixture represents an existing private Registry database.
    # Keep its permissions compatible with the Registry's fail-closed policy.
    if os.name != "nt":
        db_path.chmod(0o600)

    DeepLearningRegistry(db_path)
    with sqlite3.connect(db_path) as conn:
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(dl_training_jobs)")
        }

    assert {
        "worker_token",
        "worker_hostname",
        "worker_pid",
        "worker_process_started_at",
        "heartbeat_at",
    }.issubset(columns)


def test_public_job_payload_does_not_expose_worker_lease_token(tmp_path):
    registry, _dataset, job = _running_job(tmp_path)
    public_job = registry.get_job(
        job["job_id"], owner_id="owner", workspace_id="workspace"
    )
    assert public_job is not None
    assert "worker_token" not in public_job
    assert "worker_pid" not in public_job
    assert "worker_process_started_at" not in public_job
    repeated_approval = registry.approve_dataset(
        job["dataset_id"], owner_id="owner", workspace_id="workspace", device="cpu"
    )
    assert "worker_token" not in repeated_approval

def test_recovery_cleans_only_the_orphan_artifact_for_the_dead_job(
    tmp_path, monkeypatch
):
    registry, dataset, job = _running_job(tmp_path)
    _make_heartbeat_stale(registry, job["job_id"])
    monkeypatch.setattr(
        registry_module, "_is_recorded_process_alive", lambda *_: False
    )

    data_root = tmp_path / "dataset-root"
    monkeypatch.setenv("EVA_DL_DATASET_DIR", str(data_root))
    from src.deep_learning.storage import open_dataset_storage

    model_id = "EVA-MODEL-" + "A" * 32
    relative_artifact = (
        f"processed/{dataset['dataset_id']}/{model_id}_v1.json"
    )
    artifact_dir = data_root / "processed" / dataset["dataset_id"]
    artifact = artifact_dir / f"{model_id}_v1.json"

    with open_dataset_storage() as storage:
        storage.ensure_directory_tree(f"processed/{dataset['dataset_id']}")

    registry.record_artifact_intent(
        job["job_id"],
        owner_id="owner",
        workspace_id="workspace",
        dataset_id=dataset["dataset_id"],
        model_id=model_id,
        version=1,
        artifact_path=str(artifact),
    )

    with open_dataset_storage() as storage:
        storage.atomic_write(relative_artifact, b'{"synthetic": true}')
        identity = storage.file_identity(relative_artifact)
    registry.record_artifact_identity(
        job["job_id"],
        owner_id="owner",
        workspace_id="workspace",
        dataset_id=dataset["dataset_id"],
        model_id=model_id,
        version=1,
        identity=identity,
    )

    assert artifact.exists()
    assert registry.recover_stale_jobs(stale_after_seconds=1) == [job["job_id"]]
    assert not artifact.exists()

    recovered = registry.get_job(
        job["job_id"], owner_id="owner", workspace_id="workspace"
    )
    with registry.connect() as conn:
        row = conn.execute(
            "SELECT metadata_json FROM dl_training_jobs WHERE job_id=?",
            (job["job_id"],),
        ).fetchone()
    metadata = json.loads(row["metadata_json"])
    assert recovered["status"] == "failed"
    assert metadata["artifact_cleanup"]["status"] in {
        "removed", "removed_or_missing"
    }

    # A repeated recovery call is harmless and does not change the outcome.
    assert registry.recover_stale_jobs(stale_after_seconds=1) == []
    assert not artifact.exists()


def test_recovery_never_deletes_a_registered_model_artifact(
    tmp_path, monkeypatch
):
    from src.deep_learning.storage import open_dataset_storage

    registry, dataset, job = _running_job(tmp_path)
    _make_heartbeat_stale(registry, job["job_id"])
    monkeypatch.setattr(
        registry_module, "_is_recorded_process_alive", lambda *_: False
    )

    data_root = tmp_path / "dataset-root"
    monkeypatch.setenv("EVA_DL_DATASET_DIR", str(data_root))
    model_id = "EVA-MODEL-" + "B" * 32
    relative_artifact = (
        f"processed/{dataset['dataset_id']}/{model_id}_v1.json"
    )
    artifact_dir = data_root / "processed" / dataset["dataset_id"]
    artifact = artifact_dir / f"{model_id}_v1.json"

    with open_dataset_storage() as storage:
        storage.ensure_directory_tree(f"processed/{dataset['dataset_id']}")

    registry.record_artifact_intent(
        job["job_id"],
        owner_id="owner",
        workspace_id="workspace",
        dataset_id=dataset["dataset_id"],
        model_id=model_id,
        version=1,
        artifact_path=str(artifact),
    )

    with open_dataset_storage() as storage:
        storage.atomic_write(relative_artifact, b'{"registered": true}')
        identity = storage.file_identity(relative_artifact)
    registry.record_artifact_identity(
        job["job_id"],
        owner_id="owner",
        workspace_id="workspace",
        dataset_id=dataset["dataset_id"],
        model_id=model_id,
        version=1,
        identity=identity,
    )
    registry.create_model(
        model_id=model_id,
        version=1,
        dataset_id=dataset["dataset_id"],
        data_id=dataset["data_id"],
        owner_id="owner",
        workspace_id="workspace",
        model_family="synthetic",
        task_type="classification",
        artifact_path=str(artifact),
        metrics={"accuracy": 1.0},
        preprocessing={},
    )

    assert registry.recover_stale_jobs(stale_after_seconds=1) == [job["job_id"]]
    assert artifact.exists()

    with registry.connect() as conn:
        row = conn.execute(
            "SELECT metadata_json FROM dl_training_jobs WHERE job_id=?",
            (job["job_id"],),
        ).fetchone()
    metadata = json.loads(row["metadata_json"])
    assert metadata["artifact_cleanup"]["status"] == "skipped_registered"


def test_unsafe_path_entry_detects_junction(tmp_path, monkeypatch):
    path = tmp_path / "junction-entry"

    monkeypatch.setattr(Path, "is_symlink", lambda self: False)

    def fake_is_junction(self):
        return self == path

    monkeypatch.setattr(
        Path, "is_junction", fake_is_junction, raising=False
    )

    assert registry_module._is_unsafe_path_entry(path)


def test_unsafe_path_entry_fails_closed_on_check_error(
    tmp_path, monkeypatch
):
    path = tmp_path / "uncheckable-entry"

    def raise_permission_error(self):
        raise PermissionError("synthetic access denied")

    monkeypatch.setattr(Path, "is_symlink", raise_permission_error)

    assert registry_module._is_unsafe_path_entry(path)


import pytest


def test_cleanup_blocks_real_windows_junction_without_deleting_target(
    tmp_path, monkeypatch
):
    if os.name != "nt":
        pytest.skip("Real Windows junction test")

    registry, dataset, job = _running_job(tmp_path)

    data_root = tmp_path / "dataset-root"
    monkeypatch.setenv("EVA_DL_DATASET_DIR", str(data_root))

    processed_dir = data_root / "processed"
    dataset_dir = processed_dir / dataset["dataset_id"]
    processed_dir.mkdir(parents=True)
    dataset_dir.mkdir()

    model_id = "EVA-MODEL-" + "C" * 32
    artifact_name = f"{model_id}_v1.json"
    artifact = dataset_dir / artifact_name

    registry.record_artifact_intent(
        job["job_id"],
        owner_id="owner",
        workspace_id="workspace",
        dataset_id=dataset["dataset_id"],
        model_id=model_id,
        version=1,
        artifact_path=str(artifact),
    )

    # Replace the permitted dataset directory with a real junction.
    dataset_dir.rmdir()

    external_dir = tmp_path / "external-target"
    external_dir.mkdir()
    external_artifact = external_dir / artifact_name
    external_artifact.write_text(
        '{"must_not_be_deleted": true}', encoding="utf-8"
    )

    import subprocess

    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(dataset_dir), str(external_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert registry_module._is_unsafe_path_entry(dataset_dir)

    # Mark the job failed and cleanup pending, preserving the recorded intent.
    with registry.connect() as conn:
        row = conn.execute(
            "SELECT metadata_json FROM dl_training_jobs WHERE job_id=?",
            (job["job_id"],),
        ).fetchone()
        metadata = json.loads(row["metadata_json"] or "{}")
        metadata["artifact_cleanup"] = {"status": "pending"}
        conn.execute(
            """UPDATE dl_training_jobs
               SET status='failed', error_code='SyntheticFailure',
                   metadata_json=?
               WHERE job_id=?""",
            (json.dumps(metadata, sort_keys=True), job["job_id"]),
        )

    cleanup_result = registry.cleanup_failed_job_artifact(job["job_id"])

    assert cleanup_result == "blocked_unsafe_path"
    assert external_artifact.exists()
    assert external_artifact.read_text(encoding="utf-8") == (
        '{"must_not_be_deleted": true}'
    )


def test_recovery_preserves_artifact_without_recorded_file_identity(
    tmp_path, monkeypatch
):
    from src.deep_learning.storage import open_dataset_storage

    registry, dataset, job = _running_job(tmp_path)
    _make_heartbeat_stale(registry, job["job_id"])
    monkeypatch.setattr(
        registry_module, "_is_recorded_process_alive", lambda *_: False
    )
    data_root = tmp_path / "dataset-root"
    monkeypatch.setenv("EVA_DL_DATASET_DIR", str(data_root))

    model_id = "EVA-MODEL-" + "D" * 32
    relative_artifact = (
        f"processed/{dataset['dataset_id']}/{model_id}_v1.json"
    )
    artifact = data_root / relative_artifact

    with open_dataset_storage() as storage:
        storage.ensure_directory_tree(f"processed/{dataset['dataset_id']}")
    registry.record_artifact_intent(
        job["job_id"],
        owner_id="owner",
        workspace_id="workspace",
        dataset_id=dataset["dataset_id"],
        model_id=model_id,
        version=1,
        artifact_path=str(artifact),
    )
    with open_dataset_storage() as storage:
        storage.atomic_write(relative_artifact, b'{"unverified": true}')

    assert registry.recover_stale_jobs(stale_after_seconds=1) == [job["job_id"]]
    assert artifact.exists()
    with registry.connect() as conn:
        row = conn.execute(
            "SELECT metadata_json FROM dl_training_jobs WHERE job_id=?",
            (job["job_id"],),
        ).fetchone()
    metadata = json.loads(row["metadata_json"])
    assert metadata["artifact_cleanup"]["status"] == "blocked_missing_identity"


def test_recovery_does_not_delete_replacement_artifact_identity(
    tmp_path, monkeypatch
):
    from src.deep_learning.storage import open_dataset_storage

    registry, dataset, job = _running_job(tmp_path)
    _make_heartbeat_stale(registry, job["job_id"])
    monkeypatch.setattr(
        registry_module, "_is_recorded_process_alive", lambda *_: False
    )
    data_root = tmp_path / "dataset-root"
    monkeypatch.setenv("EVA_DL_DATASET_DIR", str(data_root))

    model_id = "EVA-MODEL-" + "E" * 32
    relative_artifact = (
        f"processed/{dataset['dataset_id']}/{model_id}_v1.json"
    )
    artifact = data_root / relative_artifact

    with open_dataset_storage() as storage:
        storage.ensure_directory_tree(f"processed/{dataset['dataset_id']}")
    registry.record_artifact_intent(
        job["job_id"],
        owner_id="owner",
        workspace_id="workspace",
        dataset_id=dataset["dataset_id"],
        model_id=model_id,
        version=1,
        artifact_path=str(artifact),
    )
    with open_dataset_storage() as storage:
        storage.atomic_write(relative_artifact, b'{"original": true}')
        original_identity = storage.file_identity(relative_artifact)
    registry.record_artifact_identity(
        job["job_id"],
        owner_id="owner",
        workspace_id="workspace",
        dataset_id=dataset["dataset_id"],
        model_id=model_id,
        version=1,
        identity=original_identity,
    )

    with open_dataset_storage() as storage:
        storage.atomic_write(
            relative_artifact,
            b'{"replacement": true}',
            replace=True,
        )

    assert registry.recover_stale_jobs(stale_after_seconds=1) == [job["job_id"]]
    assert artifact.read_bytes() == b'{"replacement": true}'
    with registry.connect() as conn:
        row = conn.execute(
            "SELECT metadata_json FROM dl_training_jobs WHERE job_id=?",
            (job["job_id"],),
        ).fetchone()
    metadata = json.loads(row["metadata_json"])
    assert metadata["artifact_cleanup"]["status"] == "blocked_identity_mismatch"

def test_recovery_skips_malformed_process_identity_without_crashing(tmp_path):
    registry, _dataset, job = _running_job(tmp_path)
    _make_heartbeat_stale(registry, job["job_id"])
    with registry.connect() as conn:
        conn.execute(
            "UPDATE dl_training_jobs SET worker_pid=?, worker_process_started_at=? WHERE job_id=?",
            ("not-a-pid", "not-a-start-time", job["job_id"]),
        )

    assert registry.recover_stale_jobs(stale_after_seconds=1) == []
    current = registry.get_job(
        job["job_id"], owner_id="owner", workspace_id="workspace"
    )
    assert current["status"] == "running"


def test_process_liveness_rejects_invalid_pid_and_non_finite_start_time():
    assert registry_module._is_recorded_process_alive(0, 1.0) is None
    assert registry_module._is_recorded_process_alive(-1, 1.0) is None
    assert registry_module._is_recorded_process_alive(os.getpid(), float("nan")) is None
    assert registry_module._is_recorded_process_alive(os.getpid(), float("inf")) is None

