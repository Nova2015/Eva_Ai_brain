import os, stat, subprocess, threading, uuid, hmac, json
from pathlib import Path
from dotenv import load_dotenv
from collections import Counter
from pydantic import BaseModel, SecretStr
from fastapi import FastAPI, APIRouter, Depends, HTTPException
from fastapi.security import APIKeyHeader

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env", override=False)

# Agent Service defaults to local-only networking.
os.environ.setdefault("EVA_LOCAL_ONLY", "1")
os.environ.setdefault("EVA_LOCAL_GUARD_MODE", "block")
os.environ.setdefault("EVA_LOCAL_ALLOW_LAN", "0")

# Install the network guard before importing the agent SDK.
try:
    from .eva_local_guard import install as install_local_guard
except ImportError:
    from eva_local_guard import install as install_local_guard

install_local_guard()
LOCAL_GUARD_ACTIVE = True

LOCAL_MODEL = os.getenv(
    "EVA_AGENT_LOCAL_MODEL", "openai/qwen3:4b"
).strip()

OLLAMA_BASE_URL = os.getenv(
    "EVA_OLLAMA_BASE_URL",
    "http://127.0.0.1:11434/v1"
).rstrip("/")

from openhands.sdk import LLM, Agent, Conversation, Tool
from openhands.sdk.tool import register_tool

try:
    from .agent_delete_tool import EVADeleteFileTool
    from .agent_restore_tool import EVARestoreFileTool
except ImportError:
    from agent_delete_tool import EVADeleteFileTool
    from agent_restore_tool import EVARestoreFileTool

# Register dedicated file tools; both remain unavailable unless protected roots
# are explicitly configured and validated for the active workspace.
register_tool(EVADeleteFileTool.name, EVADeleteFileTool)
register_tool(EVARestoreFileTool.name, EVARestoreFileTool)
from openhands.sdk.conversation.state import (
    ConversationExecutionStatus,
    ConversationState,
)
from openhands.sdk.security.confirmation_policy import AlwaysConfirm
from openhands.tools.file_editor import FileEditorTool
from openhands.tools.terminal import TerminalTool

try:
    from .agent_permissions import missing_permissions, required_permissions
except ImportError:
    from agent_permissions import missing_permissions, required_permissions

class EVAGPUReservedLLM(LLM):
    """OpenHands LLM that reserves EVA's GPU only during model API calls.

    Conversation.run() can execute tools between model requests. Wrapping the
    LLM transport entry points keeps those tool operations outside the GPU
    reservation while still covering synchronous chat and Responses API calls.
    """

    def completion(self, *args, **kwargs):
        return _run_local_llm_step(super().completion, *args, **kwargs)

    def responses(self, *args, **kwargs):
        return _run_local_llm_step(super().responses, *args, **kwargs)



def env(name: str) -> str:
    v = os.environ.get(name)
    if not v:
        raise RuntimeError(f"env var missing: {name}")
    return v


class AgentRunRequest(BaseModel):
    task: str
    workspace: str


router = APIRouter()
WORKSPACE = os.path.realpath(env("AGENT_WORKSPACE"))
if not os.path.isdir(WORKSPACE):
    raise RuntimeError(f"Agent workspace does not exist: {WORKSPACE}")
AGENT_KEY = os.getenv("AGENT_API_KEY", "").strip()
_raw_agent_keys = os.getenv("AGENT_API_KEYS_JSON", "").strip()
try:
    _AGENT_API_KEYS = json.loads(_raw_agent_keys) if _raw_agent_keys else {}
except json.JSONDecodeError as exc:
    raise RuntimeError("AGENT_API_KEYS_JSON must be a valid JSON object") from exc
if not isinstance(_AGENT_API_KEYS, dict) or any(
    not isinstance(actor, str) or not actor.strip() or actor != actor.strip()
    or len(actor) > 128 or not isinstance(secret, str) or not secret
    for actor, secret in _AGENT_API_KEYS.items()
):
    raise RuntimeError("AGENT_API_KEYS_JSON must map actor IDs to non-empty API keys")
def _validate_agent_api_key_uniqueness(
    actor_keys: dict[str, str], legacy_key: str
) -> None:
    if len(set(actor_keys.values())) != len(actor_keys):
        raise RuntimeError("AGENT_API_KEYS_JSON must use a unique API key for each actor")
    if legacy_key and legacy_key in actor_keys.values():
        raise RuntimeError(
            "AGENT_API_KEY must differ from every actor-specific API key"
        )
    if legacy_key and "legacy_shared_agent_api_key" in actor_keys:
        raise RuntimeError(
            "legacy_shared_agent_api_key is reserved while AGENT_API_KEY is configured"
        )


