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



def test_agent_approval_wait_clears_event_before_publishing_waiting_state():
    source = SOURCE.read_text(encoding="utf-8")
    lock_block = source.index('with job["approval_lock"]:', source.index("def run_agent"))
    clear_event = source.index('job["event"].clear()', lock_block)
    publish_wait = source.index('job["status"] = "waiting_approval"', lock_block)
    wait_call = source.index('job["event"].wait(timeout=APPROVAL_TIMEOUT)', publish_wait)
    assert lock_block < clear_event < publish_wait < wait_call


def test_agent_approval_is_single_use_and_synchronized():
    source = SOURCE.read_text(encoding="utf-8")
    approve_start = source.index("def approve(")
    approve_end = source.index("\n\n@router.get", approve_start)
    approve_source = source[approve_start:approve_end]
    assert 'with job["approval_lock"]:' in approve_source
    assert 'job["status"] != "waiting_approval"' in approve_source
    assert 'job["status"] = "approval_received"' in approve_source
    assert 'job["event"].set()' in approve_source
    assert '"approval_lock": threading.Lock()' in source



def test_agent_status_does_not_expose_exception_messages():
    source = SOURCE.read_text(encoding="utf-8")
    assert 'job["status"] = f"error: {type(exc).__name__}"' in source
    assert 'job["status"] = f"error: {e}"' not in source
