"""RAG inference must use its own shared GPU queue priority class."""

from src.rag import model_router


def test_rag_local_model_call_requests_rag_gpu_priority(monkeypatch):
    from src import providers

    calls = []

    def fake_dispatch(provider_id, messages, **kwargs):
        calls.append((provider_id, messages, kwargs))
        return "grounded answer"

    monkeypatch.setattr(providers, "dispatch", fake_dispatch)

    answer = model_router._call_eva_local(
        "What does the document say?",
        "gemma3:12b",
        model_router.EVA_SYSTEM,
        history=[],
        max_tokens=128,
        temperature=0.0,
    )

    assert answer == "grounded answer"
    assert len(calls) == 1
    provider_id, messages, kwargs = calls[0]
    assert provider_id == "eva_local"
    assert messages[-1] == {
        "role": "user",
        "content": "What does the document say?",
    }
    assert kwargs["gpu_workload"] == "rag_inference"
