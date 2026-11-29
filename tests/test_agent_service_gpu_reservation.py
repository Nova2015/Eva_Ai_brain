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



def test_agent_git_diff_checks_failures_and_bounds_execution_time():
    source = SOURCE.read_text(encoding="utf-8")
    diff_start = source.index("def diff(")
    diff_end = source.index("\napp = FastAPI()", diff_start)
    diff_source = source[diff_start:diff_end]
    assert "timeout=15" in diff_source
    assert "check=False" in diff_source
    assert "result.returncode != 0" in diff_source
    assert "subprocess.TimeoutExpired" in diff_source
    assert 'HTTPException(503, "Unable to read workspace Git state")' in diff_source
    assert 'HTTPException(503, "Workspace Git operation is unavailable")' in diff_source



def test_agent_job_registry_has_bounded_concurrency_and_retention():
    source = SOURCE.read_text(encoding="utf-8")
    assert "MAX_ACTIVE_JOBS = 4" in source
    assert "MAX_RETAINED_JOBS = 100" in source
    assert "JOBS_LOCK = threading.RLock()" in source
    assert "def _prune_terminal_jobs_locked()" in source
    start = source.index("def start(")
    status = source.index("\n\n@router.get", start)
    start_source = source[start:status]
    assert "with JOBS_LOCK:" in start_source
    assert "active_jobs >= MAX_ACTIVE_JOBS" in start_source
    assert "HTTPException(429" in start_source
    assert "_prune_terminal_jobs_locked()" in start_source
    assert "len(jobs) >= MAX_RETAINED_JOBS" in start_source
    assert "jobs.pop(job_id, None)" in start_source



def test_agent_service_uses_private_durable_registry_and_restart_recovery():
    source = SOURCE.read_text(encoding="utf-8")
    assert "from .deep_learning.registry import DeepLearningRegistry" in source
    assert "registry.recover_interrupted_agent_jobs()" in source
    assert "create_agent_job(" in source
    assert "owner_actor_id=actor_id" in source
    assert "_get_agent_registry().get_agent_job(job_id, owner_actor_id=actor_id)" in source
    assert "_get_agent_registry().update_agent_job(" in source


def test_agent_approval_is_persisted_before_worker_is_released():
    source = SOURCE.read_text(encoding="utf-8")
    approve_start = source.index("def approve(")
    approve_end = source.index("\n\n@router.get", approve_start)
    approve_source = source[approve_start:approve_end]
    assert approve_source.index("record_agent_approval(") < approve_source.index('job["event"].set()')



def test_agent_approval_fails_closed_if_durable_write_fails():
    source = SOURCE.read_text(encoding="utf-8")
    approve_start = source.index("def approve(")
    approve_end = source.index("\n\n@router.get", approve_start)
    approve_source = source[approve_start:approve_end]
    assert "except Exception:" in approve_source
    assert "record_agent_approval(" in approve_source
    assert 'HTTPException(503, "Unable to persist agent approval")' in approve_source
    assert 'job["event"].set()' in approve_source
    assert approve_source.index("record_agent_approval(") < approve_source.index('job["event"].set()')
    assert approve_source.index('job["approved"] = ok') > approve_source.index("except Exception:")


def test_agent_event_log_persists_only_event_type_not_payload():
    source = SOURCE.read_text(encoding="utf-8")
    callback_start = source.index("def on_event(event):")
    callback_end = source.index("\n\n        conv =", callback_start)
    callback = source[callback_start:callback_end]
    assert 'job["log"].append(type(event).__name__)' in callback
    assert "str(event)" not in callback
    assert "event reprs may contain prompts" in callback.lower()


def test_agent_approval_is_audited_before_worker_release():
    source = SOURCE.read_text(encoding="utf-8")
    approve_start = source.index("def approve(")
    approve_end = source.index("\n\n@router.get", approve_start)
    approve_source = source[approve_start:approve_end]
    atomic_write = approve_source.index("record_agent_approval(")
    release = approve_source.index('job["event"].set()')
    assert atomic_write < release
    assert "_persist_agent_job(job_id)" not in approve_source
    assert "append_agent_approval_event(" not in approve_source
    assert "actor_id=actor_id" in approve_source
    assert "Unable to persist agent approval" in approve_source