_validate_agent_api_key_uniqueness(_AGENT_API_KEYS, AGENT_KEY)
if not _AGENT_API_KEYS and not AGENT_KEY:
    raise RuntimeError("env var missing: AGENT_API_KEY or AGENT_API_KEYS_JSON")
MAX_STEPS = 30
APPROVAL_TIMEOUT = 600
MAX_ACTIVE_JOBS = 4
MAX_RETAINED_JOBS = 100

api_key_header = APIKeyHeader(name="X-Agent-Key", auto_error=False)


def require_key(key: str | None = Depends(api_key_header)) -> str:
    """Authenticate a configured principal and return its stable audit actor ID."""
    if key:
        for actor_id, secret in _AGENT_API_KEYS.items():
            if hmac.compare_digest(key, secret):
                return actor_id
        # Backward compatibility: the legacy shared key has one explicit,
        # non-personal principal and must not masquerade as an individual user.
        if AGENT_KEY and hmac.compare_digest(key, AGENT_KEY):
            return "legacy_shared_agent_api_key"
    raise HTTPException(401, "bad key")


jobs = {}
FAILED_JOB_STATUSES = {}
JOBS_LOCK = threading.RLock()
_AGENT_REGISTRY = None
_AGENT_REGISTRY_LOCK = threading.Lock()
_ACTIVE_JOB_STATUSES = {"running", "waiting_approval", "approval_received"}


def _get_agent_registry():
    """Open the private local registry and fail closed if durable state is unavailable."""
    global _AGENT_REGISTRY
    if _AGENT_REGISTRY is None:
        with _AGENT_REGISTRY_LOCK:
            if _AGENT_REGISTRY is None:
                try:
                    from .deep_learning.registry import DeepLearningRegistry
                except ImportError:
                    from deep_learning.registry import DeepLearningRegistry
                registry = DeepLearningRegistry()
                registry.recover_interrupted_agent_jobs()
                _AGENT_REGISTRY = registry
    return _AGENT_REGISTRY


def _persist_agent_job(job_id: str) -> None:
    job = jobs[job_id]
    raw_status = job["status"]
    error_code = None
    if raw_status.startswith("error"):
        status_value = "error"
        error_code = raw_status.split(":", 1)[-1].strip()[:128] or "agent_error"
    else:
        status_value = raw_status
    _get_agent_registry().update_agent_job(
        job_id, status=status_value, pending=job["pending"],
        approved=job["approved"], counts=dict(job["counts"]),
        log=job["log"][-50:], error_code=error_code,
    )


def _prune_terminal_jobs_locked() -> None:
    """Keep the in-memory job registry bounded without evicting active work."""
    while len(jobs) >= MAX_RETAINED_JOBS:
        terminal_id = next(
            (job_id for job_id, job in jobs.items()
             if job.get("status") not in _ACTIVE_JOB_STATUSES),
            None,
        )
        if terminal_id is None:
            break
        del jobs[terminal_id]


def _run_local_llm_step(operation, *args, **kwargs):
    """Run one model transport operation while holding EVA's shared GPU slot.

    The OpenHands LLM adapter calls this around synchronous completion methods;
    conversation orchestration, tool execution, and approval waits stay outside.
    """
    try:
        from .deep_learning.gpu_coordinator import gpu_resource_reservation
    except ImportError:
        from deep_learning.gpu_coordinator import gpu_resource_reservation

    with gpu_resource_reservation(workload="interactive_inference"):
        return operation(*args, **kwargs)


