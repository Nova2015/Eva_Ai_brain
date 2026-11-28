"""API storage helpers must read only through the secure backend."""

import json

from src.deep_learning.api import _read_dataset_bytes, _read_prepared_data
from src.deep_learning.storage import open_dataset_storage


def test_api_reads_uploaded_dataset_through_secure_storage(tmp_path, monkeypatch):
    root = tmp_path / "datasets"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("EVA_DL_DATASET_DIR", str(root))
    payload = b"part,diameter\nA-1,12.5\n"

    with open_dataset_storage() as storage:
        storage.atomic_write("source.csv", payload)

    assert _read_dataset_bytes(str(root / "source.csv")) == payload


def test_api_reads_prepared_json_through_secure_storage(tmp_path, monkeypatch):
    root = tmp_path / "datasets"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("EVA_DL_DATASET_DIR", str(root))
    prepared = {
        "source_sha256": "a" * 64,
        "tables": [[["part", "defect"], ["A-1", "no"]]],
    }

    with open_dataset_storage() as storage:
        storage.ensure_directory_tree("processed/EVA-DSET-" + "A" * 32)
        storage.atomic_write(
            "processed/EVA-DSET-" + "A" * 32 + "/prepared.json",
            json.dumps(prepared).encode("utf-8"),
        )

    assert _read_prepared_data("EVA-DSET-" + "A" * 32) == prepared


def test_upload_endpoint_stores_bytes_securely_and_registers_governance(
    tmp_path,
    monkeypatch,
):
    import asyncio
    import hashlib

    from src.deep_learning import api
    from src.deep_learning.registry import DeepLearningRegistry
    from src.data_governance import get_record

    data_root = tmp_path / "datasets"
    data_root.mkdir(mode=0o700)
    monkeypatch.setenv("EVA_DL_DATASET_DIR", str(data_root))
    monkeypatch.setenv(
        "EVA_DATA_GOVERNANCE_DB",
        str(tmp_path / "governance.sqlite3"),
    )
    test_registry = DeepLearningRegistry(tmp_path / "registry.sqlite3")
    monkeypatch.setattr(api, "registry", test_registry)

    payload = b"part,diameter\nA-1,12.5\nA-2,13.0\n"

    class FakeUpload:
        filename = "parts.csv"

        async def read(self, limit):
            assert limit == api.MAX_UPLOAD_BYTES + 1
            return payload

    router = api.build_router(lambda: "alice")
    route = next(
        item for item in router.routes
        if item.path == "/training/datasets" and "POST" in item.methods
    )
    response = asyncio.run(
        route.endpoint(
            file=FakeUpload(),
            workspace_id="engineering",
            classification="restricted",
            project_id="project-1",
            component_id="door-trim",
            user_id="alice",
        )
    )

    dataset = response["dataset"]
    assert response["ok"] is True
    assert dataset["owner_id"] == "alice"
    assert dataset["workspace_id"] == "engineering"
    assert dataset["status"] == "awaiting_training_approval"
    assert _read_dataset_bytes(dataset["file_path"]) == payload

    governed = get_record(dataset["data_id"])
    assert governed["sha256"] == hashlib.sha256(payload).hexdigest()
    assert governed["size_bytes"] == len(payload)
    assert governed["training_approval"] == "pending"

    prepare_route = next(
        item for item in router.routes
        if item.path == "/training/datasets/{dataset_id}/prepare"
        and "POST" in item.methods
    )
    prepared_response = asyncio.run(
        prepare_route.endpoint(
            dataset_id=dataset["dataset_id"],
            workspace_id="engineering",
            user_id="alice",
        )
    )
    assert prepared_response["preparation_status"] == "completed"
    prepared = _read_prepared_data(dataset["dataset_id"])
    assert prepared["source_sha256"] == hashlib.sha256(payload).hexdigest()
    assert prepared["tables"][0][1] == ["A-1", "12.5"]
