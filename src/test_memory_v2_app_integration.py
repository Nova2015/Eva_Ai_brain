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


def test_app_routes_do_not_call_legacy_memory_manager():
    """The legacy getter may remain for compatibility, but app flows must not call it."""
    calls = _called_names(_app_tree())

    assert "get_memory_v2" in calls
    assert "get_memory" not in calls


def test_app_uses_memory_v2_message_api():
    calls = _called_names(_app_tree())

    assert "add_message" in calls
    assert "get_history" in calls
    assert "get_memory_summary" in calls