def run_agent(job_id: str, task: str):
    job = jobs[job_id]
    try:
        _assert_job_workspace_identity(job)
        if not LOCAL_GUARD_ACTIVE:
            raise RuntimeError("EVA local-only network guard is not active")

        llm = EVAGPUReservedLLM(
            usage_id="agent",
            model=LOCAL_MODEL,
            api_key=SecretStr("ollama-local"),
            base_url=OLLAMA_BASE_URL,
            native_tool_calling=True,
            num_retries=2,
        )
        configured_agent_tools = [
            Tool(name=TerminalTool.name),
            Tool(name=FileEditorTool.name),
        ]
        # Do not register an unusable delete tool when protected roots are absent.
        # The dedicated capability remains unavailable until explicitly configured.
        if (
            os.getenv("EVA_AGENT_DELETE_ROOT", "").strip()
            and os.getenv("EVA_AGENT_DELETE_BACKUP_ROOT", "").strip()
        ):
            # These parameters are injected from the authenticated server-side job
            # record, never from the model-generated action or user task.
            audit_context = {
                "job_id": job_id,
                "actor_id": job["owner_actor_id"],
            }
            configured_agent_tools.append(
                Tool(name=EVADeleteFileTool.name, params=dict(audit_context))
            )
            configured_agent_tools.append(
                Tool(name=EVARestoreFileTool.name, params=dict(audit_context))
            )
        agent = Agent(llm=llm, tools=configured_agent_tools)

        def on_event(event):
            job["counts"][type(event).__name__] += 1
            # Event reprs may contain prompts, file contents, or tool arguments.
            # Persist only the event class name; never serialize raw event payloads.
            job["log"].append(type(event).__name__)
            del job["log"][:-50]
            _persist_agent_job(job_id)

        conv = Conversation(agent=agent, workspace=job["workspace"],
                            callbacks=[on_event])
        conv.set_confirmation_policy(AlwaysConfirm())
        conv.send_message(task)

        steps = 0
        while conv.state.execution_status != ConversationExecutionStatus.FINISHED:
            steps += 1
            if steps > MAX_STEPS:
                job["status"] = "error: too many steps"
                _persist_agent_job(job_id)
                return

            if (conv.state.execution_status
                    == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION):
                pending = ConversationState.get_unmatched_actions(conv.state.events)
                pending_details = []
                denied_actions = []
                for action_event in pending:
                    required = required_permissions(
                        action_event.tool_name, action_event.action
                    )
                    missing = missing_permissions(job["owner_actor_id"], required)
                    pending_details.append({
                        "tool": action_event.tool_name,
                        # Do not expose SDK-generated summaries: they may
                        # embed user-controlled paths, snippets, or action data.
                        # Tool name and capability metadata are the safe approval
                        # context returned by the status API.
                        "required_permissions": sorted(required),
                        "missing_permissions": sorted(missing),
                    })
                    if missing:
                        denied_actions.append(action_event.tool_name)

                if denied_actions:
                    # Record only capability metadata; never persist prompts,
                    # action payloads, command text, or filesystem paths.
                    try:
                        registry = _get_agent_registry()
                        for action_event in pending:
                            required = required_permissions(
                                action_event.tool_name, action_event.action
                            )
                            missing = missing_permissions(job["owner_actor_id"], required)
                            if missing:
                                registry.append_agent_permission_denial(
                                    job_id,
                                    actor_id=job["owner_actor_id"],
                                    required_permissions=sorted(required),
                                    missing_permissions=sorted(missing),
                                )
                    finally:
                        # Even an audit-storage failure must not release the tool batch.
                        conv.reject_pending_actions(
                            "EVA permission policy denied one or more requested capabilities"
                        )
                    job["pending"] = pending_details
                    job["status"] = "permission_denied"
                    _persist_agent_job(job_id)
                    continue

                with job["approval_lock"]:
                    # Clear before publishing the waiting state so an immediate
                    # approval cannot be lost between status publication and wait().
                    job["event"].clear()
                    job["approved"] = False
                    job["pending"] = pending_details
                    job["status"] = "waiting_approval"
                _persist_agent_job(job_id)

                job["event"].wait(timeout=APPROVAL_TIMEOUT)
                with job["approval_lock"]:
                    # The lock-protected state is authoritative. An approval can
                    # win the lock just as wait() reaches its timeout; do not
                    # discard a decision that was durably recorded first.
                    approved = (
                        job["status"] == "approval_received"
                        and job["approved"] is True
                    )
                    if not approved and job["status"] == "waiting_approval":
                        job["status"] = "approval_timeout"
                    job["pending"] = []
                    if approved:
                        job["status"] = "running"
                _persist_agent_job(job_id)
                if not approved:
                    conv.reject_pending_actions("User rejected or approval timed out")
                    continue

            job["status"] = "running"
            # Revalidate immediately before OpenHands can execute the next
            # model/tool cycle; the directory may have been replaced while
            # the worker was waiting for approval.
            _assert_job_workspace_identity(job)
            conv.run()

        job["status"] = "done"
        _persist_agent_job(job_id)
    except Exception as exc:
        # Exception messages can contain prompts, paths, tokens, or provider data.
        # Expose only the exception class through the status API.
        job["status"] = f"error: {type(exc).__name__}"
        try:
            _persist_agent_job(job_id)
        except Exception:
            pass


