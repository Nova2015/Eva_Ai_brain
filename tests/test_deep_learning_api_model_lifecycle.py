"""Authenticated API routes for explicit model approval and rollback."""

import asyncio

import pytest
from fastapi import HTTPException

from src.deep_learning import api


class _LifecycleRegistry:
    def __init__(self):
        self.calls = []

    def approve_model(self, model_id, version, **kwargs):
        self.calls.append(("approve", model_id, version, kwargs))
        return {"model_id": model_id, "version": version, "status": "approved"}

    def rollback_model(self, model_id, version, **kwargs):
        self.calls.append(("rollback", model_id, version, kwargs))
        return {"model_id": model_id, "version": version, "status": "approved"}


def _route(router, path):
    return next(
        route.endpoint for route in router.routes
        if route.path == path and "POST" in route.methods
    )


def test_model_approval_api_uses_authenticated_owner_and_workspace(monkeypatch):
    registry = _LifecycleRegistry()
    monkeypatch.setattr(api, "registry", registry)
    router = api.build_router(lambda: "alice")

    response = asyncio.run(_route(
        router, "/models/{model_id}/{version}/approve"
    )(
        model_id="EVA-MODEL-" + "A" * 32,
        version=3, workspace_id="engineering", user_id="alice",
    ))

    assert response["ok"] is True
    action, model_id, version, kwargs = registry.calls[0]
    assert (action, version) == ("approve", 3)
    assert model_id == "EVA-MODEL-" + "A" * 32
    assert kwargs == {
        "owner_id": "alice", "workspace_id": "engineering",
        "approved_by": "alice",
    }


def test_model_rollback_api_requires_reason_and_uses_authenticated_actor(monkeypatch):
    registry = _LifecycleRegistry()
    monkeypatch.setattr(api, "registry", registry)
    router = api.build_router(lambda: "alice")

    response = asyncio.run(_route(
        router, "/models/{model_id}/{version}/rollback"
    )(
        model_id="EVA-MODEL-" + "B" * 32,
        version=2, reason="Restore verified previous model",
        workspace_id="engineering", user_id="alice",
    ))

    assert response["ok"] is True
    action, _, version, kwargs = registry.calls[0]
    assert (action, version) == ("rollback", 2)
    assert kwargs == {
        "owner_id": "alice", "workspace_id": "engineering",
        "actor_id": "alice", "reason": "Restore verified previous model",
    }


def test_model_lifecycle_api_maps_unauthorized_and_integrity_failures(monkeypatch):
    class _FailingRegistry(_LifecycleRegistry):
        def approve_model(self, *args, **kwargs):
            raise PermissionError("private detail")

        def rollback_model(self, *args, **kwargs):
            from src.deep_learning.secure_fs import IdentityMismatchError
            raise IdentityMismatchError("artifact identity changed")

    monkeypatch.setattr(api, "registry", _FailingRegistry())
    router = api.build_router(lambda: "alice")
    approve = _route(router, "/models/{model_id}/{version}/approve")
    rollback = _route(router, "/models/{model_id}/{version}/rollback")

    with pytest.raises(HTTPException) as denied:
        asyncio.run(approve(
            model_id="EVA-MODEL-" + "C" * 32, version=1,
            workspace_id="engineering", user_id="alice",
        ))
    assert denied.value.status_code == 403
    assert denied.value.detail == "Model approval is not authorized"

    with pytest.raises(HTTPException) as conflict:
        asyncio.run(rollback(
            model_id="EVA-MODEL-" + "C" * 32, version=1,
            reason="Restore previous", workspace_id="engineering",
            user_id="alice",
        ))
    assert conflict.value.status_code == 409
    assert conflict.value.detail == "artifact identity changed"



def test_model_lifecycle_history_api_is_scoped_to_authenticated_owner(monkeypatch):
    class _HistoryRegistry(_LifecycleRegistry):
        def list_model_lifecycle_events(self, model_id, **kwargs):
            self.calls.append(("history", model_id, None, kwargs))
            return [{"action": "approve", "actor_id": kwargs["owner_id"]}]

    registry = _HistoryRegistry()
    monkeypatch.setattr(api, "registry", registry)
    router = api.build_router(lambda: "alice")
    endpoint = next(
        route.endpoint for route in router.routes
        if route.path == "/models/{model_id}/lifecycle-events"
        and "GET" in route.methods
    )

    response = asyncio.run(endpoint(
        model_id="EVA-MODEL-" + "D" * 32,
        workspace_id="engineering", user_id="alice",
    ))

    assert response["ok"] is True
    assert response["events"] == [{"action": "approve", "actor_id": "alice"}]
    assert registry.calls == [(
        "history", "EVA-MODEL-" + "D" * 32, None,
        {"owner_id": "alice", "workspace_id": "engineering"},
    )]


def test_model_lifecycle_history_api_hides_invalid_model_id(monkeypatch):
    class _InvalidHistoryRegistry(_LifecycleRegistry):
        def list_model_lifecycle_events(self, model_id, **kwargs):
            raise ValueError("private validation detail")

    monkeypatch.setattr(api, "registry", _InvalidHistoryRegistry())
    router = api.build_router(lambda: "alice")
    endpoint = next(
        route.endpoint for route in router.routes
        if route.path == "/models/{model_id}/lifecycle-events"
        and "GET" in route.methods
    )

    with pytest.raises(HTTPException) as error:
        asyncio.run(endpoint(
            model_id="../other-owner", workspace_id="engineering",
            user_id="alice",
        ))
    assert error.value.status_code == 400
    assert error.value.detail == "Invalid model ID"
