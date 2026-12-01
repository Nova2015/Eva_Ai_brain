"""Static integration guards for the FastAPI Memory V2 migration."""
import ast
from pathlib import Path


APP_PATH = Path(__file__).with_name("app.py")


def _app_tree():
    return ast.parse(APP_PATH.read_text(encoding="utf-8"))


def _called_names(tree):
    names = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name):
            names.add(node.func.id)
        elif isinstance(node.func, ast.Attribute):
            names.add(node.func.attr)
    return names


def test_app_uses_only_memory_v2_manager():
    """The application must not expose or call the removed V1 memory getter."""
    tree = _app_tree()
    calls = _called_names(tree)
    definitions = {node.name for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    imports = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }

    assert "get_memory_v2" in calls
    assert "get_memory" not in calls
    assert "get_memory" not in definitions
    assert "memory_manager" not in imports


def test_app_uses_memory_v2_message_api():
    calls = _called_names(_app_tree())

    assert "add_message" in calls
    assert "get_history" in calls
    assert "get_memory_summary" in calls


def test_all_user_memory_routes_enforce_authenticated_owner_scope():
    tree = _app_tree()
    memory_routes = []

    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        route_paths = []
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call):
                continue
            if not isinstance(decorator.func, ast.Attribute):
                continue
            if not isinstance(decorator.func.value, ast.Name) or decorator.func.value.id != "app":
                continue
            if decorator.args and isinstance(decorator.args[0], ast.Constant):
                route_paths.append(decorator.args[0].value)

        protected_paths = [
            path for path in route_paths
            if isinstance(path, str)
            and (path.startswith("/memory") or path.startswith("/memory-v2"))
            and not path.startswith("/admin/")
        ]
        if not protected_paths:
            continue

        called = {
            child.func.id
            for child in ast.walk(node)
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
        }
        memory_routes.append((node.name, protected_paths, called))

    assert memory_routes
    unprotected = [
        (name, paths)
        for name, paths, called in memory_routes
        if "_require_memory_owner" not in called
    ]
    assert not unprotected, f"Memory routes missing ownership checks: {unprotected}"


def test_memory_owner_guard_rejects_anonymous_and_mismatched_users():
    tree = _app_tree()
    guard = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_require_memory_owner"
    )
    source = ast.get_source_segment(APP_PATH.read_text(encoding="utf-8"), guard)
    assert source is not None
    assert any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_require_user_owner"
        for node in ast.walk(guard)
    )

    owner_guard = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_require_user_owner"
    )
    owner_source = ast.get_source_segment(
        APP_PATH.read_text(encoding="utf-8"), owner_guard
    )
    assert owner_source is not None
    assert '"anonymous"' in owner_source
    assert "status_code=401" in owner_source
    assert "status_code=403" in owner_source
    assert "requested_user_id != authenticated_user" in owner_source


def test_memory_agent_imports_memory_v2_without_legacy_shim():
    """Agent memory operations must resolve directly to the V2 manager."""
    agent_path = Path(__file__).parent / "agents" / "memory_agent.py"
    tree = ast.parse(agent_path.read_text(encoding="utf-8"))
    imports = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    ]

    modules = {node.module for node in imports}
    v2_imports = {
        alias.name
        for node in imports
        if node.module == "memory.memory_manager"
        for alias in node.names
    }

    assert "memory.memory_manager" in modules
    assert "MemoryV2Manager" in v2_imports
    assert "memory_manager" not in modules

def test_legacy_memory_migration_route_is_admin_only_and_hides_database_paths():
    """Migration must be an explicit admin operation with a safe response."""
    source = APP_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    route = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "migrate_memory_v2_legacy_data"
    )
    route_source = ast.get_source_segment(source, route)
    assert route_source is not None
    decorator_sources = [
        ast.get_source_segment(source, decorator)
        for decorator in route.decorator_list
    ]
    assert any(
        decorator and '"/admin/memory-v2/migrate"' in decorator
        for decorator in decorator_sources
    )
    assert "Depends(require_admin)" in route_source
    assert "if req.dry_run:" in route_source
    assert "preview_legacy_data()" in route_source
    assert "manager.migrate_legacy_data(dry_run=False)" in route_source
    assert '"source_db"' in route_source
    assert '"destination_db"' in route_source
    assert "if key not in" in route_source


def test_memory_migration_request_defaults_to_read_only_preview():
    """Omitting dry_run must never execute a data migration."""
    tree = _app_tree()
    request_model = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
        and node.name == "MemoryV2MigrationRequest"
    )
    dry_run = next(
        node for node in request_model.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "dry_run"
    )
    assert isinstance(dry_run.value, ast.Constant)
    assert dry_run.value.value is True



