"""
Offline tests for STEP 1 (upload_policy) + STEP 3 (job_manager).
Pure logic — no HF, no Supabase, no network. Run: python -m pytest test_upload_jobs.py -q
"""
import time
import pytest

import upload_policy as up
import job_manager as jm


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    jm._reset_for_tests()
    for k in ("EVA_RUNTIME_MODE", "EVA_MAX_UPLOAD_MB", "EVA_MAX_CHUNKS"):
        monkeypatch.delenv(k, raising=False)
    yield
    jm._reset_for_tests()


# ── mode (explicit env; default hosted) ─────────────────────────────────────────
def test_mode_defaults_hosted_when_env_unset():
    assert up.is_local_mode() is False


def test_mode_unrecognized_value_is_hosted(monkeypatch):
    monkeypatch.setenv("EVA_RUNTIME_MODE", "production")
    assert up.is_local_mode() is False


def test_mode_local_is_explicit_and_case_insensitive(monkeypatch):
    monkeypatch.setenv("EVA_RUNTIME_MODE", "LOCAL")
    assert up.is_local_mode() is True


# ── limits ──────────────────────────────────────────────────────────────────────
def test_hosted_limit_defaults():
    assert up.get_upload_limit_mb() == 20
    assert up.get_max_chunks() == 1200


def test_local_limit_defaults(monkeypatch):
    monkeypatch.setenv("EVA_RUNTIME_MODE", "local")
    assert up.get_upload_limit_mb() == 200
    assert up.get_max_chunks() == 50000


def test_limit_env_override(monkeypatch):
    monkeypatch.setenv("EVA_MAX_UPLOAD_MB", "5")
    assert up.get_upload_limit_mb() == 5


def test_limits_payload_hosted():
    assert up.limits_payload() == {"mode": "hosted", "max_upload_mb": 20, "max_upload_label": "20MB", "max_chunks": 1200, "async_jobs": False}


def test_limits_payload_includes_human_readable_label():
    payload = up.limits_payload()
    assert payload["max_upload_label"] == f"{up.get_upload_limit_mb()}MB"


# ── size / chunk validation ─────────────────────────────────────────────────────
def test_oversized_file_rejected():
    r = up.validate_upload_size(25 * 1024 * 1024)  # 25MB > hosted 20
    assert r is not None and r["error"] == "FILE_TOO_LARGE" and r["max_mb"] == 20


def test_within_size_ok():
    assert up.validate_upload_size(1 * 1024 * 1024) is None


def test_over_max_chunks_rejected_pre_embed():
    r = up.validate_chunk_count(5000)  # > hosted 1200
    assert r is not None and r["error"] == "TOO_MANY_CHUNKS" and r["max_chunks"] == 1200 and r["chunks"] == 5000


def test_within_chunk_count_ok():
    assert up.validate_chunk_count(100) is None


# ── job manager lifecycle ───────────────────────────────────────────────────────
def test_create_job_returns_queued_immediately():
    j = jm.create_job("j1", "a.pdf")
    assert j["status"] == "QUEUED" and j["progress"] == 0 and j["job_id"] == "j1"


def test_lifecycle_queued_to_complete_progress_monotonic():
    jm.create_job("j2")
    seq = [(jm.PARSING, 10, "Parsing"), (jm.EMBEDDING, 50, "Embedding"),
           (jm.INDEXING, 80, "Indexing"), (jm.COMPLETE, 100, "Complete")]
    last = 0
    for st, pr, step in seq:
        pub = jm.update_job("j2", status=st, progress=pr, current_step=step)
        assert pub["progress"] >= last
        last = pub["progress"]
    assert jm.get_job("j2")["status"] == "COMPLETE"
    assert jm.get_job("j2")["progress"] == 100


def test_progress_never_decreases():
    jm.create_job("j3")
    jm.update_job("j3", progress=60)
    pub = jm.update_job("j3", progress=30)  # backward attempt ignored
    assert pub["progress"] == 60


def test_cancel_sets_flag_not_instant_kill():
    jm.create_job("j4")
    jm.update_job("j4", status=jm.EMBEDDING, progress=40)
    pub = jm.cancel_job("j4")
    assert jm.is_cancelled("j4") is True
    assert pub["status"] == "EMBEDDING"  # NOT yet CANCELLED — loop sets that at next check


def test_cooperative_cancel_loop_stops_at_next_batch():
    jm.create_job("j5")
    jm.update_job("j5", status=jm.EMBEDDING, progress=20)
    batches_done = 0
    for _ in range(5):  # pretend 5 embed batches
        if jm.is_cancelled("j5"):
            jm.update_job("j5", status=jm.CANCELLED, current_step="Cancelled before next batch")
            break
        batches_done += 1
        if batches_done == 2:
            jm.cancel_job("j5")  # user cancels after 2 batches complete
    assert jm.get_job("j5")["status"] == "CANCELLED"
    assert batches_done == 2  # in-flight batches finished; stopped before batch 3


def test_unknown_job_is_not_found_not_fake_queued():
    r = jm.get_job("does-not-exist")
    assert r["status"] == "NOT_FOUND"
    assert r["status"] != "QUEUED"
    assert "non-durable" in r["error"]


def test_extraction_failure_marks_failed_with_error():
    jm.create_job("j6")
    jm.update_job("j6", status=jm.PARSING, progress=5)
    pub = jm.update_job("j6", status=jm.FAILED, error="Could not extract text (corrupted PDF)")
    assert pub["status"] == "FAILED" and "corrupted" in pub["error"]


def test_cleanup_removes_old_terminal_jobs_only():
    jm.create_job("old")
    jm.update_job("old", status=jm.COMPLETE, progress=100)
    with jm._LOCK:
        jm._JOBS["old"]["updated_at"] = time.time() - 7200  # 2h old
    jm.create_job("fresh")
    removed = jm.cleanup_finished_jobs(max_age_seconds=3600)
    assert removed == 1
    assert jm.get_job("old")["status"] == "NOT_FOUND"
    assert jm.get_job("fresh")["status"] == "QUEUED"
