"""Restart-time recovery of persisted Deep Learning training jobs."""

from src.deep_learning import worker


class _QueueRegistry:
    def __init__(self, jobs, claim_results=None):
        self.jobs = list(jobs)
        self.claim_results = list(claim_results or [])
        self.calls = []

    def recover_stale_jobs(self):
        self.calls.append(("recover",))

    def get_next_queued_job(self):
        self.calls.append(("next",))
        return self.jobs[0] if self.jobs else None

    def claim_job(self, job_id, *, owner_id, workspace_id):
        self.calls.append(("claim", job_id, owner_id, workspace_id))
        result = self.claim_results.pop(0) if self.claim_results else True
        if result and self.jobs:
            self.jobs.pop(0)
        return result


def test_resume_queue_recovers_stale_workers_and_drains_claimed_jobs(monkeypatch):
    jobs = [
        {"job_id": "job-1", "owner_id": "alice", "workspace_id": "cad"},
        {"job_id": "job-2", "owner_id": "bob", "workspace_id": "design"},
    ]
    registry = _QueueRegistry(jobs)
    executed = []
    monkeypatch.setattr(worker, "registry", registry)
    monkeypatch.setattr(
        worker, "_execute_job_safely",
        lambda job_id, **kwargs: executed.append((job_id, kwargs)),
    )

    worker.resume_queued_training_jobs()

    assert registry.calls[0] == ("recover",)
    assert executed == [
        ("job-1", {"owner_id": "alice", "workspace_id": "cad", "already_claimed": True}),
        ("job-2", {"owner_id": "bob", "workspace_id": "design", "already_claimed": True}),
    ]
    assert registry.jobs == []


def test_resume_queue_stops_when_another_worker_owns_the_queue(monkeypatch):
    job = {"job_id": "job-1", "owner_id": "alice", "workspace_id": "cad"}
    registry = _QueueRegistry([job], claim_results=[False])
    executed = []
    monkeypatch.setattr(worker, "registry", registry)
    monkeypatch.setattr(
        worker, "_execute_job_safely",
        lambda job_id, **kwargs: executed.append(job_id),
    )

    worker.resume_queued_training_jobs()

    assert executed == []
    assert registry.jobs == [job]
    assert registry.calls[-1] == ("claim", "job-1", "alice", "cad")


def test_resume_queue_returns_cleanly_when_no_jobs_are_queued(monkeypatch):
    registry = _QueueRegistry([])
    monkeypatch.setattr(worker, "registry", registry)

    worker.resume_queued_training_jobs()

    assert registry.calls == [("recover",), ("next",)]
