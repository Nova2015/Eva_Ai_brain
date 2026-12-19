import ast
from pathlib import Path


def test_rag_url_ingest_audit_event_includes_owner_and_workspace_scope():
    """Keep URL-ingest audit writes scoped to the authenticated owner/workspace."""
    route_path = Path(__file__).resolve().parents[1] / "src" / "rag" / "rag_routes_v2.py"
    tree = ast.parse(route_path.read_text(encoding="utf-8"))

    matching_calls = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Name) or func.id != "record_governance_event":
            continue
        keywords = {item.arg: item.value for item in node.keywords if item.arg}
        action = keywords.get("action")
        if isinstance(action, ast.Constant) and action.value == "rag_url_ingested":
            matching_calls.append(keywords)

    assert len(matching_calls) == 1
    keywords = matching_calls[0]
    assert isinstance(keywords.get("owner_id"), ast.Name)
    assert keywords["owner_id"].id == "user_id"
    assert isinstance(keywords.get("workspace_id"), ast.Name)
    assert keywords["workspace_id"].id == "workspace_id"
    assert isinstance(keywords.get("actor_id"), ast.Name)
    assert keywords["actor_id"].id == "user_id"
