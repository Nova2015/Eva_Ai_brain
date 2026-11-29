"""Owner-scoped query helpers for protected agent file-operation audit events."""


def list_owner_file_operation_audit(registry, *, job_id: str, actor_id: str):
    """Return events for the authenticated job owner, or None for an unknown/foreign job."""
    if registry.get_agent_job(job_id, owner_actor_id=actor_id) is None:
        return None
    return registry.list_agent_file_operation_audit(
        job_id, owner_actor_id=actor_id
    )
