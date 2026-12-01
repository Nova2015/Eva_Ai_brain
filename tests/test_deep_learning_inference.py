"""Owner-scoped, integrity-verified model inference coverage."""

import asyncio
import hashlib
import sys
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.deep_learning import api, worker


def _route(router):
    return next(
        route.endpoint for route in router.routes
        if route.path == "/models/{model_id}/{version}/predict"
        and "POST" in route.methods
    )


class _Storage:
    def __init__(self, payload, identity):
        self.payload = payload
        self.identity = identity

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read_bytes(self, _path, *, max_bytes):
        assert max_bytes == 256 * 1024 * 1024
        return self.payload

    def file_integrity(self, _path):
        return self.identity, hashlib.sha256(self.payload).hexdigest()


class _Registry:
    def __init__(self, model):
        self.model = model
        self.calls = []

    def get_approved_model(self, model_id, version, **kwargs):
        self.calls.append((model_id, version, kwargs))
        return self.model


def _model(identity):
    return {
        "model_id": "EVA-MODEL-" + "A" * 32,
        "version": 2,
        "artifact_path": "/private/models/model.json",
        "artifact_identity": {
            "backend": identity.backend,
            "volume_id": identity.volume_id,
            "file_id": identity.file_id,
            "object_type": "file",
            "sha256": hashlib.sha256(b"verified-model").hexdigest(),
        },
        "preprocessing": {"feature_columns": ["width"]},
        "task_type": "regression",
    }


def test_prediction_api_loads_only_approved_owner_scoped_verified_artifact(monkeypatch):
    identity = SimpleNamespace(
        backend="posix", volume_id=1, file_id=42, object_type="file"
    )
    registry = _Registry(_model(identity))
    monkeypatch.setattr(api, "registry", registry)
    monkeypatch.setattr(api, "dataset_relative_path", lambda _path: "models/model.json")
    monkeypatch.setattr(
        api, "open_dataset_storage",
        lambda: _Storage(b"verified-model", identity),
    )
    monkeypatch.setitem(sys.modules, "xgboost", SimpleNamespace(
        Booster=lambda: SimpleNamespace(
            load_model=lambda _payload: None
        )
    ))
    monkeypatch.setattr(
        worker, "_predict_tabular",
        lambda _booster, _preprocessing, records, _task: [12.5 for _ in records],
    )
    endpoint = _route(api.build_router(lambda: "alice"))

    response = asyncio.run(endpoint(
        model_id="EVA-MODEL-" + "A" * 32,
        version=2,
        records=[{"width": 10}, {"width": 20}],
        workspace_id="engineering",
        user_id="alice",
    ))

    assert response["predictions"] == [12.5, 12.5]
    assert registry.calls == [(
        "EVA-MODEL-" + "A" * 32, 2,
        {"owner_id": "alice", "workspace_id": "engineering"},
    )]


def test_prediction_api_rejects_artifact_content_tampering(monkeypatch):
    identity = SimpleNamespace(
        backend="posix", volume_id=1, file_id=42, object_type="file"
    )
    monkeypatch.setattr(api, "registry", _Registry(_model(identity)))
    monkeypatch.setattr(api, "dataset_relative_path", lambda _path: "models/model.json")
    monkeypatch.setattr(
        api, "open_dataset_storage",
        lambda: _Storage(b"tampered-model", identity),
    )
    endpoint = _route(api.build_router(lambda: "alice"))

    with pytest.raises(HTTPException) as error:
        asyncio.run(endpoint(
            model_id="EVA-MODEL-" + "A" * 32,
            version=2, records=[{"width": 10}],
            workspace_id="engineering", user_id="alice",
        ))

    assert error.value.status_code == 409
    assert error.value.detail == "Approved model artifact failed integrity validation"


def test_prediction_api_does_not_serve_candidate_models(monkeypatch):
    identity = SimpleNamespace(
        backend="posix", volume_id=1, file_id=42, object_type="file"
    )
    monkeypatch.setattr(api, "registry", _Registry(None))
    endpoint = _route(api.build_router(lambda: "alice"))

    with pytest.raises(HTTPException) as error:
        asyncio.run(endpoint(
            model_id="EVA-MODEL-" + "A" * 32,
            version=1, records=[{"width": 10}],
            workspace_id="engineering", user_id="alice",
        ))

    assert error.value.status_code == 404


def test_prediction_api_bounds_batch_size(monkeypatch):
    registry = _Registry(None)
    monkeypatch.setattr(api, "registry", registry)
    endpoint = _route(api.build_router(lambda: "alice"))

    with pytest.raises(HTTPException) as error:
        asyncio.run(endpoint(
            model_id="EVA-MODEL-" + "A" * 32,
            version=1, records=[{"width": 10}] * 501,
            workspace_id="engineering", user_id="alice",
        ))

    assert error.value.status_code == 422
    assert registry.calls == []


def test_predict_tabular_applies_training_preprocessing(monkeypatch):
    import numpy as np

    class _DMatrix:
        def __init__(self, values):
            self.values = values

    monkeypatch.setitem(sys.modules, "xgboost", SimpleNamespace(DMatrix=_DMatrix))

    class _Booster:
        def predict(self, matrix):
            assert matrix.values.tolist() == [[2.0, 1.0], [4.0, 0.0]]
            return np.asarray([15.0, 25.0])

    result = worker._predict_tabular(
        _Booster(),
        {
            "feature_columns": ["width", "material"],
            "feature_kinds": {"width": "numeric", "material": "categorical"},
            "missing_value_medians": {"width": 2.0, "material": 1.0},
            "categorical_encoders": {"material": {"steel": 0, "plastic": 1}},
        },
        [{"width": 2, "material": "plastic"},
         {"width": 4, "material": "steel"}],
        "regression",
    )
    assert result == [15.0, 25.0]


def test_predict_tabular_rejects_unseen_categories(monkeypatch):
    monkeypatch.setitem(sys.modules, "xgboost", SimpleNamespace(DMatrix=lambda values: values))
    with pytest.raises(ValueError, match="unknown category"):
        worker._predict_tabular(
            object(),
            {
                "feature_columns": ["material"],
                "feature_kinds": {"material": "categorical"},
                "missing_value_medians": {"material": 0.0},
                "categorical_encoders": {"material": {"steel": 0}},
            },
            [{"material": "aluminium"}],
            "regression",
        )
