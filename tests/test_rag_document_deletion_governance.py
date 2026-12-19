import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _function(tree, name):
    return next(
        node for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
    )


def test_governed_document_delete_requires_explicit_approval_and_scoped_owner():
    source = (ROOT / "src" / "rag" / "rag_routes_v2.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    function = _function(tree, "rag_governed_document_delete")
    calls = [node for node in ast.walk(function) if isinstance(node, ast.Call)]
    called = {node.func.id for node in calls if isinstance(node.func, ast.Name)}
    assert "_require_authenticated_user" in called
    assert "get_record" in called
    assert "record_governance_event" in called
    assert "delete_indexed_data_id" in called
    assert any(
        isinstance(node, ast.Compare)
        and isinstance(node.left, ast.Attribute)
        and node.left.attr == "approved"
        for node in ast.walk(function)
    )
    assert any(
        isinstance(node, ast.Compare)
        and isinstance(node.left, ast.Attribute)
        and node.left.attr == "action"
        for node in ast.walk(function)
    )
    assert '"source_file_deleted": False' in ast.get_source_segment(source, function)
    assert '"governance_record_retired": False' in ast.get_source_segment(source, function)


def test_legacy_unapproved_document_delete_is_disabled():
    source = (ROOT / "src" / "rag" / "rag_routes_v2.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    function = _function(tree, "rag_delete_document")
    calls = [node for node in ast.walk(function) if isinstance(node, ast.Call)]
    assert any(
        isinstance(node.func, ast.Name)
        and node.func.id == "HTTPException"
        and any(
            keyword.arg == "status_code"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value == 410
            for keyword in node.keywords
        )
        for node in calls
    )
    assert not any(
        isinstance(node.func, ast.Name) and node.func.id == "delete_indexed_document"
        for node in calls
    )
