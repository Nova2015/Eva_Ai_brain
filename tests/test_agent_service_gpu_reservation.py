import ast
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1] / "src" / "agent_service.py"


def _function(tree, name):
    return next(
        node for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
    )


def test_openhands_local_llm_step_uses_interactive_gpu_reservation():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    helper = _function(tree, "_run_local_llm_step")
    calls = [
        node for node in ast.walk(helper)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "gpu_resource_reservation"
    ]
    assert len(calls) == 1
    assert any(
        keyword.arg == "workload"
        and isinstance(keyword.value, ast.Constant)
        and keyword.value.value == "interactive_inference"
        for keyword in calls[0].keywords
    )


def test_openhands_agent_wraps_each_model_execution_step():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    runner = _function(tree, "run_agent")
    wrapped_calls = [
        node for node in ast.walk(runner)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_run_local_llm_step"
        and node.args
        and isinstance(node.args[0], ast.Attribute)
        and isinstance(node.args[0].value, ast.Name)
        and node.args[0].value.id == "conv"
        and node.args[0].attr in {"send_message", "run"}
    ]
    assert {node.args[0].attr for node in wrapped_calls} == {"send_message", "run"}
