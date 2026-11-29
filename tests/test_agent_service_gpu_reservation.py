import ast
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1] / "src" / "agent_service.py"


def _tree():
    return ast.parse(SOURCE.read_text(encoding="utf-8"))


def _function(tree, name):
    return next(
        node for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
    )


def _class(tree, name):
    return next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == name)


def test_openhands_local_llm_step_uses_interactive_gpu_reservation():
    helper = _function(_tree(), "_run_local_llm_step")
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


def test_openhands_llm_reserves_gpu_at_sync_model_transport_boundary():
    llm_class = _class(_tree(), "EVAGPUReservedLLM")
    methods = {
        node.name: node for node in llm_class.body
        if isinstance(node, ast.FunctionDef)
    }
    assert {"completion", "responses"} <= methods.keys()

    for method_name in ("completion", "responses"):
        calls = [
            node for node in ast.walk(methods[method_name])
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_run_local_llm_step"
        ]
        assert len(calls) == 1
        assert isinstance(calls[0].args[0], ast.Attribute)
        assert calls[0].args[0].attr == method_name


def test_agent_conversation_and_tools_run_outside_gpu_reservation():
    runner = _function(_tree(), "run_agent")
    calls = [
        node for node in ast.walk(runner)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_run_local_llm_step"
    ]
    assert calls == []

    llm_constructors = [
        node for node in ast.walk(runner)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "EVAGPUReservedLLM"
    ]
    assert len(llm_constructors) == 1
