"""Regression tests for EVA AI authentication security."""

import ast
import base64
import json
import os

import pytest


HERE = os.path.dirname(os.path.abspath(__file__))
APP_SOURCE = os.path.join(HERE, "app.py")


@pytest.fixture(scope="module")
def app_module():
    import sys
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import app
    return app


def credentials(app_module, token):
    return app_module.HTTPAuthorizationCredentials(
        scheme="Bearer",
        credentials=token,
    )


def unsigned_jwt(payload):
    """Create a JWT-shaped token with no valid signature."""
    def encode(data):
        raw = json.dumps(data, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    header = {"alg": "none", "typ": "JWT"}
    return f"{encode(header)}.{encode(payload)}."


def test_valid_eva_jwt_is_accepted(app_module):
    token = app_module.create_access_token(
        {"sub": "valid-user@example.test"}
    )
    result = app_module.get_current_user(credentials(app_module, token))
    assert result == "valid-user@example.test"


def test_get_current_user_rejects_unsigned_jwt(app_module):
    token = unsigned_jwt({
        "sub": "attacker@example.test",
        "email": "attacker@example.test",
        "role": "user",
    })

    with pytest.raises(app_module.HTTPException) as exc:
        app_module.get_current_user(credentials(app_module, token))

    assert exc.value.status_code == 401


def test_auth_payload_rejects_unsigned_admin_jwt(app_module):
    token = unsigned_jwt({
        "sub": "attacker@example.test",
        "email": "attacker@example.test",
        "role": "admin",
    })

    with pytest.raises(app_module.HTTPException) as exc:
        app_module._decode_auth_payload(credentials(app_module, token))

    assert exc.value.status_code == 401


def test_demo_token_is_rejected_when_demo_auth_is_disabled(
    app_module, monkeypatch
):
    monkeypatch.setenv("EVA_ALLOW_DEMO_AUTH", "false")
    monkeypatch.setenv("EVA_ENV", "production")

    with pytest.raises(app_module.HTTPException) as exc:
        app_module.get_current_user(
            credentials(app_module, "offline_test-token")
        )

    assert exc.value.status_code == 401


def test_optional_auth_does_not_accept_demo_token_in_production(
    app_module, monkeypatch
):
    monkeypatch.setenv("EVA_ALLOW_DEMO_AUTH", "false")
    monkeypatch.setenv("EVA_ENV", "production")

    result = app_module.get_optional_user(
        credentials(app_module, "offline_test-token")
    )

    assert result == "anonymous"


def test_optional_user_has_only_one_definition():
    with open(APP_SOURCE, encoding="utf-8-sig") as f:
        tree = ast.parse(f.read())

    definitions = [
        node for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "get_optional_user"
    ]

    assert len(definitions) == 1, (
        f"Expected one get_optional_user definition, found {len(definitions)}"
    )


@pytest.mark.parametrize(
    ("requested_user", "authenticated_user", "expected_status"),
    [
        ("user-a", "anonymous", 401),
        ("user-a", "user-b", 403),
        ("", "user-a", 403),
    ],
)
def test_memory_owner_guard_rejects_anonymous_and_cross_user_access(
    app_module, requested_user, authenticated_user, expected_status
):
    with pytest.raises(app_module.HTTPException) as exc:
        app_module._require_memory_owner(requested_user, authenticated_user)

    assert exc.value.status_code == expected_status

@pytest.mark.parametrize(
    ("requested_user", "authenticated_user", "expected_status"),
    [
        ("user-a", "anonymous", 401),
        ("user-a", "user-b", 403),
        ("", "user-a", 403),
    ],
)
def test_user_owner_guard_rejects_anonymous_and_cross_user_access(
    app_module, requested_user, authenticated_user, expected_status
):
    with pytest.raises(app_module.HTTPException) as exc:
        app_module._require_user_owner(requested_user, authenticated_user)

    assert exc.value.status_code == expected_status


def test_user_scoped_agent_os_routes_enforce_owner_scope():
    with open(APP_SOURCE, encoding="utf-8-sig") as f:
        tree = ast.parse(f.read())

    protected_routes = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        paths = [
            decorator.args[0].value
            for decorator in node.decorator_list
            if isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and isinstance(decorator.func.value, ast.Name)
            and decorator.func.value.id == "app"
            and decorator.args
            and isinstance(decorator.args[0], ast.Constant)
            and isinstance(decorator.args[0].value, str)
            and decorator.args[0].value.startswith("/agent-os/")
            and decorator.args[0].value != "/agent-os/marketplace"
        ]
        if not paths:
            continue
        calls = {
            child.func.id
            for child in ast.walk(node)
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
        }
        protected_routes.append((node.name, paths, "_require_user_owner" in calls))

    assert protected_routes
    missing = [(name, paths) for name, paths, guarded in protected_routes if not guarded]
    assert not missing, f"Agent OS user routes missing owner checks: {missing}"


@pytest.mark.parametrize(
    ("module_name", "operation"),
    [
        ("src.security.auth_guard", "create"),
        ("src.security.jwt_guard", "generate"),
    ],
)
def test_legacy_jwt_modules_fail_closed_without_secret(
    monkeypatch, module_name, operation
):
    import importlib

    monkeypatch.delenv("SECRET_KEY", raising=False)
    module = importlib.import_module(module_name)

    with pytest.raises(RuntimeError, match="SECRET_KEY is not set"):
        if operation == "create":
            module.create_access_token({"sub": "test-user"})
        else:
            module.JWTGuard().generate_token("test-user")


@pytest.mark.parametrize("module_name", [
    "src.security.auth_guard",
    "src.security.jwt_guard",
])
def test_legacy_jwt_modules_use_environment_secret(monkeypatch, module_name):
    import importlib

    secret = "test-only-secret-value-with-more-than-32-characters"
    monkeypatch.setenv("SECRET_KEY", secret)
    module = importlib.import_module(module_name)

    if module_name.endswith("auth_guard"):
        token = module.create_access_token({"sub": "test-user"})
        result = module.verify_token(token)
        assert result["valid"] is True
        assert result["payload"]["sub"] == "test-user"
    else:
        guard = module.JWTGuard()
        token = guard.generate_token("test-user")
        result = guard.verify_token(token)
        assert result["valid"] is True
        assert result["data"]["user_id"] == "test-user"


def test_legacy_jwt_modules_contain_no_hardcoded_secret_assignments():
    import ast

    for relative_path in (
        "security/auth_guard.py",
        "security/jwt_guard.py",
    ):
        path = os.path.join(HERE, relative_path)
        with open(path, encoding="utf-8-sig") as f:
            tree = ast.parse(f.read())

        assignments = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "SECRET_KEY"
                for target in node.targets
            )
        ]
        assert not assignments, f"Hardcoded SECRET_KEY assignment in {relative_path}"
