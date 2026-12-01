from pathlib import Path


def test_agent_startup_preflights_installed_openhands_sdk_before_uvicorn():
    script = (
        Path(__file__).resolve().parents[1] / "start-eva-services.ps1"
    ).read_text(encoding="utf-8")

    preflight_start = script.index("$preflight = @\"")
    preflight_end = script.index("\"@", preflight_start)
    uvicorn_start = script.index("-m uvicorn agent_service:app", preflight_end)
    preflight = script[preflight_start:preflight_end]

    assert "from openhands.sdk import LLM" in preflight
    assert "from agent_service import EVAGPUReservedLLM" in preflight
    assert "issubclass(EVAGPUReservedLLM, LLM)" in preflight
    assert "EVAGPUReservedLLM.completion is LLM.completion" in preflight
    assert "EVAGPUReservedLLM.responses is LLM.responses" in preflight
    assert 'packages_distributions().get("openhands", [])' in preflight
    assert "metadata.version(distribution)" in preflight
    assert script.index("OpenHands SDK runtime preflight failed") < uvicorn_start