def test_agent_approval_audit_endpoint_is_authenticated_and_read_only():
    source = SOURCE.read_text(encoding="utf-8")
    route_start = source.index('def approval_audit(')
    route_end = source.index('\n\n@router.get', route_start)
    route = source[route_start:route_end]
    decorator_start = source.rfind('@router.get("/agent/approval-audit/', 0, route_start)
    decorator = source[decorator_start:route_start]
    assert 'def approval_audit(job_id: str, actor_id: str = Depends(require_key))' in route
    assert 'registry.list_agent_approval_events(job_id)' in route
    assert 'registry.get_agent_job(job_id, owner_actor_id=actor_id) is None' in route
    assert 'HTTPException(404, "job not found")' in route
    assert 'HTTPException(503, "Approval audit storage is unavailable")' in route
    assert 'registry.update_agent_job(' not in route
    assert 'registry.append_agent_approval_event(' not in route


def test_agent_api_key_authentication_returns_configured_actor_identity():
    source = SOURCE.read_text(encoding="utf-8")
    auth_start = source.index("def require_key(")
    auth_end = source.index("\n\n\njobs =", auth_start)
    auth = source[auth_start:auth_end]
    assert "for actor_id, secret in _AGENT_API_KEYS.items()" in auth
    assert "hmac.compare_digest(key, secret)" in auth
    assert "return actor_id" in auth
    assert 'return "legacy_shared_agent_api_key"' in auth
    assert 'raise HTTPException(401, "bad key")' in auth


def test_agent_api_key_configuration_validates_principals_and_secrets():
    source = SOURCE.read_text(encoding="utf-8")
    assert 'os.getenv("AGENT_API_KEYS_JSON", "").strip()' in source
    assert "json.loads(_raw_agent_keys)" in source
    assert "AGENT_API_KEYS_JSON must be a valid JSON object" in source
    assert "AGENT_API_KEYS_JSON must map actor IDs to non-empty API keys" in source
    assert "actor != actor.strip()" in source
    assert "def _validate_agent_api_key_uniqueness(" in source
    assert "len(set(actor_keys.values())) != len(actor_keys)" in source
    assert "legacy_key in actor_keys.values()" in source
    assert "AGENT_API_KEY must differ from every actor-specific API key" in source
    assert "AGENT_API_KEYS_JSON must use a unique API key for each actor" in source
    assert "AGENT_API_KEY or AGENT_API_KEYS_JSON" in source


def test_agent_approval_uses_authenticated_actor_identity_for_audit():
    source = SOURCE.read_text(encoding="utf-8")
    approve_start = source.index("def approve(")
    approve_end = source.index("\n\n@router.get", approve_start)
    approve = source[approve_start:approve_end]
    assert "actor_id: str = Depends(require_key)" in approve
    assert "record_agent_approval(" in approve
    assert "actor_id=actor_id" in approve


def test_file_tools_receive_server_owned_job_and_authenticated_actor_context():
    runner = _function(_tree(), "run_agent")
    source = SOURCE.read_text(encoding="utf-8")
    setup_start = source.index("audit_context = {", source.index("def run_agent"))
    setup_end = source.index("agent = Agent(", setup_start)
    setup = source[setup_start:setup_end]

    assert '"job_id": job_id' in setup
    assert '"actor_id": job["owner_actor_id"]' in setup
    assert 'Tool(name=EVADeleteFileTool.name, params=dict(audit_context))' in setup
    assert 'Tool(name=EVARestoreFileTool.name, params=dict(audit_context))' in setup
    assert "request" not in setup
    assert "task" not in setup
    assert "actor_id" in source[source.index("def start("):source.index("def status(")]
    assert '"owner_actor_id": actor_id' in source

def test_approval_won_lock_at_timeout_is_not_discarded():
    source = SOURCE.read_text(encoding="utf-8")
    runner_start = source.index("def run_agent(")
    runner_end = source.index("\n\ndef validate_workspace", runner_start)
    runner = source[runner_start:runner_end]

    wait = runner.index('job["event"].wait(timeout=APPROVAL_TIMEOUT)')
    lock = runner.index('with job["approval_lock"]:', wait)
    approved = runner.index('approved = (', lock)
    assert wait < lock < approved
    decision = runner[approved:runner.index('job["pending"] = []', approved)]
    assert 'job["status"] == "approval_received"' in decision
    assert 'job["approved"] is True' in decision
    assert "got_answer" not in runner
    assert 'if not approved and job["status"] == "waiting_approval":' in runner

