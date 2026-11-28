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
