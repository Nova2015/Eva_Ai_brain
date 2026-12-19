import pytest

from src.engineering import job_manager, runner_leases, tool_registry, workflow_engine


def _enable_freecad(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    tool_registry.list_tools()
    executable = tmp_path / "freecad-stub.exe"
    executable.write_text("placeholder", encoding="utf-8")
    tool_registry.validate_tool_installation(
        "freecad", executable_path=str(executable), actor_id="owner-1"
    )
    tool_registry.set_tool_enabled(
        "freecad", enabled=True, actor_id="owner-1", approved=True
    )


def test_all_twelve_engineering_workflow_templates_are_valid_dags():
    templates = workflow_engine.list_workflows()
    assert len(templates) == 12
    expected = {
        "automotive_door_trim", "plastic_bracket", "injection_mold",
        "cnc_component", "sheet_metal_bracket", "plastic_assembly",
        "blow_molding", "thermoforming", "compression_molding",
        "rim_rtm", "edm", "additive_manufacturing",
    }
    assert {item["workflow_id"] for item in templates} == expected

    for workflow_id in expected:
        result = workflow_engine.validate_workflow(workflow_id)
        assert result["valid"] is True
        assert len(result["step_order"]) == templates[
            next(i for i, item in enumerate(templates) if item["workflow_id"] == workflow_id)
        ]["step_count"]
        for step in result["steps"]:
            adapter = workflow_engine.execution_adapters.resolve_execution_adapter(
                step["tool_id"], step["job_type"]
            )
            assert adapter["launch_allowed"] is False
            assert adapter["implementation_status"] in {"implemented", "plan_only", "not_implemented", "validation_only", "human_review_only"}


def test_workflow_validation_rejects_cycles_and_unknown_dependencies(monkeypatch):
    monkeypatch.setitem(
        workflow_engine._WORKFLOWS,
        "cyclic_test",
        {
            "name": "Cycle",
            "description": "invalid",
            "steps": [
                {"step_id": "a", "tool_id": "freecad", "job_type": "analysis",
                 "depends_on": ["b"], "requires_approval": False},
                {"step_id": "b", "tool_id": "freecad", "job_type": "analysis",
                 "depends_on": ["a"], "requires_approval": False},
            ],
        },
    )
    with pytest.raises(ValueError, match="cycle"):
        workflow_engine.validate_workflow("cyclic_test")

    monkeypatch.setitem(
        workflow_engine._WORKFLOWS,
        "unknown_dependency_test",
        {
            "name": "Unknown",
            "description": "invalid",
            "steps": [
                {"step_id": "a", "tool_id": "freecad", "job_type": "analysis",
                 "depends_on": ["missing"], "requires_approval": False},
            ],
        },
    )
    with pytest.raises(ValueError, match="unknown dependency"):
        workflow_engine.validate_workflow("unknown_dependency_test")


def test_calculix_workflow_instantiation_requires_docker_runtime_before_enqueue(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    tool_registry.list_tools()
    monkeypatch.setitem(
        workflow_engine._WORKFLOWS,
        "calculix_runtime_gate_test",
        {
            "name": "CalculiX Runtime Gate Test",
            "description": "Docker must be enabled before enqueue",
            "steps": [
                {"step_id": "solve", "tool_id": "calculix", "job_type": "fea_solve",
                 "depends_on": [], "requires_approval": True},
            ],
        },
    )
    with pytest.raises(PermissionError, match="docker"):
        workflow_engine.instantiate_workflow(
            "calculix_runtime_gate_test", owner_id="owner-1", workspace_id="cad",
            machine_id="machine-a", actor_id="owner-1", data_id=None,
            input_manifest={"model": "bracket"},
        )
    assert job_manager.list_jobs(owner_id="owner-1", workspace_id="cad") == []


def test_calculix_workflow_can_be_created_with_docker_without_host_ccx(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    tool_registry.list_tools()
    docker = tmp_path / "docker.exe"
    docker.write_text("Docker CLI placeholder", encoding="utf-8")
    tool_registry.validate_tool_installation(
        "docker", executable_path=str(docker), actor_id="owner-1"
    )
    tool_registry.set_tool_enabled(
        "docker", enabled=True, actor_id="owner-1", approved=True
    )
    monkeypatch.setitem(
        workflow_engine._WORKFLOWS,
        "calculix_docker_only_test",
        {
            "name": "CalculiX Docker Only Test",
            "description": "Containerized solver must not require host ccx",
            "steps": [
                {"step_id": "solve", "tool_id": "calculix", "job_type": "fea_solve",
                 "depends_on": [], "requires_approval": True},
            ],
        },
    )
    result = workflow_engine.instantiate_workflow(
        "calculix_docker_only_test", owner_id="owner-1", workspace_id="cad",
        machine_id="machine-a", actor_id="owner-1", data_id=None,
        input_manifest={"model": "bracket"},
    )
    assert result["execution_performed"] is False
    assert result["jobs"][0]["tool_id"] == "calculix"
    assert result["jobs"][0]["status"] == "pending_approval"


def test_workflow_instantiation_preflights_tools_before_creating_jobs(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    with pytest.raises(PermissionError, match="not enabled"):
        workflow_engine.instantiate_workflow(
            "plastic_bracket", owner_id="owner-1", workspace_id="cad",
            machine_id="machine-b", actor_id="owner-1", data_id=None,
            input_manifest={"part": "bracket"},
        )
    assert job_manager.list_jobs(owner_id="owner-1", workspace_id="cad") == []


def test_workflow_jobs_wait_for_dependencies_to_succeed(tmp_path, monkeypatch):
    _enable_freecad(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    artifact_root = tmp_path / "artifacts"
    monkeypatch.setenv("EVA_ENGINEERING_ARTIFACT_ROOT", str(artifact_root))
    monkeypatch.setitem(
        workflow_engine._WORKFLOWS,
        "two_step_test",
        {
            "name": "Two Step Test",
            "description": "dependency test",
            "steps": [
                {"step_id": "first", "tool_id": "freecad", "job_type": "analysis",
                 "depends_on": [], "requires_approval": False},
                {"step_id": "second", "tool_id": "freecad", "job_type": "analysis",
                 "depends_on": ["first"], "requires_approval": False},
            ],
        },
    )

    workflow = workflow_engine.instantiate_workflow(
        "two_step_test", owner_id="owner-1", workspace_id="cad",
        machine_id="machine-b", actor_id="owner-1", data_id=None,
        input_manifest={"part": "bracket"},
    )
    assert workflow["execution_performed"] is False
    jobs = {job["step_id"]: job for job in workflow["jobs"]}
    assert jobs["first"]["status"] == "queued"
    assert jobs["second"]["depends_on"] == ["first"]

    with pytest.raises(ValueError, match="dependencies are not complete"):
        runner_leases.claim_runner_job(
            jobs["second"]["job_id"],
            owner_id="owner-1",
            workspace_id="cad",
            machine_id="machine-b",
            runner_id="runner-1",
            actor_id="worker-1",
        )

    first_claimed = runner_leases.claim_runner_job(
        jobs["first"]["job_id"],
        owner_id="owner-1",
        workspace_id="cad",
        machine_id="machine-b",
        runner_id="runner-1",
        actor_id="worker-1",
    )
    first_artifact_dir = artifact_root / jobs["first"]["job_id"]
    first_artifact_dir.mkdir(parents=True)
    first_artifact = first_artifact_dir / "workflow.out"
    first_payload = b"first workflow step output"
    first_artifact.write_bytes(first_payload)
    import hashlib
    first_digest = hashlib.sha256(first_payload).hexdigest()
    first_completed = runner_leases.complete_runner_job(
        jobs["first"]["job_id"],
        owner_id="owner-1",
        workspace_id="cad",
        machine_id="machine-b",
        runner_id="runner-1",
        lease_token=first_claimed["lease_token"],
        actor_id="worker-1",
        output_manifest={
            "artifacts": [{"name": "workflow.out", "sha256": first_digest}],
            "results": {"result": "ok"},
        },
        verify_dir=first_artifact_dir,
    )
    assert first_completed["output_manifest"]["artifacts"][0]["data_id"].startswith("EVA-DATA-")
    first_artifact.write_bytes(b"tampered after governance registration")
    with pytest.raises(PermissionError, match="changed after registration"):
        runner_leases.claim_runner_job(
            jobs["second"]["job_id"],
            owner_id="owner-1",
            workspace_id="cad",
            machine_id="machine-b",
            runner_id="runner-1",
            actor_id="worker-1",
        )
    first_artifact.write_bytes(first_payload)
    claimed = runner_leases.claim_runner_job(
        jobs["second"]["job_id"],
        owner_id="owner-1",
        workspace_id="cad",
        machine_id="machine-b",
        runner_id="runner-1",
        actor_id="worker-1",
    )
    assert claimed["job"]["status"] == "running"
    assert claimed["job"]["dependency_artifacts"][0]["data_id"] == first_completed["output_manifest"]["artifacts"][0]["data_id"]
    assert claimed["job"]["dependency_artifacts"][0]["file_path"] == str(first_artifact)
    run_status = workflow_engine.get_workflow_run_status(
        "two_step_test", workflow["workflow_run_id"],
        owner_id="owner-1", workspace_id="cad",
    )
    assert run_status["status"] == "running"
    first_step = next(step for step in run_status["steps"] if step["step_id"] == "first")
    assert first_step["artifacts"][0]["data_id"] == first_completed["output_manifest"]["artifacts"][0]["data_id"]
    assert run_status["machine_started"] is False

    second_artifact_dir = artifact_root / jobs["second"]["job_id"]
    second_artifact_dir.mkdir(parents=True)
    second_artifact = second_artifact_dir / "second.out"
    second_artifact.write_bytes(b"second workflow step output")
    second_digest = hashlib.sha256(second_artifact.read_bytes()).hexdigest()
    runner_leases.complete_runner_job(
        jobs["second"]["job_id"],
        owner_id="owner-1", workspace_id="cad", machine_id="machine-b",
        runner_id="runner-1", lease_token=claimed["lease_token"],
        actor_id="worker-1",
        output_manifest={"artifacts": [{"name": "second.out", "sha256": second_digest}]},
        verify_dir=second_artifact_dir,
    )
    final_status = workflow_engine.get_workflow_run_status(
        "two_step_test", workflow["workflow_run_id"],
        owner_id="owner-1", workspace_id="cad",
    )
    assert final_status["status"] == "succeeded"
    assert all(step["status"] == "succeeded" for step in final_status["steps"])


def test_workflow_instantiation_requires_explicit_machine_and_no_auto_start(tmp_path, monkeypatch):
    _enable_freecad(tmp_path, monkeypatch)
    monkeypatch.setitem(
        workflow_engine._WORKFLOWS,
        "machine_start_test",
        {
            "name": "Unsafe",
            "description": "must reject",
            "steps": [
                {"step_id": "start", "tool_id": "freecad", "job_type": "machine_start",
                 "depends_on": [], "requires_approval": True},
            ],
        },
    )
    with pytest.raises(ValueError, match="automatic machine start"):
        workflow_engine.validate_workflow("machine_start_test")


def test_workflow_catalog_and_instantiation_api_are_authenticated(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from src.engineering import routes

    _enable_freecad(tmp_path, monkeypatch)
    with pytest.raises(HTTPException) as error:
        routes.engineering_workflows(user_id="anonymous")
    assert error.value.status_code == 401

    catalog = routes.engineering_workflows(user_id="owner-1")
    assert len(catalog["workflows"]) == 12
    validation = routes.engineering_validate_workflow(
        "plastic_bracket", user_id="owner-1"
    )
    assert validation["validation"]["valid"] is True

    monkeypatch.setitem(
        workflow_engine._WORKFLOWS,
        "api_workflow_test",
        {
            "name": "API Workflow",
            "description": "route test",
            "steps": [
                {"step_id": "first", "tool_id": "freecad", "job_type": "analysis",
                 "depends_on": [], "requires_approval": False},
            ],
        },
    )
    result = routes.engineering_instantiate_workflow(
        "api_workflow_test",
        routes.WorkflowInstantiateRequest(
            workspace_id="cad", machine_id="machine-b",
            input_manifest={"part": "test"},
        ),
        user_id="owner-1",
    )
    assert result["workflow"]["jobs"][0]["status"] == "queued"
    assert result["execution_performed"] is False



def test_workflow_validation_rejects_malformed_steps_and_duplicate_dependencies():
    workflow_engine._WORKFLOWS["duplicate_dependency_test"] = {
        "name": "Duplicate dependency", "description": "invalid",
        "steps": [
            {"step_id": "a", "tool_id": "freecad", "job_type": "analysis",
             "depends_on": ["b", "b"], "requires_approval": False},
            {"step_id": "b", "tool_id": "freecad", "job_type": "analysis",
             "depends_on": [], "requires_approval": False},
        ],
    }
    try:
        with pytest.raises(ValueError, match="duplicate dependencies"):
            workflow_engine.validate_workflow("duplicate_dependency_test")
    finally:
        workflow_engine._WORKFLOWS.pop("duplicate_dependency_test", None)

    workflow_engine._WORKFLOWS["malformed_step_test"] = {
        "name": "Malformed", "description": "invalid", "steps": [{"step_id": "only"}],
    }
    try:
        with pytest.raises(ValueError, match="missing required fields"):
            workflow_engine.validate_workflow("malformed_step_test")
    finally:
        workflow_engine._WORKFLOWS.pop("malformed_step_test", None)


def test_get_workflow_returns_deep_copy_of_dependency_lists():
    original = workflow_engine.get_workflow("plastic_bracket")
    original["steps"][1]["depends_on"].append("tampered")
    refreshed = workflow_engine.get_workflow("plastic_bracket")
    assert "tampered" not in refreshed["steps"][1]["depends_on"]


def test_workflow_instantiation_rejects_owner_spoofing_before_creating_jobs(tmp_path, monkeypatch):
    _enable_freecad(tmp_path, monkeypatch)
    with pytest.raises(PermissionError, match="authenticated owner"):
        workflow_engine.instantiate_workflow(
            "plastic_bracket", owner_id="owner-1", workspace_id="cad",
            machine_id="machine-b", actor_id="attacker", data_id=None,
            input_manifest={"part": "bracket"},
        )
    assert job_manager.list_jobs(owner_id="owner-1", workspace_id="cad") == []




def test_calculix_workflow_readiness_includes_docker_runtime_dependency(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setitem(
        workflow_engine._WORKFLOWS,
        "calculix_readiness_test",
        {
            "name": "CalculiX Readiness Test",
            "description": "Docker sandbox dependency must be visible",
            "steps": [
                {"step_id": "solve", "tool_id": "calculix", "job_type": "fea_solve",
                 "depends_on": [], "requires_approval": True},
            ],
        },
    )
    result = workflow_engine.assess_workflow_readiness("calculix_readiness_test")
    assert result["valid"] is True
    assert {item["tool_id"] for item in result["tools"]} == {"docker"}
    assert result["ready"] is False
    assert result["execution_ready"] is False
    assert result["adapters"][0]["handler_status"] == "implemented"
    assert result["adapters"][0]["runtime_tools"] == ["docker"]
    assert result["machine_started"] is False

def test_workflow_readiness_reports_disabled_tools_without_side_effects(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    result = workflow_engine.assess_workflow_readiness("plastic_bracket")
    assert result["valid"] is True
    assert result["ready"] is False
    assert result["execution_performed"] is False
    assert result["approval_granted"] is False
    assert result["machine_started"] is False
    assert all(item["status"] == "disabled" for item in result["tools"])
    assert job_manager.list_jobs(owner_id="owner-1", workspace_id="cad") == []


def test_workflow_readiness_reports_ready_only_after_tool_identity_validation(tmp_path, monkeypatch):
    _enable_freecad(tmp_path, monkeypatch)
    monkeypatch.setitem(
        workflow_engine._WORKFLOWS,
        "readiness_test",
        {
            "name": "Readiness Test",
            "description": "one validated local tool",
            "steps": [
                {"step_id": "inspect", "tool_id": "freecad", "job_type": "analysis",
                 "depends_on": [], "requires_approval": True},
            ],
        },
    )
    result = workflow_engine.assess_workflow_readiness("readiness_test")
    assert result["ready"] is True
    assert result["execution_ready"] is False
    assert result["adapters"][0]["launch_allowed"] is False
    assert result["tools"] == [{"tool_id": "freecad", "status": "ready", "reason": None}]
    assert result["execution_performed"] is False
    assert result["approval_granted"] is False


def test_workflow_readiness_api_is_authenticated_and_read_only(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from src.engineering import routes

    _enable_freecad(tmp_path, monkeypatch)
    monkeypatch.setitem(
        workflow_engine._WORKFLOWS,
        "readiness_api_test",
        {
            "name": "Readiness API Test",
            "description": "route coverage",
            "steps": [
                {"step_id": "inspect", "tool_id": "freecad", "job_type": "analysis",
                 "depends_on": [], "requires_approval": True},
            ],
        },
    )
    with pytest.raises(HTTPException) as error:
        routes.engineering_workflow_readiness("readiness_api_test", user_id="anonymous")
    assert error.value.status_code == 401

    response = routes.engineering_workflow_readiness(
        "readiness_api_test", user_id="owner-1"
    )
    assert response["readiness"]["ready"] is True
    assert response["readiness"]["execution_ready"] is False
    assert response["readiness"]["execution_performed"] is False

def test_workflow_run_status_api_is_authenticated_and_owner_scoped(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from src.engineering import routes

    _enable_freecad(tmp_path, monkeypatch)
    monkeypatch.setitem(
        workflow_engine._WORKFLOWS,
        "run_status_api_test",
        {
            "name": "Run Status API Test",
            "description": "scope and authentication",
            "steps": [
                {"step_id": "inspect", "tool_id": "freecad", "job_type": "analysis",
                 "depends_on": [], "requires_approval": False},
            ],
        },
    )
    created = workflow_engine.instantiate_workflow(
        "run_status_api_test", owner_id="owner-1", workspace_id="cad",
        machine_id="machine-b", actor_id="owner-1", data_id=None,
        input_manifest={"part": "test"},
    )
    run_id = created["workflow_run_id"]

    with pytest.raises(HTTPException) as unauthenticated:
        routes.engineering_workflow_run_status(
            run_id, workflow_id="run_status_api_test", workspace_id="cad",
            user_id="anonymous",
        )
    assert unauthenticated.value.status_code == 401

    response = routes.engineering_workflow_run_status(
        run_id, workflow_id="run_status_api_test", workspace_id="cad",
        user_id="owner-1",
    )
    assert response["workflow_run"]["status"] == "queued"
    assert response["workflow_run"]["steps"][0]["status"] == "queued"

    with pytest.raises(HTTPException) as wrong_owner:
        routes.engineering_workflow_run_status(
            run_id, workflow_id="run_status_api_test", workspace_id="cad",
            user_id="other-user",
        )
    assert wrong_owner.value.status_code == 404

def test_workflow_jobs_inherit_governed_source_classification(tmp_path, monkeypatch):
    from src.data_governance import register_import

    _enable_freecad(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    source = tmp_path / "restricted-source.step"
    source.write_bytes(b"restricted engineering source")
    record = register_import(
        source, source="workflow-test", owner_id="owner-1", workspace_id="cad",
        actor_id="owner-1", classification="restricted",
        permissions={"read": ["owner-1"], "write": ["owner-1"], "execute": ["owner-1"], "delete": []},
    )
    monkeypatch.setitem(
        workflow_engine._WORKFLOWS,
        "restricted_source_workflow",
        {
            "name": "Restricted Source Workflow",
            "description": "classification inheritance",
            "steps": [
                {"step_id": "inspect", "tool_id": "freecad", "job_type": "analysis",
                 "depends_on": [], "requires_approval": False},
            ],
        },
    )

    result = workflow_engine.instantiate_workflow(
        "restricted_source_workflow", owner_id="owner-1", workspace_id="cad",
        machine_id="machine-b", actor_id="owner-1", data_id=record["data_id"],
        input_manifest={"operation": "inspect"},
    )
    assert result["jobs"][0]["classification"] == "restricted"

def test_execution_adapter_allowlist_fails_closed_and_blocks_machine_jobs():
    from src.engineering import execution_adapters

    with pytest.raises(PermissionError, match="No approved execution adapter contract"):
        execution_adapters.resolve_execution_adapter("freecad", "arbitrary_shell")
    with pytest.raises(PermissionError, match="Machine and controller execution"):
        execution_adapters.resolve_execution_adapter("linuxcnc", "controller_execute")

    review = execution_adapters.resolve_execution_adapter(
        "gcode_validator", "machine_operation"
    )
    assert review["execution_mode"] == "human_review_only"
    assert review["launch_allowed"] is False

def test_execution_adapter_catalog_api_is_authenticated_and_never_enables_launch():
    from fastapi import HTTPException
    from src.engineering import routes

    with pytest.raises(HTTPException) as error:
        routes.engineering_execution_adapters(user_id="anonymous")
    assert error.value.status_code == 401

    response = routes.engineering_execution_adapters(user_id="owner-1")
    assert response["execution_enabled"] is False
    assert response["machine_start_allowed"] is False
    assert response["adapters"]
    assert all(item["launch_allowed"] is False for item in response["adapters"])

def test_adapter_catalog_distinguishes_real_execution_from_planning_only():
    from src.engineering import execution_adapters

    freecad = execution_adapters.resolve_execution_adapter("freecad", "analysis")
    gmsh = execution_adapters.resolve_execution_adapter("gmsh", "mesh_generate")
    calculix = execution_adapters.resolve_execution_adapter("calculix", "fea_solve")
    blender = execution_adapters.resolve_execution_adapter("blender", "visualization")

    assert freecad["handler_status"] == "implemented"
    assert freecad["handler_route"] == "/engineering/cad/freecad/execute"
    assert freecad["approval_model"] == "one_use_artifact_hash_and_runtime_identity"
    assert gmsh["handler_status"] == "implemented"
    assert gmsh["handler_route"] == "/engineering/mesh/gmsh/execute"
    assert gmsh["approval_model"] == "one_use_artifact_hash_and_pinned_image_identity"
    assert calculix["handler_status"] == "implemented"
    assert calculix["handler_route"] == "/engineering/fea/calculix/execute"
    assert calculix["approval_model"] == "one_use_artifact_hash_and_pinned_image_identity"
    assert calculix["runtime_tool_id"] == "docker"
    assert blender["handler_status"] == "plan_only"
    assert blender["approval_required"] is True
    assert all(
        item["launch_allowed"] is False
        for item in execution_adapters.list_execution_adapters()
    )