def _workspace_identity(path: str) -> tuple[tuple[str, int, int], ...]:
    """Capture every directory identity from the filesystem root to the workspace.

    Checking only the leaf directory misses replacement of one of its parents.
    Use lstat-style metadata for each component and reject symlinks so a swapped
    ancestor cannot redirect a later OpenHands or Git operation.
    """
    absolute = Path(os.path.abspath(path))
    anchor = Path(absolute.anchor)
    components = [anchor]
    current = anchor
    for part in absolute.parts[1:]:
        current = current / part
        components.append(current)

    identities = []
    for component in components:
        try:
            info = os.stat(str(component), follow_symlinks=False)
        except OSError:
            raise HTTPException(409, "Workspace identity changed")
        if not stat.S_ISDIR(info.st_mode):
            raise HTTPException(409, "Workspace identity changed")
        identities.append((str(component), info.st_dev, info.st_ino))
    return tuple(identities)


def _assert_job_workspace_identity(job: dict) -> None:
    """Fail closed if a job's workspace path no longer names its original directory."""
    expected = job.get("workspace_identity")
    if expected is None:
        raise RuntimeError("Agent workspace identity is unavailable")
    actual = _workspace_identity(job["workspace"])
    if actual != expected:
        raise RuntimeError("Agent workspace identity changed")


def validate_workspace(requested: str) -> str:
    if not requested or not requested.strip():
        raise HTTPException(400, "workspace is required")

    candidate = os.path.realpath(requested.strip())

    try:
        common = os.path.commonpath([WORKSPACE, candidate])
    except ValueError:
        raise HTTPException(403, "Workspace is outside the allowed root")

    if os.path.normcase(common) != os.path.normcase(WORKSPACE):
        raise HTTPException(403, "Workspace is outside the allowed root")

    if not os.path.isdir(candidate):
        raise HTTPException(400, "Selected workspace folder does not exist")

    return candidate


@router.post("/agent/run")
def start(request: AgentRunRequest, actor_id: str = Depends(require_key)):
    task = request.task.strip()

    if not task:
        raise HTTPException(400, "task is required")

    workspace = validate_workspace(request.workspace)
    workspace_identity = _workspace_identity(workspace)

    job_id = uuid.uuid4().hex
    with JOBS_LOCK:
        active_jobs = sum(
            job.get("status") in _ACTIVE_JOB_STATUSES
            for job in jobs.values()
        )
        if active_jobs >= MAX_ACTIVE_JOBS:
            raise HTTPException(429, "Agent capacity is full; retry later")
        _prune_terminal_jobs_locked()
        if len(jobs) >= MAX_RETAINED_JOBS:
            raise HTTPException(503, "Agent job registry is full")
        try:
            _get_agent_registry().create_agent_job(
                job_id, task, workspace, owner_actor_id=actor_id
            )
        except Exception:
            raise HTTPException(503, "Durable agent job storage is unavailable")
        jobs[job_id] = {"status": "running", "pending": [], "approved": False,
                        "event": threading.Event(),
                        "approval_lock": threading.Lock(),
                        "log": [], "counts": Counter(), "workspace": workspace,
                        "owner_actor_id": actor_id,
                        "workspace_identity": workspace_identity}
    try:
        threading.Thread(
            target=run_agent, args=(job_id, task), daemon=True
        ).start()
    except Exception:
        # Thread.start() can fail for reasons beyond RuntimeError (for example,
        # OS resource exhaustion). Keep the API response deterministic and
        # never leave a failed worker in the in-memory active-job registry.
        with JOBS_LOCK:
            if job_id in jobs:
                jobs[job_id]["status"] = "error: worker_start_failed"
                try:
                    _persist_agent_job(job_id)
                except Exception:
                    # The original durable row remains non-runnable and startup
                    # recovery will fail it closed if this status write also fails.
                    pass
                failed_job = jobs.get(job_id)
                if failed_job is not None:
                    FAILED_JOB_STATUSES[job_id] = {
                        "owner_actor_id": failed_job["owner_actor_id"],
                        "status": failed_job["status"],
                        "pending": [],
                        "counts": dict(failed_job["counts"]),
                        "log": failed_job["log"][-20:],
                    }
                    while len(FAILED_JOB_STATUSES) > MAX_RETAINED_JOBS:
                        FAILED_JOB_STATUSES.pop(next(iter(FAILED_JOB_STATUSES)))
                jobs.pop(job_id, None)
        raise HTTPException(503, "Unable to start agent worker")
    return {"job_id": job_id}