def test_migration_preview_does_not_initialize_memory_manager():
    """The API preview path must bypass the manager's schema-initializing constructor."""
    tree = _app_tree()
    route = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "migrate_memory_v2_legacy_data"
    )
    preview_branch = next(
        node for node in ast.walk(route)
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Attribute)
        and isinstance(node.test.value, ast.Name)
        and node.test.value.id == "req"
        and node.test.attr == "dry_run"
    )
    preview_calls = {
        child.func.id
        for statement in preview_branch.body
        for child in ast.walk(statement)
        if isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
    }
    fallback_calls = {
        child.func.id
        for statement in preview_branch.orelse
        for child in ast.walk(statement)
        if isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
    }
    assert "preview_legacy_data" in preview_calls
    assert "get_memory_v2" not in preview_calls
    assert "get_memory_v2" in fallback_calls


def test_memory_validation_endpoint_cannot_self_assert_system_verification():
    """Authenticated users may confirm their own memory, not claim system verification."""
    source = APP_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    route = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "validate_memory_endpoint"
    )
    route_source = ast.get_source_segment(source, route)
    assert route_source is not None
    assert 'req.validation_status != "user_confirmed"' in route_source
    assert "status_code=403" in route_source
    assert "System verification is not available through this endpoint" in route_source



def test_memory_delete_routes_archive_before_removing_records():
    tree = _app_tree()
    targets = {"delete_memory_endpoint", "delete_memory_v2"}
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name in targets:
            called = {
                child.func.attr
                for child in ast.walk(node)
                if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
            }
            found[node.name] = called
    assert set(found) == targets
    assert all("archive_delete_memory" in calls for calls in found.values())


def test_memory_archive_restore_route_requires_owner_and_is_single_endpoint():
    tree = _app_tree()
    route = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "restore_memory_v2_archive"
    )
    calls = {
        child.func.id
        for child in ast.walk(route)
        if isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
    }
    assert "_require_memory_owner" in calls
    assert "get_memory_v2" in calls
    assert "HTTPException" in calls
    source = APP_PATH.read_text(encoding="utf-8")
    assert '@app.post("/memory-v2/archives/{archive_id}/restore")' in source



def test_forget_all_endpoint_requires_explicit_confirmation():
    tree = _app_tree()
    route = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "forget_all_memory"
    )
    source = APP_PATH.read_text(encoding="utf-8")
    route_source = ast.get_source_segment(source, route)
    assert route_source is not None
    assert "MemoryV2ForgetAllRequest" in route_source
    assert "req.confirm is not True" in route_source
    assert "status_code=400" in route_source



def test_memory_archive_listing_and_purge_routes_require_owner_and_confirmation():
    tree = _app_tree()
    routes = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name in {
            "list_memory_v2_archives",
            "permanently_purge_memory_v2_archive",
        }
    }
    assert set(routes) == {
        "list_memory_v2_archives",
        "permanently_purge_memory_v2_archive",
    }
    for route in routes.values():
        calls = {
            child.func.id
            for child in ast.walk(route)
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
        }
        assert "_require_memory_owner" in calls
        assert "get_memory_v2" in calls

    source = APP_PATH.read_text(encoding="utf-8")
    purge_source = ast.get_source_segment(
        source, routes["permanently_purge_memory_v2_archive"]
    )
    assert purge_source is not None
    assert "req.confirm is not True" in purge_source
    assert "status_code=400" in purge_source
    assert "manager.purge_archive" in purge_source
    assert '@app.get("/memory-v2/archives")' in source
    assert '@app.delete("/memory-v2/archives/{archive_id}")' in source

def test_memory_routes_authorize_before_initializing_memory_storage():
    """Every user Memory route must authorize before manager/storage initialization."""
    tree = _app_tree()
    memory_routes = []

    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue

        route_paths = []
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call):
                continue
            if not isinstance(decorator.func, ast.Attribute):
                continue
            if not isinstance(decorator.func.value, ast.Name) or decorator.func.value.id != "app":
                continue
            if decorator.args and isinstance(decorator.args[0], ast.Constant):
                route_paths.append(decorator.args[0].value)

        protected_paths = [
            path for path in route_paths
            if isinstance(path, str)
            and (path.startswith("/memory") or path.startswith("/memory-v2"))
            and not path.startswith("/admin/")
        ]
        if not protected_paths:
            continue

        calls = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id in {"_require_memory_owner", "get_memory_v2"}
        ]
        owner_checks = [call.lineno for call in calls if call.func.id == "_require_memory_owner"]
        manager_calls = [call.lineno for call in calls if call.func.id == "get_memory_v2"]
        memory_routes.append((node.name, protected_paths, owner_checks, manager_calls))

    assert memory_routes, "Expected user-facing Memory routes to be discovered"
    missing_owner = [
        (name, paths) for name, paths, owners, _ in memory_routes if not owners
    ]
    assert not missing_owner, f"Memory routes missing ownership checks: {missing_owner}"

    initialized_before_auth = [
        (name, paths)
        for name, paths, owners, managers in memory_routes
        if managers and min(owners) >= min(managers)
    ]
    assert not initialized_before_auth, (
        "Memory routes initialize storage before checking ownership: "
        f"{initialized_before_auth}"
    )
