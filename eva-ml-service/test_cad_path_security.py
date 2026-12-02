import asyncio
import json
from pathlib import Path

import pytest
from fastapi import HTTPException

import cad_generator as cad
import cad_automation_routes_v2 as routes


@pytest.fixture
def cad_root(tmp_path, monkeypatch):
    root = tmp_path / "cad_jobs"
    root.mkdir()
    monkeypatch.setattr(cad, "CAD_JOBS_DIR", root)
    return root


@pytest.mark.parametrize(
    "job_id",
    ["../escape", "..", "/tmp/escape", "folder\\escape", "", "a" * 129],
)
def test_rejects_unsafe_job_ids(cad_root, job_id):
    with pytest.raises(ValueError):
        cad.get_job_directory(job_id)


def test_creates_valid_job_directory(cad_root):
    job = cad.get_job_directory("job_123", create=True)
    assert job == (cad_root / "job_123").resolve()
    assert job.is_dir()


def test_rejects_route_job_ids(cad_root):
    with pytest.raises(HTTPException) as exc:
        routes._safe_job_directory("../escape")
    assert exc.value.status_code == 400


def test_rejects_unsafe_filenames(cad_root):
    routes._safe_job_directory("job_123", create=True)

    for filename in [
        "../outside.txt",
        "..\\outside.txt",
        "/tmp/outside.txt",
        "C:\\outside.txt",
        "..",
        "",
    ]:
        with pytest.raises(HTTPException) as exc:
            routes._safe_job_file("job_123", filename)
        assert exc.value.status_code == 400


def test_accepts_valid_file_path(cad_root):
    job = cad.get_job_directory("job_123", create=True)
    target = job / "model.step"
    target.write_text("CAD test")

    assert routes._safe_job_file("job_123", "model.step") == target.resolve()


def test_download_and_preview_valid_file(cad_root):
    job = cad.get_job_directory("job_123", create=True)
    target = job / "probe.txt"
    target.write_text("CAD security test")

    async def check():
        response = await routes.download_file("job_123", "probe.txt")
        assert Path(response.path).resolve() == target.resolve()

        preview = await routes.preview_cad_file("job_123", "probe.txt")
        assert preview["filename"] == "probe.txt"

    asyncio.run(check())


def test_download_and_preview_reject_traversal(cad_root):
    cad.get_job_directory("job_123", create=True)

    async def check():
        for filename in ("../outside.txt", "..\\outside.txt"):
            for route in (routes.download_file, routes.preview_cad_file):
                with pytest.raises(HTTPException) as exc:
                    await route("job_123", filename)
                assert exc.value.status_code == 400

    asyncio.run(check())


def test_status_endpoint_states(cad_root):
    async def check():
        missing = await routes.check_generation_status("missing_job")
        assert missing["status"] == "not_found"

        generating_dir = cad.get_job_directory("generating_job", create=True)
        generating = await routes.check_generation_status("generating_job")
        assert generating["status"] == "generating"

        completed_dir = cad.get_job_directory("completed_job", create=True)
        (completed_dir / "generation_result.json").write_text(
            json.dumps({"success": True})
        )
        completed = await routes.check_generation_status("completed_job")
        assert completed["status"] == "completed"
        assert completed["result"]["success"] is True

        failed_dir = cad.get_job_directory("failed_job", create=True)
        (failed_dir / "generation_error.json").write_text(
            json.dumps({"error": "test failure"})
        )
        failed = await routes.check_generation_status("failed_job")
        assert failed["status"] == "failed"
        assert failed["error"] == "test failure"

        with pytest.raises(HTTPException) as exc:
            await routes.check_generation_status("../escape")
        assert exc.value.status_code == 400

    asyncio.run(check())


def test_file_listing_excludes_outside_files(cad_root):
    job = cad.get_job_directory("job_123", create=True)
    (job / "safe.step").write_text("safe")

    outside = cad_root / "outside_secret.txt"
    outside.write_text("private")

    names = {item["filename"] for item in cad.list_generated_files("job_123")}
    assert "safe.step" in names
    assert outside.name not in names


def test_file_listing_excludes_symlinks(cad_root):
    job = cad.get_job_directory("job_123", create=True)
    outside = cad_root / "outside_secret.txt"
    outside.write_text("private")

    link = job / "linked_secret.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation unavailable on this Windows environment")

    names = {item["filename"] for item in cad.list_generated_files("job_123")}
    assert link.name not in names