@router.get("/agent/status/{job_id}")
def status(job_id: str, actor_id: str = Depends(require_key)):
    job = jobs.get(job_id)
    if job and job.get("owner_actor_id") == actor_id:
        return {"status": job["status"], "pending": job["pending"],
                "counts": dict(job["counts"]), "log": job["log"][-20:]}
    failed = FAILED_JOB_STATUSES.get(job_id)
    if failed and failed.get("owner_actor_id") == actor_id:
        return {key: failed[key] for key in ("status", "pending", "counts", "log")}
    try:
        persisted = _get_agent_registry().get_agent_job(job_id, owner_actor_id=actor_id)
    except Exception:
        raise HTTPException(503, "Durable agent job storage is unavailable")
    if not persisted:
        raise HTTPException(404)
    persisted_status = persisted["status"]
    if persisted_status == "error":
        persisted_status = f"error: {persisted.get('error_code') or 'AgentError'}"
    return {"status": persisted_status, "pending": persisted["pending"],
            "counts": persisted["counts"], "log": persisted["log"][-20:]}


@router.post("/agent/approve/{job_id}")
def approve(
    job_id: str,
    ok: bool,
    actor_id: str = Depends(require_key),
):
    job = jobs.get(job_id)
    if not job or job.get("owner_actor_id") != actor_id:
        raise HTTPException(404, "job not found")
    if job["status"] != "waiting_approval":
        raise HTTPException(400, "nothing to approve")
    with job["approval_lock"]:
        if job["status"] != "waiting_approval":
            raise HTTPException(409, "approval is no longer pending")
        try:
            # State transition and immutable audit entry share one SQLite transaction.
            # The authenticated principal is recorded in the same transaction
            # as the approval decision, before any worker action is released.
            _get_agent_registry().record_agent_approval(
                job_id, decision=ok, actor_id=actor_id
            )
        except Exception:
            # Never release a tool action unless both state and audit are durable.
            raise HTTPException(503, "Unable to persist agent approval")
        job["approved"] = ok
        job["status"] = "approval_received"
        job["event"].set()
    return {"ok": True}


@router.get("/agent/approval-audit/{job_id}")
def approval_audit(job_id: str, actor_id: str = Depends(require_key)):
    """Return durable approval decisions without exposing job prompts or tool data."""
    try:
        registry = _get_agent_registry()
        if registry.get_agent_job(job_id, owner_actor_id=actor_id) is None:
            raise HTTPException(404, "job not found")
        return {"events": registry.list_agent_approval_events(job_id)}
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "Approval audit storage is unavailable")


@router.get("/agent/permission-denials/{job_id}")
def permission_denials(job_id: str, actor_id: str = Depends(require_key)):
    """Return capability-only denial audit events for the authenticated job owner."""
    try:
        registry = _get_agent_registry()
        if registry.get_agent_job(job_id, owner_actor_id=actor_id) is None:
            raise HTTPException(404, "job not found")
        return {"events": registry.list_agent_permission_denials(job_id)}
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "Permission denial audit storage is unavailable")


@router.get("/agent/file-operation-audit/{job_id}")
def file_operation_audit(job_id: str, actor_id: str = Depends(require_key)):
    """Return minimal delete/restore audit metadata for the authenticated job owner."""
    try:
        try:
            from .agent_file_audit_api import list_owner_file_operation_audit
        except ImportError:
            from agent_file_audit_api import list_owner_file_operation_audit
        events = list_owner_file_operation_audit(
            _get_agent_registry(), job_id=job_id, actor_id=actor_id
        )
        if events is None:
            raise HTTPException(404, "job not found")
        return {"events": events}
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "File operation audit storage is unavailable")


@router.get("/agent/diff/{job_id}")
def diff(job_id: str, actor_id: str = Depends(require_key)):
    job = jobs.get(job_id)
    if not job or job.get("owner_actor_id") != actor_id:
        raise HTTPException(404, "job not found")

    workspace = job["workspace"]
    expected_identity = job.get("workspace_identity")
    if expected_identity is None or _workspace_identity(workspace) != tuple(expected_identity):
        raise HTTPException(409, "Workspace identity changed")

    def git(*args):
        if _workspace_identity(workspace) != tuple(expected_identity):
            raise HTTPException(409, "Workspace identity changed")
        try:
            result = subprocess.run(
                ["git", *args], cwd=workspace,
                capture_output=True, text=True, timeout=15, check=False
            )
        except (OSError, subprocess.TimeoutExpired):
            raise HTTPException(503, "Workspace Git operation is unavailable")
        # Detect a directory/symlink swap that occurred while Git was running.
        if _workspace_identity(workspace) != tuple(expected_identity):
            raise HTTPException(409, "Workspace identity changed")
        if result.returncode != 0:
            raise HTTPException(503, "Unable to read workspace Git state")
        return result.stdout

    return {"status": git("status", "--short"), "diff": git("diff")}
app = FastAPI()
app.include_router(router)





